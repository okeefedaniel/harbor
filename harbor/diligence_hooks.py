"""Harbor's side of the diligence engine.

The engine knows nothing about grants. These hooks tell it which Harbor
records a case may be about and who is allowed to attach one.
"""
from diligence.permissions import agency_ref, is_diligence_staff, sees_all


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
