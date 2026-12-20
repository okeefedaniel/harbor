"""Lets a host product drop a diligence panel onto any record's page.

    {% load diligence_tags %}
    {% diligence_panel application %}
"""
from django import template
from django.contrib.contenttypes.models import ContentType

from diligence.permissions import is_diligence_staff, scope_cases
from diligence.services import cases_for

register = template.Library()


@register.inclusion_tag('diligence/_subject_panel.html', takes_context=True)
def diligence_panel(context, subject):
    user = context['request'].user
    if not is_diligence_staff(user):
        return {'show': False}
    return {
        'show': True,
        'cases': scope_cases(cases_for(subject), user).select_related('template'),
        'content_type_id': ContentType.objects.get_for_model(subject).pk,
        'subject': subject,
    }
