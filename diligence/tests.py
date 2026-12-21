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
from diligence import services, timeline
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


def make_template(agency_ref=''):
    template = DiligenceTemplate.objects.create(
        name='Test flow', slug=services.unique_slug('Test flow'), agency_ref=agency_ref,
    )
    collect = TemplateStage.objects.create(template=template, order=10, name='Collect')
    approve = TemplateStage.objects.create(
        template=template, order=20, name='Approve', requires_signoff=True,
    )
    common = {'template': template}
    RequirementDefinition.objects.create(
        stage=collect, order=10, label='W-9', kind='document', responsible='external',
        accepted_file_types='pdf', valid_for_days=365, **common,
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
                uploaded_file=SimpleUploadedFile('w9.docx', b'x'),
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
        with mock.patch('keel.core.ai.get_client', return_value=object()), \
                mock.patch('keel.core.ai.call_claude', return_value='not json'):
            with self.assertRaises(ValidationError):
                services.run_ai_precheck(item)
        item.refresh_from_db()
        self.assertIsNone(item.ai_review)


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
                mock.patch('diligence.services._document_text', return_value='Form W-9 signed'), \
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
