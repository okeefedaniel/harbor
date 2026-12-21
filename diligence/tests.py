"""Tests for the diligence engine: templates, cases, the outside link,
review rules, sign-off, tenancy and the optional AI pre-check."""
import os
import shutil
import tempfile
from datetime import timedelta
from unittest import mock

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from core.models import Agency
from core.test_helpers import create_test_user
from diligence import checks, registry, services, timeline
from diligence.models import (
    CaseDocument,
    DiligenceCase,
    DiligenceTemplate,
    RequirementDefinition,
    TemplateStage,
)

TEST_PASSWORD = os.environ.get('TEST_PASSWORD', 'test' + 'pass123!')
PDF_BYTES = b'%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n'
MEDIA = tempfile.mkdtemp(prefix='diligence-tests-')


def pdf(name='w9.pdf'):
    return SimpleUploadedFile(name, PDF_BYTES, content_type='application/pdf')


def make_template(agency_ref='', review_mode='all'):
    """Two-stage flow. ``review_mode='all'`` keeps a person on every item, so
    tests of the manual path are not short-circuited by automatic acceptance."""
    template = DiligenceTemplate.objects.create(
        name='Test flow', slug=services.unique_slug('Test flow'), agency_ref=agency_ref,
        review_mode=review_mode,
    )
    collect = TemplateStage.objects.create(template=template, order=10, name='Collect')
    approve = TemplateStage.objects.create(
        template=template, order=20, name='Approve', requires_signoff=True,
    )
    common = {'template': template}
    RequirementDefinition.objects.create(
        stage=collect, order=10, label='W-9', kind='document', responsible='external',
        accepted_file_types='pdf,png,docx,tiff', valid_for_days=365,
        review_guidance='Signed and dated; name matches the outside party.', **common,
    )
    RequirementDefinition.objects.create(
        stage=collect, order=20, label='Conflict attestation', kind='attestation',
        responsible='external', **common,
    )
    RequirementDefinition.objects.create(
        stage=collect, order=30, label='Optional letter', kind='document',
        responsible='external', is_required=False, **common,
    )
    RequirementDefinition.objects.create(
        stage=approve, order=10, label='Debarment check', kind='staff_check',
        responsible='internal', **common,
    )
    return template


@override_settings(MEDIA_ROOT=MEDIA)
class DiligenceTestCase(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA, ignore_errors=True)

    def setUp(self):
        self.agency = Agency.objects.create(name='Dept of Testing', abbreviation='DOT')
        self.other_agency = Agency.objects.create(name='Other Dept', abbreviation='OTH')
        pw = {'password': TEST_PASSWORD}
        self.manager = create_test_user('manager', role='program_officer', agency=self.agency, **pw)
        self.staff = create_test_user('fiscal', role='fiscal_officer', agency=self.agency, **pw)
        self.outsider = create_test_user('outsider', role='program_officer', agency=self.other_agency, **pw)
        self.applicant = create_test_user('applicant', role='applicant', **pw)
        self.template = make_template()
        self.case = services.start_case(
            self.template, self.manager, 'Acme Corp award', agency_ref=str(self.agency.pk),
            counterparty_name='Acme Corp', counterparty_email='cfo@acme.example',
        )

    def item(self, label):
        return self.case.requirements.get(label=label)

    def login(self, user):
        self.client.logout()
        assert self.client.login(username=user.username, password=TEST_PASSWORD)

    def satisfy_everything(self):
        services.submit_requirement(self.item('W-9'), submitter_name='Pat', uploaded_file=pdf())
        services.review_requirement(self.item('W-9'), self.staff, 'accepted')
        services.submit_requirement(self.item('Conflict attestation'), submitter_name='Pat Smith')
        services.review_requirement(self.item('Conflict attestation'), self.staff, 'accepted')
        services.review_requirement(self.item('Debarment check'), self.staff, 'accepted', 'SAM checked')


class TemplateAndCaseTests(DiligenceTestCase):
    def test_start_case_copies_stages_and_items(self):
        self.assertEqual(self.case.stages.count(), 2)
        self.assertEqual(self.case.requirements.count(), 4)
        self.assertEqual(self.case.current_stage.name, 'Collect')
        self.assertTrue(self.case.portal_is_open)

    def test_template_edits_do_not_rewrite_running_cases(self):
        definition = self.template.requirements.get(label='W-9')
        definition.label = 'Form W-9 (2027)'
        definition.save()
        self.template.requirements.get(label='Optional letter').delete()
        self.assertTrue(self.case.requirements.filter(label='W-9').exists())
        self.assertTrue(self.case.requirements.filter(label='Optional letter').exists())

    def test_inactive_or_empty_template_cannot_start_a_case(self):
        self.template.is_active = False
        self.template.save()
        with self.assertRaises(ValidationError):
            services.start_case(self.template, self.manager, 'x')
        empty = DiligenceTemplate.objects.create(name='Empty', slug='empty')
        with self.assertRaises(ValidationError):
            services.start_case(empty, self.manager, 'x')

    def test_duplicate_template_is_a_full_independent_copy(self):
        copy = services.duplicate_template(self.template, self.manager, str(self.agency.pk))
        self.assertEqual(copy.stages.count(), 2)
        self.assertEqual(copy.requirements.count(), 4)
        self.assertEqual(copy.agency_ref, str(self.agency.pk))
        copy.requirements.all().delete()
        self.assertEqual(self.template.requirements.count(), 4)

    def test_move_reorders_items(self):
        stage = self.template.stages.get(name='Collect')
        last = stage.requirements.get(label='Optional letter')
        services.move(last, stage.requirements.all(), 'up')
        self.assertEqual(
            list(stage.requirements.values_list('label', flat=True)),
            ['W-9', 'Optional letter', 'Conflict attestation'],
        )

    def test_seed_command_is_idempotent_and_preserves_edits(self):
        call_command('seed_diligence_templates', verbosity=0)
        seeded = DiligenceTemplate.objects.get(slug='grant-ldf-pre-award-diligence')
        self.assertEqual(seeded.stages.count(), 3)
        count = seeded.requirements.count()
        seeded.requirements.first().delete()
        call_command('seed_diligence_templates', verbosity=0)
        self.assertEqual(seeded.requirements.count(), count - 1)
        self.assertEqual(
            DiligenceTemplate.objects.filter(slug='grant-ldf-pre-award-diligence').count(), 1,
        )


class SubmissionAndReviewTests(DiligenceTestCase):
    def test_document_submission_then_accept_sets_expiry(self):
        services.submit_requirement(self.item('W-9'), submitter_name='Pat', uploaded_file=pdf())
        item = self.item('W-9')
        self.assertEqual(item.status, 'submitted')
        self.assertEqual(item.documents.count(), 1)
        services.review_requirement(item, self.staff, 'accepted')
        item.refresh_from_db()
        self.assertEqual(item.status, 'accepted')
        self.assertEqual(item.expires_on, timezone.localdate() + timedelta(days=365))
        self.assertEqual(item.status_history.count(), 2)

    def test_wrong_file_type_and_missing_file_are_refused(self):
        with self.assertRaises(ValidationError):
            services.submit_requirement(
                self.item('W-9'), submitter_name='Pat',
                uploaded_file=SimpleUploadedFile('w9.xlsx', b'x'),
            )
        with self.assertRaises(ValidationError):
            services.submit_requirement(self.item('W-9'), submitter_name='Pat')
        self.assertEqual(CaseDocument.objects.count(), 0)
        self.assertEqual(self.item('W-9').status, 'requested')

    def test_attestation_needs_a_name(self):
        with self.assertRaises(ValidationError):
            services.submit_requirement(self.item('Conflict attestation'), submitter_name='  ')

    def test_reject_requires_a_note_and_allows_resubmission(self):
        services.submit_requirement(self.item('W-9'), submitter_name='Pat', uploaded_file=pdf())
        with self.assertRaises(ValidationError):
            services.review_requirement(self.item('W-9'), self.staff, 'rejected', '')
        services.review_requirement(self.item('W-9'), self.staff, 'rejected', 'Not signed')
        self.assertEqual(self.item('W-9').status, 'rejected')
        services.submit_requirement(self.item('W-9'), submitter_name='Pat', uploaded_file=pdf('w9-v2.pdf'))
        self.assertEqual(self.item('W-9').status, 'submitted')
        self.assertEqual(self.item('W-9').documents.count(), 2)

    def test_document_cannot_be_accepted_before_anything_is_submitted(self):
        with self.assertRaises(ValidationError):
            services.review_requirement(self.item('W-9'), self.staff, 'accepted')

    def test_only_managers_waive(self):
        with self.assertRaises(PermissionDenied):
            services.review_requirement(self.item('W-9'), self.staff, 'waived', 'not needed')
        services.review_requirement(self.item('W-9'), self.manager, 'waived', 'On file from last year')
        self.assertTrue(self.item('W-9').is_satisfied)

    def test_applicant_role_cannot_review(self):
        services.submit_requirement(self.item('W-9'), submitter_name='Pat', uploaded_file=pdf())
        with self.assertRaises(PermissionDenied):
            services.review_requirement(self.item('W-9'), self.applicant, 'accepted')


class StageAndCompletionTests(DiligenceTestCase):
    def test_case_cannot_complete_until_items_and_signoff_are_done(self):
        with self.assertRaises(ValidationError):
            services.transition_case(self.case, self.manager, 'complete')
        self.satisfy_everything()
        self.case.refresh_from_db()
        self.assertEqual(self.case.current_stage.name, 'Approve')
        with self.assertRaises(ValidationError):
            services.transition_case(self.case, self.manager, 'complete')
        services.sign_off_stage(self.case.stages.get(name='Approve'), self.manager)
        self.assertEqual(self.case.completion_blockers(), [])
        services.transition_case(self.case, self.manager, 'complete')
        self.case.refresh_from_db()
        self.assertEqual(self.case.status, 'complete')
        self.assertIsNotNone(self.case.completed_at)
        self.assertFalse(self.case.portal_is_open)

    def test_signoff_refused_while_items_are_outstanding(self):
        with self.assertRaises(ValidationError):
            services.sign_off_stage(self.case.stages.get(name='Approve'), self.manager)

    def test_reopening_an_item_clears_the_stage_signoff(self):
        self.satisfy_everything()
        stage = self.case.stages.get(name='Approve')
        services.sign_off_stage(stage, self.manager)
        services.review_requirement(self.item('Debarment check'), self.manager, 'requested', 'Recheck')
        stage.refresh_from_db()
        self.assertIsNone(stage.signed_off_at)

    def test_staff_cannot_complete_only_managers(self):
        self.satisfy_everything()
        services.sign_off_stage(self.case.stages.get(name='Approve'), self.manager)
        with self.assertRaises(PermissionDenied):
            services.transition_case(self.case, self.staff, 'complete')

    def test_no_submissions_once_case_is_on_hold(self):
        services.transition_case(self.case, self.staff, 'on_hold', 'Waiting on counsel')
        with self.assertRaises(ValidationError):
            services.submit_requirement(self.item('W-9'), submitter_name='Pat', uploaded_file=pdf())


class PortalTests(DiligenceTestCase):
    def url(self):
        return self.case.get_portal_path()

    def test_portal_shows_only_outside_items_without_login(self):
        response = self.client.get(self.url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'W-9')
        self.assertNotContains(response, 'Debarment check')
        self.assertEqual(response['Referrer-Policy'], 'no-referrer')

    def test_upload_through_portal(self):
        response = self.client.post(self.url(), {
            'requirement': str(self.item('W-9').pk), 'submitter_name': 'Pat Smith', 'file': pdf(),
        })
        self.assertEqual(response.status_code, 302)
        item = self.item('W-9')
        self.assertEqual(item.status, 'submitted')
        self.assertEqual(item.submitted_by_name, 'Pat Smith')
        self.assertIsNone(item.submitted_by)
        self.assertIn('outside link', item.status_history.first().comment)

    def test_portal_cannot_touch_internal_items(self):
        response = self.client.post(self.url(), {
            'requirement': str(self.item('Debarment check').pk), 'submitter_name': 'Pat',
        })
        self.assertEqual(response.status_code, 404)

    def test_portal_cannot_reach_another_cases_items(self):
        other = services.start_case(self.template, self.manager, 'Other', agency_ref=str(self.agency.pk))
        response = self.client.post(self.url(), {
            'requirement': str(other.requirements.get(label='W-9').pk),
            'submitter_name': 'Pat', 'file': pdf(),
        })
        self.assertEqual(response.status_code, 404)

    def test_expired_and_rotated_links_stop_working(self):
        old_url = self.url()
        self.case.token_expires_at = timezone.now() - timedelta(minutes=1)
        self.case.save()
        self.client.post(old_url, {
            'requirement': str(self.item('W-9').pk), 'submitter_name': 'Pat', 'file': pdf(),
        })
        self.assertEqual(self.item('W-9').status, 'requested')
        self.case.rotate_token()
        self.assertEqual(self.client.get(old_url).status_code, 404)
        self.assertEqual(self.client.get(self.url()).status_code, 200)

    def test_unknown_token_is_404(self):
        self.assertEqual(self.client.get(reverse('diligence:portal', kwargs={'token': 'nope'})).status_code, 404)


class AccessTests(DiligenceTestCase):
    def test_staff_pages_render(self):
        self.login(self.manager)
        services.submit_requirement(self.item('W-9'), submitter_name='Pat', uploaded_file=pdf())
        for name, kwargs in [
            ('diligence:home', {}),
            ('diligence:case-list', {}),
            ('diligence:case-create', {}),
            ('diligence:case-detail', {'pk': self.case.pk}),
            ('diligence:case-requirement-add', {'pk': self.case.pk}),
            ('diligence:template-list', {}),
            ('diligence:template-create', {}),
            ('diligence:template-detail', {'pk': self.template.pk}),
        ]:
            response = self.client.get(reverse(name, kwargs=kwargs))
            self.assertEqual(response.status_code, 200, name)

    def test_other_agency_cannot_see_case_or_documents(self):
        services.submit_requirement(self.item('W-9'), submitter_name='Pat', uploaded_file=pdf())
        document = CaseDocument.objects.get()
        self.login(self.outsider)
        self.assertEqual(self.client.get(self.case.get_absolute_url()).status_code, 404)
        self.assertEqual(
            self.client.get(reverse('diligence:document-download', kwargs={'pk': document.pk})).status_code, 404,
        )
        response = self.client.post(
            reverse('diligence:requirement-review', kwargs={'pk': self.item('W-9').pk}),
            {'target': 'accepted'},
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.item('W-9').status, 'submitted')
        self.assertNotContains(self.client.get(reverse('diligence:case-list')), 'Acme Corp award')

    def test_same_agency_staff_can_download(self):
        services.submit_requirement(self.item('W-9'), submitter_name='Pat', uploaded_file=pdf())
        self.login(self.staff)
        response = self.client.get(
            reverse('diligence:document-download', kwargs={'pk': CaseDocument.objects.get().pk}),
        )
        self.assertEqual(response.status_code, 200)

    def test_applicants_and_anonymous_are_kept_out(self):
        self.assertIn(self.client.get(reverse('diligence:case-list')).status_code, (302, 403))
        self.login(self.applicant)
        self.assertEqual(self.client.get(reverse('diligence:case-list')).status_code, 403)
        self.assertEqual(self.client.get(self.case.get_absolute_url()).status_code, 403)

    def test_shared_template_is_read_only_for_agency_managers(self):
        self.login(self.manager)
        url = reverse('diligence:stage-create', kwargs={'pk': self.template.pk})
        self.assertEqual(self.client.post(url, {'name': 'Sneaky'}).status_code, 403)
        own = services.duplicate_template(self.template, self.manager, str(self.agency.pk))
        url = reverse('diligence:stage-create', kwargs={'pk': own.pk})
        self.assertEqual(self.client.post(url, {'name': 'Site visit'}).status_code, 302)
        self.assertTrue(own.stages.filter(name='Site visit').exists())

    def test_staff_who_are_not_managers_cannot_edit_templates(self):
        self.login(self.staff)
        self.assertEqual(self.client.get(reverse('diligence:template-create')).status_code, 403)

    def test_case_can_be_customized_with_an_extra_item(self):
        self.login(self.manager)
        stage = self.case.stages.get(name='Collect')
        response = self.client.post(
            reverse('diligence:case-requirement-add', kwargs={'pk': self.case.pk}),
            {'stage': str(stage.pk), 'label': 'Board resolution', 'kind': 'document',
             'responsible': 'external', 'is_required': 'on'},
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(self.case.requirements.filter(label='Board resolution', definition=None).exists())
        self.assertFalse(self.template.requirements.filter(label='Board resolution').exists())

    def test_subject_must_be_an_allowed_model(self):
        self.login(self.manager)
        ct = ContentType.objects.get_for_model(Agency)
        url = reverse('diligence:case-create') + f'?ct={ct.pk}&obj={self.agency.pk}'
        self.assertEqual(self.client.get(url).status_code, 404)


class AIPrecheckTests(DiligenceTestCase):
    def test_precheck_is_advisory_and_never_changes_status(self):
        item = self.item('Conflict attestation')
        item.kind = 'information'
        item.save()
        services.submit_requirement(item, submitter_name='Pat', response_text='No conflicts exist.')
        reply = '{"assessment": "appears_to_meet", "findings": ["States no conflicts"], "missing": []}'
        with mock.patch('keel.core.ai.get_client', return_value=object()), \
                mock.patch('keel.core.ai.call_claude', return_value=reply):
            result = services.run_ai_precheck(item)
        item.refresh_from_db()
        self.assertEqual(result['assessment'], 'appears_to_meet')
        self.assertEqual(item.status, 'submitted')
        self.assertEqual(item.ai_review['findings'], ['States no conflicts'])

    def test_precheck_fails_cleanly_when_not_configured_or_garbled(self):
        item = self.item('Conflict attestation')
        item.kind = 'information'
        item.save()
        services.submit_requirement(item, submitter_name='Pat', response_text='No conflicts.')
        with mock.patch('keel.core.ai.get_client', return_value=None):
            with self.assertRaises(ValidationError):
                services.run_ai_precheck(item)
        item.refresh_from_db()
        self.assertIsNone(item.ai_review)
        # A garbled answer is recorded and sent to a person, never treated as a pass.
        with mock.patch('keel.core.ai.get_client', return_value=object()), \
                mock.patch('keel.core.ai.call_claude', return_value='not json'):
            services.run_ai_precheck(item)
        item.refresh_from_db()
        self.assertEqual(item.ai_review['assessment'], 'not_checked')
        self.assertTrue(item.is_flagged)
        self.assertEqual(item.status, 'submitted')


class FastTrackTests(DiligenceTestCase):
    """The north star: a known party who sends everything, verified, is decided fast."""

    def complete_a_case(self, title):
        case = services.start_case(
            self.template, self.manager, title, agency_ref=str(self.agency.pk),
            counterparty_name='Acme Corp', counterparty_email='CFO@acme.example',
        )
        for label in ('W-9', 'Conflict attestation'):
            item = case.requirements.get(label=label)
            services.submit_requirement(item, submitter_name='Pat', uploaded_file=pdf())
            services.review_requirement(case.requirements.get(label=label), self.staff, 'accepted')
        services.review_requirement(case.requirements.get(label='Debarment check'), self.staff, 'accepted')
        services.sign_off_stage(case.stages.get(name='Approve'), self.manager)
        services.transition_case(case, self.manager, 'complete')
        return case

    def known_party_case(self):
        self.complete_a_case('Project one')
        self.complete_a_case('Project two')
        return services.start_case(
            self.template, self.manager, 'Project three', agency_ref=str(self.agency.pk),
            counterparty_name='Acme Corp', counterparty_email='cfo@acme.example',
        )

    def test_first_time_party_is_not_fast_tracked(self):
        self.assertFalse(self.case.fast_track)
        self.assertEqual(self.case.owner, self.manager)

    def test_party_with_track_record_is_fast_tracked(self):
        case = self.known_party_case()
        self.assertTrue(case.fast_track)
        self.assertEqual(services.completed_case_count(str(self.agency.pk), 'cfo@acme.example'), 2)

    def test_track_record_does_not_cross_agencies_and_can_be_turned_off(self):
        self.complete_a_case('Project one')
        self.complete_a_case('Project two')
        elsewhere = services.start_case(
            self.template, self.outsider, 'Elsewhere', agency_ref=str(self.other_agency.pk),
            counterparty_email='cfo@acme.example',
        )
        self.assertFalse(elsewhere.fast_track)
        self.template.fast_track_min_completed = 0
        self.template.save()
        off = services.start_case(
            self.template, self.manager, 'Off', agency_ref=str(self.agency.pk),
            counterparty_email='cfo@acme.example',
        )
        self.assertFalse(off.fast_track)

    def test_clock_starts_when_everything_required_is_in(self):
        case = self.known_party_case()
        services.submit_requirement(case.requirements.get(label='W-9'), submitter_name='Pat', uploaded_file=pdf())
        case.refresh_from_db()
        self.assertIsNone(case.decision_due_at)
        services.submit_requirement(case.requirements.get(label='Conflict attestation'), submitter_name='Pat')
        case.refresh_from_db()
        self.assertIsNotNone(case.submission_complete_at)
        self.assertEqual(case.decision_due_at - case.submission_complete_at, timedelta(hours=24))
        self.assertIn('left', case.clock_label)

    def test_standard_case_records_completeness_but_has_no_deadline(self):
        services.submit_requirement(self.item('W-9'), submitter_name='Pat', uploaded_file=pdf())
        services.submit_requirement(self.item('Conflict attestation'), submitter_name='Pat')
        self.case.refresh_from_db()
        self.assertIsNotNone(self.case.submission_complete_at)
        self.assertIsNone(self.case.decision_due_at)

    def test_rejection_stops_the_clock_and_resubmission_restarts_it(self):
        case = self.known_party_case()
        services.submit_requirement(case.requirements.get(label='W-9'), submitter_name='Pat', uploaded_file=pdf())
        services.submit_requirement(case.requirements.get(label='Conflict attestation'), submitter_name='Pat')
        services.review_requirement(case.requirements.get(label='W-9'), self.staff, 'rejected', 'Unsigned')
        case.refresh_from_db()
        self.assertIsNone(case.decision_due_at)
        services.submit_requirement(case.requirements.get(label='W-9'), submitter_name='Pat', uploaded_file=pdf())
        case.refresh_from_db()
        self.assertIsNotNone(case.decision_due_at)

    def test_one_click_accepts_only_pre_verified_items(self):
        case = self.known_party_case()
        w9 = case.requirements.get(label='W-9')
        services.submit_requirement(w9, submitter_name='Pat', uploaded_file=pdf())
        services.submit_requirement(case.requirements.get(label='Conflict attestation'), submitter_name='Pat')
        # Unchecked document: only the attestation is pre-verified.
        self.assertEqual(services.accept_pre_verified(case, self.staff), 1)
        self.assertEqual(case.requirements.get(label='W-9').status, 'submitted')
        w9.refresh_from_db()
        w9.ai_review = {'assessment': 'appears_deficient', 'missing': ['signature']}
        w9.save()
        self.assertEqual(services.accept_pre_verified(case, self.staff), 0)
        w9.ai_review = {'assessment': 'appears_to_meet'}
        w9.save()
        self.assertEqual(services.accept_pre_verified(case, self.staff), 1)
        accepted = case.requirements.get(label='W-9')
        self.assertEqual(accepted.status, 'accepted')
        self.assertEqual(accepted.reviewed_by, self.staff)

    def test_known_party_end_to_end_inside_the_window(self):
        case = self.known_party_case()
        reply = '{"assessment": "appears_to_meet", "findings": [], "missing": []}'
        with mock.patch('diligence.services.ai_available', return_value=True), \
                mock.patch('keel.core.ai.get_client', return_value=object()), \
                mock.patch('keel.core.ai.call_claude', return_value=reply):
            self.client.post(case.get_portal_path(), {
                'requirement': str(case.requirements.get(label='W-9').pk),
                'submitter_name': 'Pat Smith', 'file': pdf(),
            })
            self.client.post(case.get_portal_path(), {
                'requirement': str(case.requirements.get(label='Conflict attestation').pk),
                'submitter_name': 'Pat Smith',
            })
        self.assertTrue(case.requirements.get(label='W-9').is_pre_verified)
        page = self.client.get(case.get_portal_path())
        self.assertContains(page, 'In review')
        self.assertContains(page, 'passed our automated checks')
        # Priority is internal: the outside party is told nothing about it.
        for phrase in ('fast track', 'priority', 'Decision expected by'):
            self.assertNotContains(page, phrase)
        self.assertEqual(services.accept_pre_verified(case, self.staff), 2)
        services.review_requirement(case.requirements.get(label='Debarment check'), self.staff, 'accepted')
        services.sign_off_stage(case.stages.get(name='Approve'), self.manager)
        services.transition_case(case, self.manager, 'complete')
        case.refresh_from_db()
        self.assertTrue(case.decided_within_target)
        scorecard = services.fast_track_scorecard(DiligenceCase.objects.all())
        self.assertEqual((scorecard['decided'], scorecard['on_time'], scorecard['pct']), (1, 1, 100))
        self.assertContains(self.client.get(case.get_portal_path()), 'Review complete')

    def test_outside_party_can_replace_a_submission_before_review(self):
        services.submit_requirement(self.item('W-9'), submitter_name='Pat', uploaded_file=pdf())
        item = self.item('W-9')
        item.ai_review = {'assessment': 'appears_deficient', 'missing': ['signature']}
        item.save()
        self.assertContains(self.client.get(self.case.get_portal_path()), 'Worth a second look')
        self.client.post(self.case.get_portal_path(), {
            'requirement': str(item.pk), 'submitter_name': 'Pat', 'file': pdf('w9-signed.pdf'),
        })
        item.refresh_from_db()
        self.assertEqual(item.status, 'submitted')
        self.assertEqual(item.documents.count(), 2)
        self.assertIsNone(item.ai_review)
        services.review_requirement(item, self.staff, 'accepted')
        with self.assertRaises(ValidationError):
            services.submit_requirement(self.item('W-9'), submitter_name='Pat', uploaded_file=pdf())

    def test_manager_can_set_fast_track_by_hand(self):
        services.submit_requirement(self.item('W-9'), submitter_name='Pat', uploaded_file=pdf())
        services.submit_requirement(self.item('Conflict attestation'), submitter_name='Pat')
        self.case.refresh_from_db()
        services.set_fast_track(self.case, self.manager, True)
        self.assertIsNotNone(self.case.decision_due_at)
        # Informal: any staff member can change it, not only managers.
        self.login(self.staff)
        response = self.client.post(
            reverse('diligence:case-fast-track', kwargs={'pk': self.case.pk}), {'enabled': '0'},
        )
        self.assertEqual(response.status_code, 302)
        self.case.refresh_from_db()
        self.assertFalse(self.case.fast_track)
        self.assertIsNone(self.case.decision_due_at)

    def test_known_party_is_welcomed_back_without_any_promise(self):
        first_timer = self.client.get(self.case.get_portal_path())
        self.assertNotContains(first_timer, 'Welcome back')
        page = self.client.get(self.known_party_case().get_portal_path())
        self.assertContains(page, 'Welcome back')
        for phrase in ('fast track', 'priority', 'hours'):
            self.assertNotContains(page, phrase)


class NotificationTests(DiligenceTestCase):
    def notifications_for(self, user):
        from core.models import Notification
        return list(Notification.objects.filter(recipient=user).values_list('title', flat=True))

    def test_staff_and_outside_party_hear_when_submission_is_complete(self):
        from django.core import mail
        services.submit_requirement(self.item('W-9'), submitter_name='Pat', uploaded_file=pdf())
        self.assertIn('Item submitted: W-9', self.notifications_for(self.manager))
        services.submit_requirement(self.item('Conflict attestation'), submitter_name='Pat')
        self.assertIn('Ready for review: Acme Corp award', self.notifications_for(self.manager))
        to_party = [m for m in mail.outbox if m.to == ['cfo@acme.example']]
        self.assertEqual(len(to_party), 1)
        self.assertIn('We have everything we need', to_party[0].subject)

    def test_outside_party_email_says_nothing_about_priority(self):
        from django.core import mail
        self.case.fast_track = True
        self.case.save()
        services.submit_requirement(self.item('W-9'), submitter_name='Pat', uploaded_file=pdf())
        services.submit_requirement(self.item('Conflict attestation'), submitter_name='Pat')
        body = [m for m in mail.outbox if m.to == ['cfo@acme.example']][0].body
        for phrase in ('fast track', 'priority', 'track record'):
            self.assertNotIn(phrase, body)

    def test_rejection_emails_the_outside_party_with_the_reason(self):
        from django.core import mail
        services.submit_requirement(self.item('W-9'), submitter_name='Pat', uploaded_file=pdf())
        services.review_requirement(
            self.item('W-9'), self.staff, 'rejected', 'Not signed', base_url='https://harbor.example',
        )
        message = [m for m in mail.outbox if 'correction' in m.subject][0]
        self.assertIn('Not signed', message.body)
        self.assertIn('https://harbor.example/diligence/submit/', message.body)

    def test_managers_are_asked_to_sign_off_once(self):
        self.satisfy_everything()
        titles = self.notifications_for(self.manager)
        self.assertEqual(titles.count('Sign-off needed: Acme Corp award'), 1)

    def test_clock_alerts_fire_once_each(self):
        self.case.fast_track = True
        self.case.save()
        services.submit_requirement(self.item('W-9'), submitter_name='Pat', uploaded_file=pdf())
        services.submit_requirement(self.item('Conflict attestation'), submitter_name='Pat')
        self.case.refresh_from_db()
        due = self.case.decision_due_at
        self.assertEqual(services.run_sla_alerts(now=due - timedelta(hours=20)), {'due_soon': 0, 'overdue': 0})
        self.assertEqual(services.run_sla_alerts(now=due - timedelta(hours=3))['due_soon'], 1)
        self.assertEqual(services.run_sla_alerts(now=due - timedelta(hours=2))['due_soon'], 0)
        self.assertEqual(services.run_sla_alerts(now=due + timedelta(minutes=5))['overdue'], 1)
        self.assertEqual(services.run_sla_alerts(now=due + timedelta(hours=5)), {'due_soon': 0, 'overdue': 0})
        titles = self.notifications_for(self.manager)
        self.assertIn('Priority goal approaching: Acme Corp award', titles)
        self.assertIn('Priority goal passed: Acme Corp award', titles)

    def test_tick_command_runs_clean(self):
        call_command('diligence_tick', verbosity=0)


class DashboardTests(DiligenceTestCase):
    def test_dashboard_sorts_work_into_the_right_lists(self):
        waiting_case = services.start_case(
            self.template, self.manager, 'Still collecting', agency_ref=str(self.agency.pk),
        )
        services.submit_requirement(self.item('W-9'), submitter_name='Pat', uploaded_file=pdf())
        self.login(self.manager)
        response = self.client.get(reverse('diligence:home'))
        self.assertEqual(response.status_code, 200)
        ready = [row['case'].pk for row in response.context['ready']]
        waiting = [row['case'].pk for row in response.context['waiting']]
        self.assertIn(self.case.pk, ready)
        self.assertIn(waiting_case.pk, waiting)
        self.assertContains(response, 'Review 1 item(s)')

    def test_mine_shows_only_owned_cases_and_assign_moves_one(self):
        self.login(self.staff)
        response = self.client.get(reverse('diligence:home'))
        self.assertEqual(response.context['view'], 'mine')
        self.assertEqual(len(response.context['ready']) + len(response.context['waiting']), 0)
        self.client.post(reverse('diligence:case-assign', kwargs={'pk': self.case.pk}))
        self.case.refresh_from_db()
        self.assertEqual(self.case.owner, self.staff)
        response = self.client.get(reverse('diligence:home'))
        self.assertEqual(len(response.context['ready']) + len(response.context['waiting']), 1)

    def test_dashboard_is_agency_scoped_and_staff_only(self):
        self.login(self.outsider)
        response = self.client.get(reverse('diligence:home') + '?view=all')
        self.assertNotContains(response, 'Acme Corp award')
        self.login(self.applicant)
        self.assertEqual(self.client.get(reverse('diligence:home')).status_code, 403)


class TimelineTests(DiligenceTestCase):
    """The outside party's tracking view."""

    def states(self):
        self.case.refresh_from_db()
        return [(m['label'], m['state']) for m in timeline.milestones(self.case)]

    def send_everything(self):
        services.submit_requirement(self.item('W-9'), submitter_name='Pat', uploaded_file=pdf())
        services.submit_requirement(self.item('Conflict attestation'), submitter_name='Pat')
        self.case.refresh_from_db()

    def test_milestones_advance_one_at_a_time(self):
        self.assertEqual(self.states(), [
            ('Request opened', 'done'), ('Everything received from you', 'current'),
            ('Collect', 'upcoming'), ('Approve', 'upcoming'), ('Decision', 'upcoming'),
        ])
        self.send_everything()
        self.assertEqual(self.states()[1:3], [
            ('Everything received from you', 'done'), ('Collect', 'current'),
        ])
        services.accept_pre_verified(self.case, self.staff)
        services.review_requirement(self.item('W-9'), self.staff, 'accepted')
        self.assertEqual(self.states()[2:4], [('Collect', 'done'), ('Approve', 'current')])
        services.review_requirement(self.item('Debarment check'), self.staff, 'accepted')
        services.sign_off_stage(self.case.stages.get(name='Approve'), self.manager)
        self.assertEqual(self.states()[3:], [('Approve', 'done'), ('Decision', 'current')])
        services.transition_case(self.case, self.manager, 'complete')
        self.assertTrue(all(state == 'done' for _label, state in self.states()))

    def test_expectation_while_waiting_on_them(self):
        view = timeline.build(self.case)['expectation']
        self.assertEqual(view['headline'], 'Waiting on 2 items from you')
        self.assertIsNone(view['when'])

    def test_priority_goal_is_never_shown_to_the_outside_party(self):
        self.case.fast_track = True
        self.case.save()
        self.send_everything()
        self.assertIsNotNone(self.case.decision_due_at)
        view = timeline.build(self.case)['expectation']
        self.assertIsNone(view['when'])
        self.template.standard_target_days = 5
        self.template.save()
        case = DiligenceCase.objects.get(pk=self.case.pk)
        view = timeline.build(case)['expectation']
        self.assertEqual(view['when'], case.submission_complete_at + timedelta(days=5))

    def test_standard_expectation_uses_the_stated_target(self):
        self.template.standard_target_days = 5
        self.template.save()
        self.send_everything()
        view = timeline.build(self.case)['expectation']
        self.assertEqual(view['when'], self.case.submission_complete_at + timedelta(days=5))
        self.assertTrue(view['approximate'])
        self.assertIn('target', view['detail'])

    def test_standard_expectation_falls_back_to_history_then_to_no_promise(self):
        self.send_everything()
        self.assertIsNone(timeline.build(self.case)['expectation']['when'])
        for n, hours in enumerate((30, 50, 70)):
            done = services.start_case(self.template, self.manager, f'Past {n}', agency_ref=str(self.agency.pk))
            now = timezone.now()
            DiligenceCase.objects.filter(pk=done.pk).update(
                status='complete', submission_complete_at=now - timedelta(hours=hours), completed_at=now,
            )
        view = timeline.build(self.case)['expectation']
        self.assertEqual(view['when'], self.case.submission_complete_at + timedelta(days=3))
        self.assertIn('recent requests', view['detail'])

    def test_history_shows_their_events_and_hides_internal_detail(self):
        self.send_everything()
        services.review_requirement(self.item('W-9'), self.staff, 'rejected', 'Please sign page 2')
        services.review_requirement(self.item('Conflict attestation'), self.manager, 'waived', 'INTERNAL: on file')
        services.review_requirement(self.item('Debarment check'), self.staff, 'accepted', 'INTERNAL: SAM clean')
        self.case.refresh_from_db()
        log = timeline.events(self.case)
        text = ' | '.join(f"{e['text']} {e['note']}" for e in log)
        self.assertIn('Received: W-9', text)
        self.assertIn('Sent back for correction: W-9 Please sign page 2', text)
        self.assertIn('No longer needed: Conflict attestation', text)
        self.assertNotIn('INTERNAL', text)
        self.assertNotIn('Debarment', text)
        self.assertNotIn(self.staff.username, text)
        self.assertEqual(log[-1]['text'], 'Request opened')

        page = self.client.get(self.case.get_portal_path())
        self.assertContains(page, 'Where things stand')
        self.assertContains(page, 'Full history')
        self.assertNotContains(page, 'INTERNAL')
        self.assertNotContains(page, 'Debarment')

    def test_paused_and_complete_states(self):
        services.transition_case(self.case, self.staff, 'on_hold', 'INTERNAL: counsel review')
        self.case.refresh_from_db()
        self.assertEqual(timeline.build(self.case)['expectation']['headline'], 'Review paused')
        page = self.client.get(self.case.get_portal_path())
        self.assertContains(page, 'Review paused')
        self.assertNotContains(page, 'INTERNAL')


def reply(**overrides):
    """A model answer, as the JSON text the API would return."""
    import json
    answer = {
        'assessment': 'appears_to_meet', 'findings': ['Signed and dated'], 'missing': [],
        'extracted': {}, 'authenticity_concerns': [],
    }
    answer.update(overrides)
    return json.dumps(answer)


class model_says:
    """Context manager: the automated check is configured and answers ``text``."""

    def __init__(self, text):
        self.text = text

    def __enter__(self):
        self.patches = [
            mock.patch('diligence.services.ai_available', return_value=True),
            mock.patch('keel.core.ai.get_client', return_value=object()),
            mock.patch('keel.core.ai.call_claude', return_value=self.text),
        ]
        self.call = [p.start() for p in self.patches][2]
        return self.call

    def __exit__(self, *exc):
        for p in self.patches:
            p.stop()


def png_bytes(**info):
    import io
    from PIL import Image
    from PIL.PngImagePlugin import PngInfo
    meta = PngInfo()
    for key, value in info.items():
        meta.add_text(key, value)
    buffer = io.BytesIO()
    Image.new('RGB', (40, 40), 'white').save(buffer, 'PNG', pnginfo=meta)
    return buffer.getvalue()


def pdf_with_producer(producer):
    import io
    from pypdf import PdfWriter
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_metadata({'/Producer': producer})
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def docx_bytes(text):
    import io
    import zipfile
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        archive.writestr('[Content_Types].xml', '<Types/>')
        archive.writestr('word/document.xml', f'<w:document><w:p><w:t>{text}</w:t></w:p></w:document>')
    return buffer.getvalue()


class AutomatedCheckTests(DiligenceTestCase):
    """Read everything, verify it, and send only exceptions to a person."""

    def setUp(self):
        super().setUp()
        self.auto_template = make_template(review_mode='exceptions')
        self.case = services.start_case(
            self.auto_template, self.manager, 'Auto case', agency_ref=str(self.agency.pk),
            counterparty_name='Acme Corp', counterparty_email='cfo@acme.example',
        )

    def upload(self, name='w9.pdf', data=PDF_BYTES, content_type='application/pdf', label='W-9'):
        return self.client.post(self.case.get_portal_path(), {
            'requirement': str(self.item(label).pk), 'submitter_name': 'Pat Smith',
            'file': SimpleUploadedFile(name, data, content_type=content_type),
        })

    def test_clean_document_is_accepted_automatically(self):
        with model_says(reply()):
            self.upload()
        item = self.item('W-9')
        self.assertEqual(item.status, 'accepted')
        self.assertIsNone(item.reviewed_by)
        self.assertTrue(item.was_auto_accepted)
        self.assertIn('Accepted automatically', item.status_history.first().comment)
        self.assertEqual(item.expires_on, timezone.localdate() + timedelta(days=365))
        self.assertContains(self.client.get(self.case.get_portal_path()), 'Checked and accepted')

    def test_attestation_is_accepted_without_any_model(self):
        self.client.post(self.case.get_portal_path(), {
            'requirement': str(self.item('Conflict attestation').pk), 'submitter_name': 'Pat Smith',
        })
        self.assertEqual(self.item('Conflict attestation').status, 'accepted')

    def test_deficient_document_goes_to_a_person_with_reasons(self):
        from core.models import Notification
        with model_says(reply(assessment='appears_deficient', missing=['signature'])):
            self.upload()
        item = self.item('W-9')
        self.assertEqual(item.status, 'submitted')
        self.assertTrue(item.is_flagged)
        self.assertIn('Does not appear to meet the requirement.', item.check_issues)
        self.assertTrue(Notification.objects.filter(recipient=self.manager, title='Needs review: W-9').exists())
        self.assertContains(self.client.get(self.case.get_portal_path()), 'signature')

    def test_signs_of_alteration_go_to_a_person_and_are_not_shown_to_the_submitter(self):
        concern = 'Name field uses a different typeface than the rest of the form'
        with model_says(reply(authenticity_concerns=[concern])):
            self.upload()
        item = self.item('W-9')
        self.assertEqual(item.status, 'submitted')
        self.assertIn(f'Possible alteration: {concern}', item.check_issues)
        page = self.client.get(self.case.get_portal_path())
        self.assertNotContains(page, 'typeface')
        self.assertNotContains(page, 'alteration')
        self.login(self.manager)
        self.assertContains(self.client.get(self.case.get_absolute_url()), 'different typeface')

    def test_always_human_and_missing_guidance_block_automatic_acceptance(self):
        item = self.item('W-9')
        item.always_human_review = True
        item.save()
        with model_says(reply()):
            self.upload()
        self.assertEqual(self.item('W-9').status, 'submitted')
        self.assertTrue(self.item('W-9').is_pre_verified)

        optional = self.item('Optional letter')
        self.assertEqual(optional.review_guidance, '')
        with model_says(reply()):
            self.upload(label='Optional letter')
        self.assertEqual(self.item('Optional letter').status, 'submitted')

    def test_confirm_every_item_mode_never_accepts_automatically(self):
        self.auto_template.review_mode = 'all'
        self.auto_template.save()
        with model_says(reply()):
            self.upload()
        self.assertEqual(self.item('W-9').status, 'submitted')

    def test_scanned_pdfs_and_photos_are_sent_to_the_model_as_they_are(self):
        with model_says(reply()) as call:
            self.upload()
        blocks = call.call_args.args[2]
        self.assertEqual(blocks[1]['type'], 'document')
        self.assertEqual(blocks[1]['source']['media_type'], 'application/pdf')
        self.assertIn('Outside party on this case: Acme Corp', blocks[0]['text'])

        other = services.start_case(self.auto_template, self.manager, 'Photo', agency_ref=str(self.agency.pk))
        self.case = other
        with model_says(reply()) as call:
            self.upload('w9-photo.png', png_bytes(), 'image/png')
        block = call.call_args.args[2][1]
        self.assertEqual((block['type'], block['source']['media_type']), ('image', 'image/png'))

    def test_word_files_are_read_as_text(self):
        with model_says(reply()) as call:
            self.upload('w9.docx', docx_bytes('Form W-9 signed by Pat Smith'),
                        'application/vnd.openxmlformats-officedocument.wordprocessingml.document')
        self.assertIn('Form W-9 signed by Pat Smith', call.call_args.args[2][1]['text'])

    def test_unreadable_file_goes_to_a_person(self):
        item = self.item('W-9')
        services.submit_requirement(
            item, submitter_name='Pat',
            uploaded_file=SimpleUploadedFile('w9.pdf', PDF_BYTES, content_type='application/pdf'),
        )
        document = item.documents.first()
        document.filename = 'w9.tiff'
        document.save()
        with model_says(reply()) as call:
            services.run_check(item)
        call.assert_not_called()
        item.refresh_from_db()
        self.assertEqual(item.ai_review['assessment'], 'not_checked')
        self.assertTrue(item.is_flagged)
        self.assertEqual(item.status, 'submitted')

    def test_no_answer_from_the_model_is_never_a_pass(self):
        with model_says(None):
            self.upload()
        item = self.item('W-9')
        self.assertEqual(item.status, 'submitted')
        self.assertTrue(item.is_flagged)


class FileForensicsTests(DiligenceTestCase):
    def document_for(self, case, name, data):
        item = case.requirements.get(label='W-9')
        services.submit_requirement(
            item, submitter_name='Pat', uploaded_file=SimpleUploadedFile(name, data),
        )
        return item.documents.first()

    def levels(self, document):
        return [(s['level'], s['text']) for s in checks.file_signals(document, checks.read_bytes(document))]

    def test_upload_is_fingerprinted(self):
        document = self.document_for(self.case, 'w9.pdf', PDF_BYTES)
        self.assertEqual(document.sha256, checks.sha256_of(PDF_BYTES))

    def test_same_file_under_a_different_party_is_a_concern(self):
        self.document_for(self.case, 'w9.pdf', PDF_BYTES)
        other = services.start_case(
            self.template, self.manager, 'Someone else', agency_ref=str(self.agency.pk),
            counterparty_email='owner@different.example',
        )
        signals = self.levels(self.document_for(other, 'w9.pdf', PDF_BYTES))
        self.assertEqual(signals[0][0], 'concern')
        self.assertIn('different outside party', signals[0][1])

    def test_same_file_from_the_same_party_is_only_a_note(self):
        self.document_for(self.case, 'w9.pdf', PDF_BYTES)
        again = services.start_case(
            self.template, self.manager, 'Next project', agency_ref=str(self.agency.pk),
            counterparty_email='cfo@acme.example',
        )
        self.assertEqual(self.levels(self.document_for(again, 'w9.pdf', PDF_BYTES))[0][0], 'note')

    def test_duplicates_are_not_matched_across_agencies(self):
        self.document_for(self.case, 'w9.pdf', PDF_BYTES)
        elsewhere = services.start_case(
            self.template, self.outsider, 'Elsewhere', agency_ref=str(self.other_agency.pk),
            counterparty_email='owner@different.example',
        )
        self.assertEqual(self.levels(self.document_for(elsewhere, 'w9.pdf', PDF_BYTES)), [])

    def test_pdf_made_in_an_image_editor_is_a_concern(self):
        document = self.document_for(self.case, 'w9.pdf', pdf_with_producer('Adobe Photoshop 25.0'))
        self.assertIn(('concern', 'PDF was produced with image-editing software (photoshop).'), self.levels(document))

    def test_online_pdf_editor_is_only_a_note(self):
        document = self.document_for(self.case, 'w9.pdf', pdf_with_producer('iLovePDF'))
        self.assertEqual([level for level, _text in self.levels(document)], ['note'])

    def test_ai_generator_metadata_in_an_image_is_a_concern(self):
        document = self.document_for(self.case, 'w9.png', png_bytes(parameters='a W-9 form, steps: 30'))
        signals = self.levels(document)
        self.assertEqual(signals[0][0], 'concern')
        self.assertIn('AI image generator', signals[0][1])

    def test_ordinary_files_raise_nothing(self):
        self.assertEqual(self.levels(self.document_for(self.case, 'w9.png', png_bytes())), [])

    def test_forensic_concern_blocks_automatic_acceptance(self):
        template = make_template(review_mode='exceptions')
        case = services.start_case(template, self.manager, 'Auto', agency_ref=str(self.agency.pk))
        with model_says(reply()):
            self.document_for(case, 'w9.pdf', pdf_with_producer('GIMP 2.10'))
        item = case.requirements.get(label='W-9')
        self.assertEqual(item.status, 'submitted')
        self.assertTrue(any('image-editing' in issue for issue in item.check_issues))


class RegistryTests(DiligenceTestCase):
    ACTIVE = {'name': 'ACME CORP.', 'status': 'Active', 'accountnumber': '1234567', 'business_type': 'Stock'}

    def verify(self, rows, **extracted):
        verifier = registry.CTBusinessActive()
        with mock.patch.object(registry.CTBusinessActive, '_fetch', return_value=rows) as fetch:
            outcome = verifier.verify(extracted, self.case)
        return outcome, fetch

    def test_active_business_is_verified(self):
        outcome, fetch = self.verify([self.ACTIVE], business_name='Acme Corp', business_id='1234567')
        self.assertEqual(outcome['status'], 'verified')
        self.assertIn("accountnumber = '1234567'", fetch.call_args.args[0])

    def test_inactive_business_is_an_issue_with_a_message_for_the_applicant(self):
        row = dict(self.ACTIVE, status='Forfeited')
        outcome, _fetch = self.verify([row], business_name='Acme Corp')
        self.assertEqual(outcome['status'], 'issue')
        self.assertIn('FORFEITED', outcome['summary'])
        self.assertIn('forfeited', outcome['applicant_message'])

    def test_unknown_business_and_name_mismatch_are_issues(self):
        outcome, _fetch = self.verify([], business_name='Nobody LLC')
        self.assertEqual(outcome['status'], 'issue')
        outcome, _fetch = self.verify([self.ACTIVE], business_name='Totally Different Inc', business_id='1234567')
        self.assertEqual(outcome['status'], 'issue')
        self.assertIn('does not match', outcome['summary'])

    def test_nothing_to_look_up_is_an_issue_and_makes_no_request(self):
        outcome, fetch = self.verify([self.ACTIVE])
        self.assertEqual(outcome['status'], 'issue')
        fetch.assert_not_called()

    def test_quotes_in_a_name_cannot_break_the_query(self):
        _outcome, fetch = self.verify([], business_name="O'Brien's LLC")
        self.assertIn("upper(name) = 'O''BRIEN''S LLC'", fetch.call_args.args[0])

    def test_registry_outage_and_unconnected_dmv_are_unavailable_not_passed(self):
        with mock.patch.object(registry.CTBusinessActive, '_fetch', side_effect=OSError('down')):
            outcome = registry.CTBusinessActive().verify({'business_name': 'Acme Corp'}, self.case)
        self.assertEqual(outcome['status'], 'unavailable')
        dmv = registry.get('ct_dmv_license_active').verify({'license_number': '123'}, self.case)
        self.assertEqual(dmv['status'], 'unavailable')

    def registry_case(self):
        template = make_template(review_mode='exceptions')
        stage = template.stages.get(name='Collect')
        RequirementDefinition.objects.create(
            template=template, stage=stage, order=5, label='Business registration',
            kind='information', responsible='external', registry_check='ct_business_active',
            review_guidance='Registered and active with the Secretary of the State.',
        )
        return services.start_case(
            template, self.manager, 'Registry case', agency_ref=str(self.agency.pk),
            counterparty_name='Acme Corp',
        )

    def answer(self, case, rows):
        item = case.requirements.get(label='Business registration')
        extracted = {'business_name': 'Acme Corp', 'business_id': '1234567'}
        with model_says(reply(extracted=extracted)) as call, \
                mock.patch.object(registry.CTBusinessActive, '_fetch', return_value=rows):
            self.client.post(case.get_portal_path(), {
                'requirement': str(item.pk), 'submitter_name': 'Pat',
                'response_text': 'Acme Corp, business ID 1234567',
            })
        return case.requirements.get(label='Business registration'), call

    def test_verified_registration_is_accepted_automatically(self):
        item, call = self.answer(self.registry_case(), [self.ACTIVE])
        self.assertEqual(item.status, 'accepted')
        self.assertEqual(item.ai_review['registry']['status'], 'verified')
        self.assertIn('business_id', call.call_args.args[2][0]['text'])

    def test_inactive_registration_goes_to_a_person_and_tells_the_applicant(self):
        case = self.registry_case()
        item, _call = self.answer(case, [dict(self.ACTIVE, status='Dissolved')])
        self.assertEqual(item.status, 'submitted')
        self.assertTrue(item.is_flagged)
        page = self.client.get(case.get_portal_path())
        self.assertContains(page, 'lists this business as dissolved')

    def test_seeded_template_uses_the_registry_and_guards_wiring_instructions(self):
        call_command('seed_diligence_templates', verbosity=0)
        seeded = DiligenceTemplate.objects.get(slug='grant-ldf-pre-award-diligence')
        self.assertEqual(
            seeded.requirements.get(label='Connecticut business registration').registry_check,
            'ct_business_active',
        )
        self.assertTrue(
            seeded.requirements.get(label='Wiring instructions on bank letterhead').always_human_review,
        )


class ExternalRecordTests(DiligenceTestCase):
    """Carrying another system's record number, ahead of any integration."""

    def test_case_can_be_started_with_an_external_record(self):
        self.login(self.manager)
        response = self.client.post(reverse('diligence:case-create'), {
            'template': str(self.template.pk), 'title': 'Harborview award',
            'counterparty_name': 'Harborview', 'counterparty_email': 'pm@harborview.example',
            'external_system': 'EUNA', 'external_ref': ' 2027-00418 ',
        })
        self.assertEqual(response.status_code, 302)
        case = DiligenceCase.objects.get(title='Harborview award')
        self.assertEqual(case.external_label, 'EUNA 2027-00418')
        self.assertContains(self.client.get(case.get_absolute_url()), 'EUNA 2027-00418')

    def test_default_system_prefills_the_form(self):
        self.login(self.manager)
        with override_settings(DILIGENCE_EXTERNAL_SYSTEM='EUNA'):
            response = self.client.get(reverse('diligence:case-create'))
        self.assertEqual(response.context['form'].fields['external_system'].initial, 'EUNA')

    def test_record_can_be_added_later_and_found_by_search_in_any_status(self):
        self.login(self.staff)
        response = self.client.post(reverse('diligence:case-update', kwargs={'pk': self.case.pk}), {
            'title': self.case.title, 'counterparty_name': 'Acme Corp',
            'counterparty_email': 'cfo@acme.example', 'external_system': 'EUNA',
            'external_ref': 'AW-7731',
        })
        self.assertEqual(response.status_code, 302)
        services.transition_case(self.case, self.staff, 'on_hold', 'Waiting')
        found = self.client.get(reverse('diligence:case-list') + '?q=aw-7731')
        self.assertContains(found, 'Acme Corp award')
        self.assertNotContains(self.client.get(reverse('diligence:case-list') + '?q=nope'), 'Acme Corp award')
        self.assertEqual(list(services.cases_for_external('AW-7731', 'euna')), [self.case])
        self.assertEqual(list(services.cases_for_external('AW-7731', 'other')), [])

    def test_external_record_is_private_to_staff_and_the_agency(self):
        self.case.external_system, self.case.external_ref = 'EUNA', 'AW-7731'
        self.case.save()
        self.assertNotContains(self.client.get(self.case.get_portal_path()), 'AW-7731')
        self.login(self.outsider)
        self.assertNotContains(self.client.get(reverse('diligence:case-list') + '?q=AW-7731'), 'Acme Corp award')
        self.assertEqual(
            self.client.get(reverse('diligence:case-update', kwargs={'pk': self.case.pk})).status_code, 404,
        )
