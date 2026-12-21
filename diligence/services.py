"""Operations on templates and cases. Views stay thin and call these."""
import hashlib
import logging
import os
from datetime import timedelta

from django.conf import settings

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.text import slugify
from django.utils.translation import gettext as _
from keel.core.audit import log_audit as _keel_log_audit

from . import notifications

from .models import (
    PORTAL_LINK_DAYS,
    CaseDocument,
    CaseRequirement,
    CaseStage,
    DiligenceCase,
    DiligenceTemplate,
    RequirementDefinition,
    RequirementKind,
    RequirementStatusHistory,
    Responsible,
    TemplateStage,
)

logger = logging.getLogger(__name__)


def log_audit(user, action, entity_type, entity_id, description=''):
    """Audit entries need a user. Outside-link actions are recorded in the
    item's status history instead, so skip the audit row for them."""
    if user is None:
        return
    _keel_log_audit(user, action, entity_type, entity_id, description)


AI_TEXT_LIMIT = 24000


# ---------------------------------------------------------------------------
# Templates
# ---------------------------------------------------------------------------
def unique_slug(name):
    base = slugify(name)[:200] or 'template'
    slug, n = base, 2
    while DiligenceTemplate.objects.filter(slug=slug).exists():
        slug = f'{base}-{n}'
        n += 1
    return slug


@transaction.atomic
def duplicate_template(template, user, agency_ref=''):
    """Copy a template with its stages and requirements, for customizing."""
    name = _('%(name)s (copy)') % {'name': template.name}
    copy = DiligenceTemplate.objects.create(
        name=name, slug=unique_slug(name), description=template.description,
        agency_ref=agency_ref, is_active=True, created_by=user,
        auto_ai_check=template.auto_ai_check,
        fast_track_min_completed=template.fast_track_min_completed,
        fast_track_target_hours=template.fast_track_target_hours,
        standard_target_days=template.standard_target_days,
        review_mode=template.review_mode,
    )
    for stage in template.stages.all():
        new_stage = TemplateStage.objects.create(
            template=copy, order=stage.order, name=stage.name,
            description=stage.description, requires_signoff=stage.requires_signoff,
            created_by=user,
        )
        for req in stage.requirements.all():
            RequirementDefinition.objects.create(
                template=copy, stage=new_stage, order=req.order, label=req.label,
                instructions=req.instructions, kind=req.kind,
                responsible=req.responsible, is_required=req.is_required,
                accepted_file_types=req.accepted_file_types,
                valid_for_days=req.valid_for_days,
                review_guidance=req.review_guidance,
                registry_check=req.registry_check,
                always_human_review=req.always_human_review, created_by=user,
            )
    log_audit(user, 'create', 'DiligenceTemplate', copy.pk,
              f'Duplicated template "{template.name}"')
    return copy


def next_order(queryset):
    last = queryset.order_by('-order').values_list('order', flat=True).first()
    return (last or 0) + 10


def move(obj, siblings, direction):
    """Swap ``obj`` with its neighbour in ``siblings`` (an ordered queryset)."""
    items = list(siblings)
    idx = next((i for i, item in enumerate(items) if item.pk == obj.pk), None)
    if idx is None:
        return
    swap = idx - 1 if direction == 'up' else idx + 1
    if swap < 0 or swap >= len(items):
        return
    items[idx], items[swap] = items[swap], items[idx]
    for position, item in enumerate(items, start=1):
        new_order = position * 10
        if item.order != new_order:
            item.order = new_order
            item.save(update_fields=['order', 'updated_at'])


# ---------------------------------------------------------------------------
# Cases
# ---------------------------------------------------------------------------
def completed_case_count(agency_ref, email):
    """How many cases this outside party has completed with this agency."""
    if not email:
        return 0
    return DiligenceCase.objects.filter(
        agency_ref=agency_ref, counterparty_email__iexact=email.strip(),
        status=DiligenceCase.Status.COMPLETE,
    ).count()


def qualifies_for_fast_track(template, agency_ref, email):
    needed = template.fast_track_min_completed
    return needed > 0 and completed_case_count(agency_ref, email) >= needed


@transaction.atomic
def start_case(template, user, title, agency_ref='', subject=None,
               counterparty_name='', counterparty_email='', due_date=None,
               external_system='', external_ref=''):
    """Create a case and copy the template's stages and requirements into it."""
    if not template.is_active:
        raise ValidationError(_('This template is inactive and cannot start new cases.'))
    if not template.stages.exists():
        raise ValidationError(_('This template has no stages yet.'))

    case = DiligenceCase(
        template=template, title=title, agency_ref=agency_ref,
        counterparty_name=counterparty_name, counterparty_email=counterparty_email,
        due_date=due_date, created_by=user, owner=user,
        external_system=external_system.strip(), external_ref=external_ref.strip(),
        fast_track=qualifies_for_fast_track(template, agency_ref, counterparty_email),
        token_expires_at=timezone.now() + timedelta(days=PORTAL_LINK_DAYS),
    )
    if subject is not None:
        case.subject_content_type = ContentType.objects.get_for_model(subject)
        case.subject_object_id = str(subject.pk)
    case.save()

    for stage in template.stages.all():
        case_stage = CaseStage.objects.create(
            case=case, order=stage.order, name=stage.name,
            description=stage.description, requires_signoff=stage.requires_signoff,
            created_by=user,
        )
        for req in stage.requirements.all():
            CaseRequirement.objects.create(
                case=case, stage=case_stage, definition=req, order=req.order,
                label=req.label, instructions=req.instructions, kind=req.kind,
                responsible=req.responsible, is_required=req.is_required,
                accepted_file_types=req.accepted_file_types,
                valid_for_days=req.valid_for_days,
                review_guidance=req.review_guidance,
                registry_check=req.registry_check,
                always_human_review=req.always_human_review, created_by=user,
            )
    log_audit(user, 'create', 'DiligenceCase', case.pk,
              f'Started case "{case.title}" from template "{template.name}"')
    return case


def cases_for_external(external_ref, external_system=''):
    """Cases carrying a record ID from another system. The hook an
    integration uses to find a case from the other side."""
    cases = DiligenceCase.objects.filter(external_ref__iexact=external_ref.strip())
    if external_system:
        cases = cases.filter(external_system__iexact=external_system.strip())
    return cases


def cases_for(subject):
    """Cases attached to a host-product object."""
    return DiligenceCase.objects.filter(
        subject_content_type=ContentType.objects.get_for_model(subject),
        subject_object_id=str(subject.pk),
    )


def validate_upload(requirement, uploaded_file):
    """Enforce the requirement's own extension list. Keel scans the content."""
    allowed = requirement.allowed_extensions
    if not allowed:
        return
    ext = os.path.splitext(uploaded_file.name)[1].lower().lstrip('.')
    if ext not in allowed:
        raise ValidationError(
            _('This item accepts %(types)s files only.') % {'types': ', '.join(allowed)}
        )


def _fingerprint(uploaded_file):
    """SHA-256 of an upload, so the same file can be recognized elsewhere."""
    digest = hashlib.sha256()
    uploaded_file.seek(0)
    for chunk in uploaded_file.chunks():
        digest.update(chunk)
    uploaded_file.seek(0)
    return digest.hexdigest()


def refresh_clock(case):
    """Start or stop the decision clock. Returns True when it just started.

    The clock runs while every required outside item is in (submitted,
    accepted or waived). Sending something back for correction stops it; it
    restarts, with a fresh window, when the correction arrives.
    """
    required = list(CaseRequirement.objects.filter(
        case=case, is_required=True, responsible=Responsible.EXTERNAL,
    ))
    complete = bool(required) and all(r.is_in for r in required)
    if complete and not case.submission_complete_at:
        now = timezone.now()
        case.submission_complete_at = now
        case.decision_due_at = (
            now + timedelta(hours=case.template.fast_track_target_hours)
            if case.fast_track else None
        )
        case.sla_alert_level = 0
        case.save(update_fields=[
            'submission_complete_at', 'decision_due_at', 'sla_alert_level', 'updated_at',
        ])
        return True
    if not complete and case.submission_complete_at:
        case.submission_complete_at = None
        case.decision_due_at = None
        case.sla_alert_level = 0
        case.save(update_fields=[
            'submission_complete_at', 'decision_due_at', 'sla_alert_level', 'updated_at',
        ])
    return False


@transaction.atomic
def _record_submission(requirement, user, submitter_name, uploaded_file, response_text):
    case = requirement.case
    if case.status != DiligenceCase.Status.OPEN:
        raise ValidationError(_('This case is not open for submissions.'))
    replacing = requirement.status == CaseRequirement.Status.SUBMITTED
    if not replacing and requirement.status not in (
        CaseRequirement.Status.REQUESTED, CaseRequirement.Status.REJECTED,
    ):
        raise ValidationError(_('This item has already been accepted.'))

    if requirement.kind == RequirementKind.DOCUMENT:
        if uploaded_file is None:
            raise ValidationError(_('Choose a file to upload.'))
        validate_upload(requirement, uploaded_file)
        document = CaseDocument(
            requirement=requirement, file=uploaded_file,
            filename=os.path.basename(uploaded_file.name)[:255],
            content_type=(getattr(uploaded_file, 'content_type', '') or '')[:100],
            visibility=CaseDocument.Visibility.EXTERNAL,
            uploaded_by=user, uploaded_by_name=submitter_name,
        )
        document.full_clean(exclude=['requirement'])
        document.sha256 = _fingerprint(uploaded_file)
        document.save()
    elif requirement.kind == RequirementKind.ATTESTATION:
        if not submitter_name.strip() and user is None:
            raise ValidationError(_('Type your full name to attest.'))
    elif requirement.kind == RequirementKind.INFORMATION:
        if not response_text.strip():
            raise ValidationError(_('Enter a response.'))
    else:
        raise ValidationError(_('Staff verifications are completed by staff, not submitted.'))

    requirement.response_text = response_text.strip()
    requirement.submitted_by = user
    requirement.submitted_by_name = submitter_name.strip() or (
        user.get_full_name() or user.get_username() if user else ''
    )
    requirement.submitted_at = timezone.now()
    requirement.ai_review = None
    requirement.save(update_fields=[
        'response_text', 'submitted_by', 'submitted_by_name', 'submitted_at',
        'ai_review', 'updated_at',
    ])
    via = '' if user else f'Via outside link: {requirement.submitted_by_name}'
    if replacing:
        # No status change, but the replacement belongs in the item's history.
        RequirementStatusHistory.objects.create(
            requirement=requirement, old_status=requirement.status,
            new_status=requirement.status, changed_by=user,
            comment=('Replaced. ' + via).strip(),
        )
    else:
        requirement.transition('submitted', user=user, comment=via)
    log_audit(user, 'submit', 'CaseRequirement', requirement.pk,
              f'Submitted "{requirement.label}" on case "{case.title}"')


def submit_requirement(requirement, *, user=None, submitter_name='',
                       uploaded_file=None, response_text='', base_url=''):
    """Record a submission from staff (``user``) or the outside link (no user).

    An item that is submitted but not yet reviewed can be replaced, so the
    outside party can fix a problem the pre-check points out straight away.
    """
    _record_submission(requirement, user, submitter_name, uploaded_file, response_text)
    case = requirement.case
    if requirement.kind == RequirementKind.ATTESTATION or (
        case.template.auto_ai_check and getattr(settings, 'DILIGENCE_AI_INLINE', True)
    ):
        auto_check(requirement, base_url)
    if refresh_clock(case):
        notifications.submission_complete(case)
        notifications.party_submission_received(case, base_url)
    elif user is None:
        notifications.item_submitted(case, requirement)
    return requirement


@transaction.atomic
def _record_review(requirement, user, target_status, notes):
    if requirement.case.status != DiligenceCase.Status.OPEN:
        raise ValidationError(_('This case is not open.'))
    if (
        target_status == CaseRequirement.Status.ACCEPTED
        and requirement.status == CaseRequirement.Status.REQUESTED
        and requirement.kind != RequirementKind.STAFF_CHECK
    ):
        raise ValidationError(_('Nothing has been submitted for this item yet.'))
    requirement.transition(target_status, user=user, comment=notes)
    requirement.reviewed_by = user
    requirement.reviewed_at = timezone.now()
    requirement.review_notes = notes
    requirement.expires_on = None
    if target_status == CaseRequirement.Status.ACCEPTED and requirement.valid_for_days:
        requirement.expires_on = timezone.localdate() + timedelta(days=requirement.valid_for_days)
    requirement.save(update_fields=[
        'reviewed_by', 'reviewed_at', 'review_notes', 'expires_on', 'updated_at',
    ])
    if target_status == CaseRequirement.Status.REQUESTED:
        # Reopening an item invalidates any sign-off that relied on it.
        stage = requirement.stage
        if stage.signed_off_at:
            stage.signed_off_at = None
            stage.signed_off_by = None
            stage.save(update_fields=['signed_off_at', 'signed_off_by', 'updated_at'])
    log_audit(user, 'update', 'CaseRequirement', requirement.pk,
              f'Marked "{requirement.label}" {target_status} on case "{requirement.case.title}"')


def _stage_awaits_signoff(stage_pk):
    stage = CaseStage.objects.get(pk=stage_pk)
    return stage.requires_signoff and not stage.signed_off_at and stage.items_satisfied


def review_requirement(requirement, user, target_status, notes='', base_url=''):
    """Accept, reject, waive or reopen an item. The workflow enforces roles."""
    stage = requirement.stage
    was_waiting = _stage_awaits_signoff(stage.pk)
    _record_review(requirement, user, target_status, notes)
    case = requirement.case
    if refresh_clock(case):
        notifications.submission_complete(case)
        notifications.party_submission_received(case, base_url)
    if target_status == CaseRequirement.Status.REJECTED and requirement.is_external:
        notifications.party_item_rejected(case, requirement, base_url)
    if not was_waiting and _stage_awaits_signoff(stage.pk):
        notifications.signoff_needed(case, stage, actor=user)
    return requirement


def accept_pre_verified(case, user):
    """Accept, in one action, every submitted item that needs only confirmation.

    A person still makes the decision: this is the one click that replaces
    opening each item the pre-check already found in order.
    """
    accepted = 0
    for requirement in CaseRequirement.objects.filter(
        case=case, status=CaseRequirement.Status.SUBMITTED,
    ).select_related('case', 'stage'):
        if requirement.is_pre_verified:
            note = (
                'Attestation on file' if requirement.kind == RequirementKind.ATTESTATION
                else 'Accepted on AI pre-check: appears to meet the requirement'
            )
            review_requirement(requirement, user, CaseRequirement.Status.ACCEPTED, note)
            accepted += 1
    return accepted


def assign_case(case, user):
    case.owner = user
    case.save(update_fields=['owner', 'updated_at'])
    log_audit(user, 'update', 'DiligenceCase', case.pk, f'Took ownership of case "{case.title}"')
    return case


def set_fast_track(case, user, enabled):
    """Staff mark a case as a priority, or not, at their own discretion."""
    case.fast_track = enabled
    if case.submission_complete_at:
        case.decision_due_at = (
            case.submission_complete_at + timedelta(hours=case.template.fast_track_target_hours)
            if enabled else None
        )
        case.sla_alert_level = 0
    case.save(update_fields=['fast_track', 'decision_due_at', 'sla_alert_level', 'updated_at'])
    log_audit(user, 'update', 'DiligenceCase', case.pk,
              f'Priority turned {"on" if enabled else "off"} for case "{case.title}"')
    return case


def sign_off_stage(stage, user):
    if stage.case.status != DiligenceCase.Status.OPEN:
        raise ValidationError(_('This case is not open.'))
    if not stage.requires_signoff:
        raise ValidationError(_('This stage does not need a sign-off.'))
    if not stage.items_satisfied:
        raise ValidationError(_('Every required item in this stage must be accepted or waived first.'))
    earlier = stage.case.stages.filter(order__lt=stage.order)
    if any(not s.is_finished for s in earlier):
        raise ValidationError(_('Earlier stages must be finished first.'))
    stage.signed_off_by = user
    stage.signed_off_at = timezone.now()
    stage.save(update_fields=['signed_off_by', 'signed_off_at', 'updated_at'])
    log_audit(user, 'approve', 'CaseStage', stage.pk,
              f'Signed off stage "{stage.name}" on case "{stage.case.title}"')
    return stage


def transition_case(case, user, target_status, comment=''):
    case.transition(target_status, user=user, comment=comment)
    case.completed_at = timezone.now() if target_status == DiligenceCase.Status.COMPLETE else None
    case.save(update_fields=['completed_at', 'updated_at'])
    log_audit(user, 'status_change', 'DiligenceCase', case.pk,
              f'Case "{case.title}" moved to {target_status}')
    if target_status == DiligenceCase.Status.COMPLETE:
        notifications.case_completed(case, actor=user)
        notifications.party_case_completed(case)
    return case


def run_sla_alerts(now=None):
    """Nudge, once each, when a priority case is close to or past its internal goal."""
    now = now or timezone.now()
    warn_window = timedelta(hours=getattr(settings, 'DILIGENCE_SLA_WARN_HOURS', 6))
    counts = {'due_soon': 0, 'overdue': 0}
    cases = DiligenceCase.objects.filter(
        status=DiligenceCase.Status.OPEN, decision_due_at__isnull=False, sla_alert_level__lt=2,
    ).select_related('owner', 'created_by', 'template')
    for case in cases:
        level = 2 if case.decision_due_at <= now else 1 if case.decision_due_at - now <= warn_window else 0
        if level <= case.sla_alert_level:
            continue
        if level == 2:
            notifications.decision_overdue(case)
            counts['overdue'] += 1
        else:
            notifications.decision_due_soon(case)
            counts['due_soon'] += 1
        case.sla_alert_level = level
        case.save(update_fields=['sla_alert_level', 'updated_at'])
    return counts


def fast_track_scorecard(cases, days=90):
    """Share of recent priority decisions made inside the internal goal."""
    since = timezone.now() - timedelta(days=days)
    decided = [
        c for c in cases.filter(
            status=DiligenceCase.Status.COMPLETE, fast_track=True,
            completed_at__gte=since, decision_due_at__isnull=False,
        )
    ]
    on_time = sum(1 for c in decided if c.decided_within_target)
    return {
        'decided': len(decided), 'on_time': on_time, 'days': days,
        'pct': int(on_time * 100 / len(decided)) if decided else None,
    }


# ---------------------------------------------------------------------------
# Automated checks, and what happens after them
# ---------------------------------------------------------------------------
AUTO_NOTE = 'Accepted automatically: read, checked and verified with no issues.'
ATTESTATION_NOTE = 'Accepted automatically: attestation on file.'


def ai_available():
    """Whether a deployment-wide Anthropic key is configured.

    Checked directly so the common "no key" case stays quiet in the logs.
    """
    return bool(
        getattr(settings, 'ANTHROPIC_API_KEY', None) or os.environ.get('ANTHROPIC_API_KEY')
    )


def _apply_outcome(requirement, base_url=''):
    """Accept a clean item automatically, or send a flagged one to a person."""
    if requirement.status != CaseRequirement.Status.SUBMITTED:
        return
    if requirement.can_auto_accept:
        note = ATTESTATION_NOTE if requirement.kind == RequirementKind.ATTESTATION else AUTO_NOTE
        if requirement.ai_review is not None:
            requirement.ai_review['auto_accepted'] = True
            requirement.save(update_fields=['ai_review', 'updated_at'])
        review_requirement(requirement, None, CaseRequirement.Status.ACCEPTED, note, base_url=base_url)
    elif requirement.check_issues:
        notifications.item_flagged(requirement.case, requirement, requirement.check_issues)


def run_check(requirement, base_url=''):
    """Run the automated check now and act on the result.

    Raises ``ValidationError`` when the check is not configured or there is
    nothing to check.
    """
    from . import checks

    review = checks.run(requirement)
    _apply_outcome(requirement, base_url)
    return review


# Kept for callers that used the earlier name.
run_ai_precheck = run_check


def auto_check(requirement, base_url=''):
    """Check a new submission as it arrives. Never raises.

    Attestations need no reading. Documents and written answers are checked
    when the automated check is configured; otherwise they wait for a person.
    """
    try:
        if requirement.kind == RequirementKind.ATTESTATION:
            _apply_outcome(requirement, base_url)
            return None
        if requirement.kind not in (RequirementKind.DOCUMENT, RequirementKind.INFORMATION):
            return None
        if not ai_available():
            return None
        return run_check(requirement, base_url)
    except ValidationError:
        return None
    except Exception:
        logger.exception('Automated check failed for requirement %s', requirement.pk)
        return None


def process_ai_queue(limit=25):
    """Check submissions that arrived without one (for the scheduled job)."""
    if not ai_available():
        return 0
    pending = CaseRequirement.objects.filter(
        status=CaseRequirement.Status.SUBMITTED, ai_review__isnull=True,
        kind__in=[RequirementKind.DOCUMENT, RequirementKind.INFORMATION],
        case__status=DiligenceCase.Status.OPEN, case__template__auto_ai_check=True,
    ).select_related('case__template', 'stage')[:limit]
    return sum(1 for requirement in pending if auto_check(requirement))
