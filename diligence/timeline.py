"""The outside party's tracking view: where the request is, what has
happened, and when to expect a decision.

Everything here is safe to show someone outside the organization. It never
includes staff names, internal notes, or the individual checks staff perform:
internal work appears only as a stage that is upcoming, in progress or done.
"""
import statistics
from datetime import timedelta

from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from .models import CaseRequirement, DiligenceCase, Responsible

DONE, CURRENT, UPCOMING = 'done', 'current', 'upcoming'
MIN_HISTORY = 3


def typical_review_days(case):
    """How long a decision usually takes once everything is in, in days.

    The template's stated target wins. Otherwise the median of this
    template's own recent decisions in the same agency, once there are
    enough of them to mean something. Otherwise unknown.
    """
    template = case.template
    if template.standard_target_days:
        return template.standard_target_days, 'target'
    spans = [
        (c.completed_at - c.submission_complete_at).total_seconds()
        for c in DiligenceCase.objects.filter(
            template=template, agency_ref=case.agency_ref,
            status=DiligenceCase.Status.COMPLETE,
            completed_at__isnull=False, submission_complete_at__isnull=False,
        ).order_by('-completed_at')[:50]
    ]
    if len(spans) < MIN_HISTORY:
        return None, ''
    return max(1, -(-int(statistics.median(spans)) // 86400)), 'history'


def _outside_items(case):
    return [r for r in case.requirements.all() if r.responsible == Responsible.EXTERNAL]


def _stage_finished_at(stage):
    """When a finished stage was finished, as best the record shows."""
    if stage.signed_off_at:
        return stage.signed_off_at
    times = [r.reviewed_at for r in stage.requirements.all() if r.is_required and r.reviewed_at]
    return max(times) if times else None


def _waiting_detail(case, days, basis):
    """What to expect once the outside party has sent everything."""
    if case.fast_track:
        return _(
            'You are on the fast track: a decision within %(hours)d hours of your last item.'
        ) % {'hours': case.template.fast_track_target_hours}
    if days and basis == 'target':
        return ngettext(
            'Once everything is in, our target for a decision is %(days)d day.',
            'Once everything is in, our target for a decision is %(days)d days.', days,
        ) % {'days': days}
    if days:
        return ngettext(
            'Once everything is in, a decision usually takes about %(days)d day.',
            'Once everything is in, a decision usually takes about %(days)d days.', days,
        ) % {'days': days}
    return _('The review starts as soon as everything is in.')


def expectation(case, outstanding):
    """One headline and one line of timing, for the top of the page."""
    status = case.Status
    if case.status == status.COMPLETE:
        detail = ''
        if case.submission_complete_at and case.completed_at:
            hours = max(1, round((case.completed_at - case.submission_complete_at).total_seconds() / 3600))
            detail = _('Decided %(hours)d hours after we had everything.') % {'hours': hours}
        return {'headline': _('Review complete'), 'detail': detail, 'when': case.completed_at, 'tone': 'success'}
    if case.status == status.CANCELLED:
        return {'headline': _('Request closed'), 'detail': '', 'when': None, 'tone': 'muted'}
    if case.status == status.ON_HOLD:
        return {
            'headline': _('Review paused'), 'when': None, 'tone': 'warning',
            'detail': _('We have paused this review and will be in touch. Nothing is needed from you right now.'),
        }

    days, basis = typical_review_days(case)
    if outstanding:
        detail = _waiting_detail(case, days, basis)
        return {
            'headline': ngettext(
                'Waiting on %(n)d item from you', 'Waiting on %(n)d items from you', outstanding,
            ) % {'n': outstanding},
            'detail': detail, 'when': None, 'tone': 'info',
        }

    if case.decision_due_at:
        return {
            'headline': _('In review'), 'when': case.decision_due_at, 'tone': 'success',
            'detail': _('Decision expected by'), 'late': case.decision_due_at < timezone.now(),
        }
    if days and case.submission_complete_at:
        estimate = case.submission_complete_at + timedelta(days=days)
        return {
            'headline': _('In review'), 'when': estimate, 'tone': 'info', 'approximate': True,
            'detail': (
                _('Our target for a decision is') if basis == 'target'
                else _('Based on recent requests like yours, expect a decision around')
            ),
            'late': estimate < timezone.now(),
        }
    return {
        'headline': _('In review'), 'when': None, 'tone': 'info',
        'detail': _('We have everything and will write as soon as there is a decision.'),
    }


def milestones(case):
    """The fixed sequence of steps, each done, current or upcoming."""
    items = _outside_items(case)
    required = [r for r in items if r.is_required]
    received = sum(1 for r in required if r.is_in)
    steps = [{
        'label': _('Request opened'), 'done': True, 'at': case.created_at, 'detail': '',
    }, {
        'label': _('Everything received from you'),
        'done': bool(case.submission_complete_at), 'at': case.submission_complete_at,
        'detail': (
            '' if case.submission_complete_at or not required
            else _('%(got)d of %(total)d received') % {'got': received, 'total': len(required)}
        ),
    }]
    for stage in case.stages.all():
        stage_required = [r for r in stage.requirements.all() if r.is_required]
        outside = [r for r in stage_required if r.responsible == Responsible.EXTERNAL]
        finished = stage.is_finished
        detail = ''
        if outside and not finished:
            accepted = sum(1 for r in outside if r.is_satisfied)
            detail = _('%(got)d of %(total)d of your items accepted') % {'got': accepted, 'total': len(outside)}
        steps.append({
            'label': stage.name, 'done': finished,
            'at': _stage_finished_at(stage) if finished else None, 'detail': detail,
        })
    complete = case.status == case.Status.COMPLETE
    steps.append({
        'label': _('Decision'), 'done': complete, 'at': case.completed_at if complete else None,
        'detail': '',
    })

    current_marked = False
    for step in steps:
        if step['done']:
            step['state'] = DONE
        elif not current_marked and case.status == case.Status.OPEN:
            step['state'] = CURRENT
            current_marked = True
        else:
            step['state'] = UPCOMING
    return steps


def _item_event(entry):
    """Wording for one change to one of the outside party's items."""
    status = CaseRequirement.Status
    if entry.new_status == status.SUBMITTED:
        if entry.old_status == status.SUBMITTED:
            return _('Replacement received: %(label)s'), ''
        return _('Received: %(label)s'), ''
    if entry.new_status == status.REJECTED:
        # The reviewer's note on a rejection is written for the submitter.
        return _('Sent back for correction: %(label)s'), entry.comment
    wording = {
        status.ACCEPTED: _('Accepted: %(label)s'),
        status.WAIVED: _('No longer needed: %(label)s'),
    }
    return wording.get(entry.new_status, _('Reopened: %(label)s')), ''


def events(case):
    """What has happened so far, newest first."""
    log = [(case.created_at, _('Request opened'), '')]
    for requirement in _outside_items(case):
        for entry in requirement.status_history.all():
            text, note = _item_event(entry)
            log.append((entry.changed_at, text % {'label': requirement.label}, note))
    if case.submission_complete_at:
        log.append((case.submission_complete_at, _('Everything received. Review under way.'), ''))
    for stage in case.stages.all():
        has_outside = any(r.responsible == Responsible.EXTERNAL for r in stage.requirements.all())
        finished_at = _stage_finished_at(stage) if stage.is_finished else None
        if finished_at and not has_outside:
            log.append((finished_at, _('Step complete: %(stage)s') % {'stage': stage.name}, ''))
    case_status = case.Status
    labels = {
        case_status.ON_HOLD: _('Review paused'),
        case_status.COMPLETE: _('Decision made: review complete'),
        case_status.CANCELLED: _('Request closed'),
    }
    for entry in case.status_history.all():
        if entry.new_status == case_status.OPEN:
            text = _('Review resumed') if entry.old_status == case_status.ON_HOLD else _('Review reopened')
        else:
            text = labels.get(entry.new_status)
        if text:
            log.append((entry.changed_at, text, ''))
    log.sort(key=lambda row: row[0], reverse=True)
    return [{'at': at, 'text': text, 'note': note} for at, text, note in log]


def build(case):
    outstanding = sum(1 for r in _outside_items(case) if r.is_required and not r.is_in)
    return {
        'expectation': expectation(case, outstanding),
        'milestones': milestones(case),
        'events': events(case),
    }
