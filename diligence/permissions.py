"""Role and tenancy helpers for the diligence engine.

The engine depends only on Keel and Django. It reads ``user.role`` (set by
``keel.accounts.middleware.ProductAccessMiddleware``) and ``user.agency_id``.
The role sets are settings-driven so a standalone deployment can supply its
own role vocabulary without touching this module.
"""
from django.conf import settings
from django.http import Http404
from django.utils.module_loading import import_string

DEFAULT_STAFF_ROLES = {
    'system_admin', 'agency_admin', 'program_officer',
    'fiscal_officer', 'federal_coordinator',
}
DEFAULT_MANAGER_ROLES = {'system_admin', 'agency_admin', 'program_officer'}


def staff_roles():
    return set(getattr(settings, 'DILIGENCE_STAFF_ROLES', DEFAULT_STAFF_ROLES))


def manager_roles():
    return set(getattr(settings, 'DILIGENCE_MANAGER_ROLES', DEFAULT_MANAGER_ROLES))


def sees_all(user):
    """Only system_admin and superusers cross agency boundaries."""
    return bool(
        getattr(user, 'is_superuser', False)
        or getattr(user, 'role', '') == 'system_admin'
    )


def is_diligence_staff(user):
    if not getattr(user, 'is_authenticated', False):
        return False
    return sees_all(user) or getattr(user, 'role', '') in staff_roles()


def is_diligence_manager(user):
    if not getattr(user, 'is_authenticated', False):
        return False
    return sees_all(user) or getattr(user, 'role', '') in manager_roles()


def agency_ref(user):
    """String key of the user's agency, or '' when the user has none."""
    agency_id = getattr(user, 'agency_id', None)
    return str(agency_id) if agency_id else ''


def scope_cases(qs, user):
    """Limit a case queryset to the user's agency."""
    if sees_all(user):
        return qs
    ref = agency_ref(user)
    if not ref:
        return qs.none()
    return qs.filter(agency_ref=ref)


def scope_templates(qs, user):
    """Templates visible to the user: their agency's plus shared ones."""
    if sees_all(user):
        return qs
    return qs.filter(agency_ref__in=['', agency_ref(user)])


def can_edit_template(user, template):
    """Shared templates are edited by system admins only."""
    if not is_diligence_manager(user):
        return False
    if sees_all(user):
        return True
    return bool(template.agency_ref) and template.agency_ref == agency_ref(user)


def resolve_subject(user, content_type_id, object_id):
    """Load the object a new case is about, or raise 404.

    Only models the host product lists in ``DILIGENCE_SUBJECT_MODELS``
    (``'app_label.model'``) can be subjects, and the host's
    ``DILIGENCE_SUBJECT_ACCESS`` callable, ``(user, obj) -> bool``, must allow
    this user to see this object. With neither setting, cases stand alone.
    """
    from django.contrib.contenttypes.models import ContentType

    allowed = {m.lower() for m in getattr(settings, 'DILIGENCE_SUBJECT_MODELS', [])}
    try:
        content_type = ContentType.objects.get(pk=int(content_type_id))
    except (ContentType.DoesNotExist, TypeError, ValueError):
        raise Http404
    if f'{content_type.app_label}.{content_type.model}' not in allowed:
        raise Http404
    try:
        obj = content_type.get_object_for_this_type(pk=object_id)
    except Exception:
        raise Http404
    access_path = getattr(settings, 'DILIGENCE_SUBJECT_ACCESS', '')
    if not access_path or not import_string(access_path)(user, obj):
        raise Http404
    return obj
