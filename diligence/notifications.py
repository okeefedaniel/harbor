"""Notifications for the diligence engine.

Staff are notified through ``keel.notifications`` (in-app plus email, honoring
each person's preferences). The outside party is not a user, so they get a
plain email with their submission link.

Nothing here may break the action that triggered it: every send is wrapped.
"""
import logging

from django.conf import settings
from django.core.mail import send_mail
from django.utils import timezone
from django.utils.module_loading import import_string
from django.utils.translation import gettext as _

logger = logging.getLogger(__name__)

CATEGORY = 'Diligence'

TYPES = [
    # key, label, description, channels, priority
    ('diligence_item_submitted', 'Diligence item submitted',
     'An outside party submitted an item on one of your cases.', ['in_app'], 'low'),
    ('diligence_item_flagged', 'Diligence item needs review',
     'The automated check found an issue with a submission and sent it to a person.',
     ['in_app', 'email'], 'medium'),
    ('diligence_submission_complete', 'Diligence submission complete',
     'Everything requested from the outside party has arrived and is ready for review.',
     ['in_app', 'email'], 'high'),
    ('diligence_signoff_needed', 'Diligence sign-off needed',
     'A stage is ready for a manager sign-off.', ['in_app', 'email'], 'medium'),
    ('diligence_decision_due_soon', 'Diligence priority goal approaching',
     'A priority case is close to its internal decision goal.', ['in_app', 'email'], 'medium'),
    ('diligence_decision_overdue', 'Diligence priority goal passed',
     'A priority case has passed its internal decision goal.', ['in_app', 'email'], 'high'),
    ('diligence_case_completed', 'Diligence case completed',
     'A diligence case you work on was completed.', ['in_app'], 'low'),
]


def register_types():
    from keel.notifications import NotificationType, register

    for key, label, description, channels, priority in TYPES:
        register(NotificationType(
            key=key, label=label, description=description, category=CATEGORY,
            default_channels=channels, priority=priority,
        ))


# ---------------------------------------------------------------------------
# Staff
# ---------------------------------------------------------------------------
def _managers(case):
    """Managers for the case's agency, from the host product's resolver.

    ``DILIGENCE_STAFF_RESOLVER`` is a dotted path to
    ``callable(agency_ref, managers_only) -> iterable of users``. Without it,
    only the case owner and creator are notified.
    """
    path = getattr(settings, 'DILIGENCE_STAFF_RESOLVER', '')
    if not path:
        return []
    try:
        return list(import_string(path)(case.agency_ref, True))
    except Exception:
        logger.exception('Diligence staff resolver failed')
        return []


def staff_recipients(case, include_managers=False):
    people = [case.owner or case.created_by]
    if include_managers:
        people.extend(_managers(case))
    seen, unique = set(), []
    for person in people:
        if person is not None and person.pk not in seen:
            seen.add(person.pk)
            unique.append(person)
    return unique


def notify_staff(event, case, title, message, include_managers=False, actor=None, priority=None):
    try:
        from keel.notifications.dispatch import notify

        recipients = staff_recipients(case, include_managers)
        if not recipients:
            return
        notify(
            event=event, actor=actor, recipients=recipients, context={'case': case},
            title=title, message=message, link=case.get_absolute_url(), priority=priority,
        )
    except Exception:
        logger.exception('Diligence notification %s failed for case %s', event, case.pk)


def item_submitted(case, requirement):
    notify_staff(
        'diligence_item_submitted', case,
        _('Item submitted: %(label)s') % {'label': requirement.label},
        _('%(who)s submitted "%(label)s" on %(case)s.') % {
            'who': requirement.submitted_by_name or _('The outside party'),
            'label': requirement.label, 'case': case.title,
        },
    )


def item_flagged(case, requirement, issues):
    notify_staff(
        'diligence_item_flagged', case,
        _('Needs review: %(label)s') % {'label': requirement.label},
        _('"%(label)s" on %(case)s was sent to you for review: %(why)s') % {
            'label': requirement.label, 'case': case.title, 'why': ' '.join(issues[:3]),
        },
    )


def submission_complete(case):
    if case.fast_track and case.decision_due_at:
        message = _(
            'Everything requested for %(case)s has arrived. This is a priority '
            'case: the goal is a decision by %(due)s.'
        ) % {'case': case.title, 'due': _when(case.decision_due_at)}
    else:
        message = _('Everything requested for %(case)s has arrived and is ready for review.') % {
            'case': case.title,
        }
    notify_staff(
        'diligence_submission_complete', case,
        _('Ready for review: %(case)s') % {'case': case.title}, message,
        include_managers=case.fast_track,
    )


def signoff_needed(case, stage, actor=None):
    notify_staff(
        'diligence_signoff_needed', case,
        _('Sign-off needed: %(case)s') % {'case': case.title},
        _('Stage "%(stage)s" on %(case)s is ready for your sign-off.') % {
            'stage': stage.name, 'case': case.title,
        },
        include_managers=True, actor=actor,
    )


def decision_due_soon(case):
    notify_staff(
        'diligence_decision_due_soon', case,
        _('Priority goal approaching: %(case)s') % {'case': case.title},
        _('The goal for a decision on %(case)s is %(due)s.') % {
            'case': case.title, 'due': _when(case.decision_due_at),
        },
        include_managers=True,
    )


def decision_overdue(case):
    notify_staff(
        'diligence_decision_overdue', case,
        _('Priority goal passed: %(case)s') % {'case': case.title},
        _('The goal for a decision on %(case)s was %(due)s.') % {
            'case': case.title, 'due': _when(case.decision_due_at),
        },
        include_managers=True,
    )


def case_completed(case, actor=None):
    notify_staff(
        'diligence_case_completed', case,
        _('Completed: %(case)s') % {'case': case.title},
        _('%(case)s was completed.') % {'case': case.title}, actor=actor,
    )


# ---------------------------------------------------------------------------
# Outside party
# ---------------------------------------------------------------------------
def _when(moment):
    return timezone.localtime(moment).strftime('%a %b %-d, %-I:%M %p')


def portal_link(case, base_url=''):
    base = (base_url or getattr(settings, 'KEEL_PRODUCT_BASE_URL', '')).rstrip('/')
    return f'{base}{case.get_portal_path()}' if base else ''


def _email_party(case, subject, lines):
    if not case.counterparty_email:
        return False
    greeting = _('Hello %(name)s,') % {'name': case.counterparty_name} if case.counterparty_name else _('Hello,')
    try:
        send_mail(subject, '\n\n'.join([greeting, *[line for line in lines if line]]),
                  None, [case.counterparty_email])
        return True
    except Exception:
        logger.exception('Could not email the outside party for case %s', case.pk)
        return False


def party_submission_received(case, base_url=''):
    """Confirm that everything is in and say what to expect next."""
    # Priority handling is internal: every outside party gets the same
    # standard expectation, so an early decision is a pleasant surprise.
    from .timeline import typical_review_days

    days, basis = typical_review_days(case)
    if days and basis == 'target':
        promise = _(
            'It is now with our team for review. Our target for a decision is %(days)d days.'
        ) % {'days': days}
    elif days:
        promise = _(
            'It is now with our team for review. A decision usually takes about %(days)d days.'
        ) % {'days': days}
    else:
        promise = _('It is now with our team for review. We will write as soon as there is a decision.')
    link = portal_link(case, base_url)
    return _email_party(
        case, _('We have everything we need: %(case)s') % {'case': case.title},
        [
            _('Thank you. Everything requested for %(case)s has been received.') % {'case': case.title},
            promise,
            _('You can follow progress here: %(link)s') % {'link': link} if link else '',
        ],
    )


def party_item_rejected(case, requirement, base_url=''):
    link = portal_link(case, base_url)
    return _email_party(
        case, _('One item needs a correction: %(case)s') % {'case': case.title},
        [
            _('One item for %(case)s needs to be corrected and sent again:') % {'case': case.title},
            f'{requirement.label}: {requirement.review_notes}',
            _('Send the corrected item here: %(link)s') % {'link': link} if link else '',
        ],
    )


def party_case_completed(case):
    took = ''
    if case.submission_complete_at and case.completed_at:
        hours = max(1, round((case.completed_at - case.submission_complete_at).total_seconds() / 3600))
        took = _('From complete submission to decision: about %(hours)d hours.') % {'hours': hours}
    return _email_party(
        case, _('Review complete: %(case)s') % {'case': case.title},
        [
            _('Good news. The review for %(case)s is complete and nothing further is needed from you.') % {
                'case': case.title,
            },
            took,
            _('Thank you for sending everything complete and on time.'),
        ],
    )
