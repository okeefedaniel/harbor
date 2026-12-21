"""Harbor's side of the diligence engine.

The engine knows nothing about grants. These hooks tell it which Harbor
records a case may be about and who is allowed to attach one.
"""
from django.contrib.auth import get_user_model

from diligence.permissions import (
    agency_ref,
    is_diligence_staff,
    manager_roles,
    sees_all,
    staff_roles,
)


def _agency_id(obj):
    """Owning agency of an Application (via its program) or an Award."""
    if hasattr(obj, 'grant_program') and not hasattr(obj, 'agency_id'):
        return getattr(obj.grant_program, 'agency_id', None)
    return getattr(obj, 'agency_id', None)


def can_access_subject(user, obj):
    if not is_diligence_staff(user):
        return False
    if sees_all(user):
        return True
    owner = _agency_id(obj)
    return bool(owner) and str(owner) == agency_ref(user)


def staff_for_agency(agency_key, managers_only=False):
    """Active Harbor users in an agency who work diligence cases.

    Used to route sign-off requests and decision-clock alerts to managers.
    """
    if not agency_key:
        return []
    roles = manager_roles() if managers_only else staff_roles()
    return list(
        get_user_model().objects.filter(
            is_active=True,
            harbor_profile__agency_id=agency_key,
            product_access__product='harbor',
            product_access__is_active=True,
            product_access__role__in=roles,
        ).distinct()
    )
