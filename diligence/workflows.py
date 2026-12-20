"""Status transitions for cases and for the individual requirements in a case."""
from django.core.exceptions import ValidationError
from django.utils.translation import gettext as _
from keel.core.workflow import Transition, WorkflowEngine

from .permissions import is_diligence_manager, is_diligence_staff


class DiligenceWorkflowEngine(WorkflowEngine):
    """Resolves the engine's own role keywords from ``permissions``.

    Unlike the base engine, ``agency_admin`` gets no blanket bypass: the role
    sets in ``permissions`` are the single source of truth.
    """

    def _user_has_role(self, user, required_roles, obj=None):
        if not required_roles or 'any' in required_roles:
            return True
        if 'diligence_manager' in required_roles and is_diligence_manager(user):
            return True
        if 'diligence_staff' in required_roles and is_diligence_staff(user):
            return True
        return False


def _case_ready_to_complete(case, user, comment):
    blockers = case.completion_blockers()
    if blockers:
        raise ValidationError(
            _('This case cannot be completed yet: %(why)s') % {'why': '; '.join(blockers)}
        )


CASE_WORKFLOW = DiligenceWorkflowEngine(
    transitions=[
        Transition('open', 'on_hold', roles=['diligence_staff'],
                   label='Put on hold', require_comment=True),
        Transition('on_hold', 'open', roles=['diligence_staff'], label='Resume'),
        Transition('open', 'complete', roles=['diligence_manager'],
                   label='Complete case', validators=[_case_ready_to_complete]),
        Transition('open', 'cancelled', roles=['diligence_manager'],
                   label='Cancel case', require_comment=True),
        Transition('on_hold', 'cancelled', roles=['diligence_manager'],
                   label='Cancel case', require_comment=True),
        Transition('complete', 'open', roles=['diligence_manager'],
                   label='Reopen', require_comment=True),
    ],
    history_model='diligence.CaseStatusHistory',
    history_fk_field='case',
)

# Submissions arrive from the outside link with no user, so the engine is
# called with ``user=None`` there; the view is responsible for the token check.
REQUIREMENT_WORKFLOW = DiligenceWorkflowEngine(
    transitions=[
        Transition('requested', 'submitted', roles=['any'], label='Submit'),
        Transition('rejected', 'submitted', roles=['any'], label='Resubmit'),
        Transition('submitted', 'accepted', roles=['diligence_staff'], label='Accept'),
        Transition('submitted', 'rejected', roles=['diligence_staff'],
                   label='Reject', require_comment=True),
        Transition('requested', 'accepted', roles=['diligence_staff'], label='Mark verified'),
        Transition('requested', 'waived', roles=['diligence_manager'],
                   label='Waive', require_comment=True),
        Transition('rejected', 'waived', roles=['diligence_manager'],
                   label='Waive', require_comment=True),
        Transition('submitted', 'waived', roles=['diligence_manager'],
                   label='Waive', require_comment=True),
        Transition('accepted', 'requested', roles=['diligence_manager'],
                   label='Reopen', require_comment=True),
        Transition('waived', 'requested', roles=['diligence_manager'],
                   label='Reopen', require_comment=True),
    ],
    history_model='diligence.RequirementStatusHistory',
    history_fk_field='requirement',
)
