"""Configurable diligence and document-collection engine.

Two layers:

* **Templates** describe a flow: ordered stages, and the documents,
  attestations, information and staff checks required at each stage.
  Templates are data, edited in the app.
* **Cases** are a template applied to one subject (an application, an award,
  a recipient, or nothing at all). Starting a case copies the template's
  stages and requirements into the case, so later template edits never
  rewrite a case that is already under way, and a case can be customized on
  its own.

The module depends only on Keel and Django. The subject of a case is a
GenericForeignKey and tenancy is a string key (``agency_ref``), so nothing
here imports a host product's models.
"""
import secrets
from datetime import timedelta

from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.db import models
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from keel.core.models import (
    AbstractAttachment,
    AbstractStatusHistory,
    KeelBaseModel,
    WorkflowModelMixin,
)

from .workflows import CASE_WORKFLOW, REQUIREMENT_WORKFLOW

PORTAL_LINK_DAYS = 30


class RequirementKind(models.TextChoices):
    DOCUMENT = 'document', _('Document upload')
    ATTESTATION = 'attestation', _('Attestation')
    INFORMATION = 'information', _('Written answer')
    STAFF_CHECK = 'staff_check', _('Staff verification')


class Responsible(models.TextChoices):
    EXTERNAL = 'external', _('Outside party')
    INTERNAL = 'internal', _('Staff')


def _new_token():
    return secrets.token_urlsafe(32)


# ---------------------------------------------------------------------------
# Templates
# ---------------------------------------------------------------------------
class DiligenceTemplate(KeelBaseModel):
    """A reusable flow: stages plus the requirements at each stage."""

    name = models.CharField(max_length=200)
    slug = models.SlugField(max_length=220, unique=True)
    description = models.TextField(blank=True)
    agency_ref = models.CharField(
        max_length=64, blank=True, db_index=True,
        help_text=_('Owning agency key. Blank means shared with every agency.'),
    )
    is_active = models.BooleanField(
        default=True,
        help_text=_('Inactive templates cannot be used to start new cases.'),
    )
    auto_ai_check = models.BooleanField(
        _('check submissions with AI as they arrive'), default=True,
        help_text=_('Documents and written answers get an advisory AI pre-check on arrival. People still decide.'),
    )
    fast_track_min_completed = models.PositiveSmallIntegerField(
        _('completed cases before a party is treated as known'), default=2,
        help_text=_(
            'A new case for an outside party with at least this many completed '
            'cases starts as a priority. Staff can change that on any case. '
            'Set to 0 to leave it entirely to staff.'
        ),
    )
    fast_track_target_hours = models.PositiveSmallIntegerField(
        _('priority decision goal (hours)'), default=24,
        help_text=_(
            'Internal goal, never shown to the outside party: hours from a '
            'complete submission to a decision on a priority case.'
        ),
    )

    review_mode = models.CharField(
        _('who reviews submissions'), max_length=12,
        choices=[
            ('exceptions', _('Accept clean items automatically; people review exceptions')),
            ('all', _('People confirm every item')),
        ],
        default='exceptions',
        help_text=_(
            'With automatic acceptance, an item is accepted when it was read, '
            'checked and verified with no issue. Anything else goes to a person. '
            'Staff verifications and sign-offs are always done by people.'
        ),
    )
    standard_target_days = models.PositiveSmallIntegerField(
        _('standard decision target (days)'), null=True, blank=True,
        help_text=_(
            'Shown to outside parties as the expected time to a decision once '
            'everything is in. Leave blank to estimate from recent cases instead.'
        ),
    )

    class Meta:
        ordering = ['name']
        verbose_name = _('Diligence Template')
        verbose_name_plural = _('Diligence Templates')

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse('diligence:template-detail', kwargs={'pk': self.pk})

    @property
    def is_shared(self):
        return not self.agency_ref


class TemplateStage(KeelBaseModel):
    """One step of a template's flow. Stages run in ``order``."""

    template = models.ForeignKey(
        DiligenceTemplate, on_delete=models.CASCADE, related_name='stages',
    )
    order = models.PositiveIntegerField(default=0)
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    requires_signoff = models.BooleanField(
        default=False,
        help_text=_('A manager must sign off before the case moves past this stage.'),
    )

    class Meta:
        ordering = ['order', 'created_at']
        verbose_name = _('Template Stage')
        verbose_name_plural = _('Template Stages')

    def __str__(self):
        return f'{self.template.name}: {self.name}'


class RequirementDefinition(KeelBaseModel):
    """Something a template asks for at a stage."""

    template = models.ForeignKey(
        DiligenceTemplate, on_delete=models.CASCADE, related_name='requirements',
    )
    stage = models.ForeignKey(
        TemplateStage, on_delete=models.CASCADE, related_name='requirements',
    )
    order = models.PositiveIntegerField(default=0)
    label = models.CharField(max_length=255)
    instructions = models.TextField(
        blank=True,
        help_text=_('Shown to whoever has to satisfy this requirement.'),
    )
    kind = models.CharField(
        max_length=20, choices=RequirementKind.choices, default=RequirementKind.DOCUMENT,
    )
    responsible = models.CharField(
        max_length=10, choices=Responsible.choices, default=Responsible.EXTERNAL,
    )
    is_required = models.BooleanField(default=True)
    accepted_file_types = models.CharField(
        max_length=200, blank=True,
        help_text=_('Comma-separated extensions, for example "pdf,xlsx". Blank allows any permitted type.'),
    )
    valid_for_days = models.PositiveIntegerField(
        null=True, blank=True,
        help_text=_('If set, an accepted item expires this many days after acceptance.'),
    )
    review_guidance = models.TextField(
        blank=True,
        help_text=_(
            'What must be true for this item to be accepted. The automated check '
            'works from this, and will not accept an item automatically without it.'
        ),
    )
    registry_check = models.CharField(
        _('verify against a registry'), max_length=50, blank=True,
        help_text=_('Confirm what was submitted against an authoritative record.'),
    )
    always_human_review = models.BooleanField(
        _('always reviewed by a person'), default=False,
        help_text=_('Never accept this item automatically, however clean it looks.'),
    )

    class Meta:
        ordering = ['stage__order', 'order', 'created_at']
        verbose_name = _('Requirement Definition')
        verbose_name_plural = _('Requirement Definitions')

    def __str__(self):
        return self.label


# ---------------------------------------------------------------------------
# Cases
# ---------------------------------------------------------------------------
class DiligenceCase(WorkflowModelMixin, KeelBaseModel):
    """A template applied to one subject."""

    WORKFLOW = CASE_WORKFLOW

    class Status(models.TextChoices):
        OPEN = 'open', _('Open')
        ON_HOLD = 'on_hold', _('On hold')
        COMPLETE = 'complete', _('Complete')
        CANCELLED = 'cancelled', _('Cancelled')

    template = models.ForeignKey(
        DiligenceTemplate, on_delete=models.PROTECT, related_name='cases',
    )
    title = models.CharField(max_length=255)
    agency_ref = models.CharField(max_length=64, blank=True, db_index=True)
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.OPEN, db_index=True,
    )

    # What the case is about. Optional: a case can stand alone.
    subject_content_type = models.ForeignKey(
        ContentType, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )
    subject_object_id = models.CharField(max_length=255, blank=True)
    subject = GenericForeignKey('subject_content_type', 'subject_object_id')

    # Where this case lives in another system of record (a grants management
    # system, for example). Stored as plain text: no connection is implied.
    external_system = models.CharField(
        _('external system'), max_length=60, blank=True,
        help_text=_('The other system this case relates to, for example "EUNA".'),
    )
    external_ref = models.CharField(
        _('external record ID'), max_length=120, blank=True, db_index=True,
        help_text=_('The record number in that system.'),
    )

    # The outside party supplying documents. Plain fields, not a user account.
    counterparty_name = models.CharField(max_length=255, blank=True)
    counterparty_email = models.EmailField(blank=True)

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='diligence_cases_owned',
        help_text=_('Staff member working this case.'),
    )
    fast_track = models.BooleanField(
        default=False,
        help_text=_(
            'Internal priority for a party staff know and trust. An informal '
            'goal for staff, not a promise to the outside party.'
        ),
    )
    # Internal goal for priority cases. The clock starts when every required
    # outside item is in and stops again if something is sent back.
    submission_complete_at = models.DateTimeField(null=True, blank=True)
    decision_due_at = models.DateTimeField(null=True, blank=True, db_index=True)
    sla_alert_level = models.PositiveSmallIntegerField(default=0)

    due_date = models.DateField(null=True, blank=True)
    access_token = models.CharField(max_length=64, unique=True, default=_new_token)
    token_expires_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['subject_content_type', 'subject_object_id']),
        ]
        verbose_name = _('Diligence Case')
        verbose_name_plural = _('Diligence Cases')

    def __str__(self):
        return self.title

    def get_absolute_url(self):
        return reverse('diligence:case-detail', kwargs={'pk': self.pk})

    @property
    def external_label(self):
        """'EUNA 2027-00418', or '' when the case has no external record."""
        return ' '.join(part for part in (self.external_system, self.external_ref) if part)

    # -- outside link ------------------------------------------------------
    def get_portal_path(self):
        return reverse('diligence:portal', kwargs={'token': self.access_token})

    def rotate_token(self, days=PORTAL_LINK_DAYS):
        """Issue a new outside link, invalidating the old one."""
        self.access_token = _new_token()
        self.token_expires_at = timezone.now() + timedelta(days=days)
        self.save(update_fields=['access_token', 'token_expires_at', 'updated_at'])

    @property
    def portal_is_open(self):
        if self.status != self.Status.OPEN:
            return False
        return not self.token_expires_at or self.token_expires_at > timezone.now()

    # -- progress ----------------------------------------------------------
    @property
    def current_stage(self):
        """First stage that is not finished, or None when all are."""
        for stage in self.stages.all():
            if not stage.is_finished:
                return stage
        return None

    def progress(self):
        """Counts of required items, for progress bars and summaries."""
        required = [r for r in self.requirements.all() if r.is_required]
        done = [r for r in required if r.is_satisfied]
        total = len(required)
        return {
            'required': total,
            'done': len(done),
            'pct': int(len(done) * 100 / total) if total else 100,
            'awaiting_review': sum(
                1 for r in self.requirements.all()
                if r.status == CaseRequirement.Status.SUBMITTED
            ),
        }

    # -- decision clock ----------------------------------------------------
    @property
    def seconds_left(self):
        if not self.decision_due_at or self.status != self.Status.OPEN:
            return None
        return int((self.decision_due_at - timezone.now()).total_seconds())

    @property
    def is_overdue(self):
        left = self.seconds_left
        return left is not None and left < 0

    @property
    def clock_label(self):
        """'5h 20m left' or 'Past goal by 2h 05m'. Empty when no clock is running."""
        left = self.seconds_left
        if left is None:
            return ''
        hours, minutes = divmod(abs(left) // 60, 60)
        span = f'{hours}h {minutes:02d}m'
        return _('Past goal by %(span)s') % {'span': span} if left < 0 else _('%(span)s left') % {'span': span}

    @property
    def decided_within_target(self):
        """For a completed priority case: was the decision inside the goal?"""
        if not (self.completed_at and self.decision_due_at):
            return None
        return self.completed_at <= self.decision_due_at

    def completion_blockers(self):
        """Human-readable reasons the case cannot be completed. Empty when ready."""
        blockers = []
        open_items = [
            r.label for r in self.requirements.all()
            if r.is_required and not r.is_satisfied
        ]
        if open_items:
            blockers.append(
                _('%(n)d required item(s) outstanding') % {'n': len(open_items)}
            )
        unsigned = [
            s.name for s in self.stages.all()
            if s.requires_signoff and not s.signed_off_at
        ]
        if unsigned:
            blockers.append(
                _('sign-off missing for: %(names)s') % {'names': ', '.join(unsigned)}
            )
        return blockers


class CaseStage(KeelBaseModel):
    """A stage copied into a case from its template."""

    case = models.ForeignKey(DiligenceCase, on_delete=models.CASCADE, related_name='stages')
    order = models.PositiveIntegerField(default=0)
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    requires_signoff = models.BooleanField(default=False)
    signed_off_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='diligence_stage_signoffs',
    )
    signed_off_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['order', 'created_at']
        verbose_name = _('Case Stage')
        verbose_name_plural = _('Case Stages')

    def __str__(self):
        return f'{self.case.title}: {self.name}'

    @property
    def items_satisfied(self):
        return all(r.is_satisfied for r in self.requirements.all() if r.is_required)

    @property
    def is_finished(self):
        if not self.items_satisfied:
            return False
        return bool(self.signed_off_at) or not self.requires_signoff


class CaseRequirement(WorkflowModelMixin, KeelBaseModel):
    """One item on a case's checklist."""

    WORKFLOW = REQUIREMENT_WORKFLOW

    class Status(models.TextChoices):
        REQUESTED = 'requested', _('Requested')
        SUBMITTED = 'submitted', _('Submitted, awaiting review')
        ACCEPTED = 'accepted', _('Accepted')
        REJECTED = 'rejected', _('Rejected, resubmission needed')
        WAIVED = 'waived', _('Waived')

    case = models.ForeignKey(
        DiligenceCase, on_delete=models.CASCADE, related_name='requirements',
    )
    stage = models.ForeignKey(
        CaseStage, on_delete=models.CASCADE, related_name='requirements',
    )
    definition = models.ForeignKey(
        RequirementDefinition, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='case_requirements',
        help_text=_('Template item this was copied from. Blank for items added to the case directly.'),
    )
    order = models.PositiveIntegerField(default=0)
    label = models.CharField(max_length=255)
    instructions = models.TextField(blank=True)
    kind = models.CharField(
        max_length=20, choices=RequirementKind.choices, default=RequirementKind.DOCUMENT,
    )
    responsible = models.CharField(
        max_length=10, choices=Responsible.choices, default=Responsible.EXTERNAL,
    )
    is_required = models.BooleanField(default=True)
    accepted_file_types = models.CharField(max_length=200, blank=True)
    valid_for_days = models.PositiveIntegerField(null=True, blank=True)
    review_guidance = models.TextField(blank=True)
    registry_check = models.CharField(max_length=50, blank=True)
    always_human_review = models.BooleanField(default=False)

    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.REQUESTED, db_index=True,
    )
    response_text = models.TextField(blank=True)
    submitted_by_name = models.CharField(max_length=255, blank=True)
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='diligence_submissions',
    )
    submitted_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='diligence_reviews',
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_notes = models.TextField(blank=True)
    expires_on = models.DateField(null=True, blank=True)
    ai_review = models.JSONField(
        null=True, blank=True,
        help_text=_('Result of the automated check: what was read, verified and flagged.'),
    )

    class Meta:
        ordering = ['stage__order', 'order', 'created_at']
        verbose_name = _('Case Requirement')
        verbose_name_plural = _('Case Requirements')

    def __str__(self):
        return self.label

    @property
    def is_satisfied(self):
        return self.status in (self.Status.ACCEPTED, self.Status.WAIVED)

    @property
    def is_in(self):
        """The outside party has done their part, whether or not it is reviewed."""
        return self.status in (
            self.Status.SUBMITTED, self.Status.ACCEPTED, self.Status.WAIVED,
        )

    @property
    def ai_assessment(self):
        return (self.ai_review or {}).get('assessment', '')

    @property
    def check_issues(self):
        """Reasons the automated check sent this item to a person."""
        return list((self.ai_review or {}).get('issues') or [])

    @property
    def is_clean(self):
        """Read, checked and verified with nothing found."""
        if self.kind == RequirementKind.ATTESTATION:
            return True
        return self.ai_assessment == 'appears_to_meet' and not self.check_issues

    @property
    def is_pre_verified(self):
        """Submitted, clean, and waiting only for a person's confirmation."""
        return self.status == self.Status.SUBMITTED and self.is_clean

    @property
    def is_flagged(self):
        """Submitted and sent to a person because the check found something."""
        return self.status == self.Status.SUBMITTED and bool(self.check_issues)

    @property
    def was_auto_accepted(self):
        return bool((self.ai_review or {}).get('auto_accepted'))

    @property
    def can_auto_accept(self):
        """Whether policy allows accepting this item without a person."""
        if self.case.template.review_mode != 'exceptions' or self.always_human_review:
            return False
        if self.kind == RequirementKind.ATTESTATION:
            return True
        # Without stated criteria the check has nothing to verify against.
        return bool(self.review_guidance.strip()) and self.is_clean

    @property
    def is_external(self):
        return self.responsible == Responsible.EXTERNAL

    @property
    def allowed_extensions(self):
        return [
            ext.strip().lower().lstrip('.')
            for ext in self.accepted_file_types.split(',') if ext.strip()
        ]


class CaseDocument(AbstractAttachment):
    """A file supplied for a requirement."""

    requirement = models.ForeignKey(
        CaseRequirement, on_delete=models.CASCADE, related_name='documents',
    )
    uploaded_by_name = models.CharField(
        max_length=255, blank=True,
        help_text=_('Name given by an outside party uploading through the link.'),
    )
    sha256 = models.CharField(max_length=64, blank=True, db_index=True)

    class Meta(AbstractAttachment.Meta):
        verbose_name = _('Case Document')
        verbose_name_plural = _('Case Documents')


class CaseStatusHistory(AbstractStatusHistory):
    case = models.ForeignKey(
        DiligenceCase, on_delete=models.CASCADE, related_name='status_history',
    )

    class Meta(AbstractStatusHistory.Meta):
        verbose_name = _('Case Status History')
        verbose_name_plural = _('Case Status Histories')


class RequirementStatusHistory(AbstractStatusHistory):
    requirement = models.ForeignKey(
        CaseRequirement, on_delete=models.CASCADE, related_name='status_history',
    )

    class Meta(AbstractStatusHistory.Meta):
        verbose_name = _('Requirement Status History')
        verbose_name_plural = _('Requirement Status Histories')
