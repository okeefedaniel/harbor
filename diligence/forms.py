from django import forms
from django.conf import settings
from django.utils.translation import gettext_lazy as _

from . import registry
from .models import (
    CaseRequirement,
    DiligenceCase,
    DiligenceTemplate,
    RequirementDefinition,
    TemplateStage,
)


class _BootstrapMixin:
    """Give every widget the suite's form classes without per-field boilerplate."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if 'registry_check' in self.fields:
            current = self.fields['registry_check']
            self.fields['registry_check'] = forms.ChoiceField(
                choices=registry.choices(), required=False,
                label=current.label, help_text=current.help_text,
            )
        for field in self.fields.values():
            widget = field.widget
            if isinstance(widget, forms.CheckboxInput):
                widget.attrs.setdefault('class', 'form-check-input')
            elif isinstance(widget, forms.Select):
                widget.attrs.setdefault('class', 'form-select')
            else:
                widget.attrs.setdefault('class', 'form-control')
            if isinstance(widget, forms.Textarea):
                widget.attrs.setdefault('rows', 3)


class TemplateForm(_BootstrapMixin, forms.ModelForm):
    class Meta:
        model = DiligenceTemplate
        fields = [
            'name', 'description', 'is_active', 'auto_ai_check',
            'review_mode', 'fast_track_min_completed', 'fast_track_target_hours',
            'standard_target_days',
        ]


class StageForm(_BootstrapMixin, forms.ModelForm):
    class Meta:
        model = TemplateStage
        fields = ['name', 'description', 'requires_signoff']


class RequirementDefinitionForm(_BootstrapMixin, forms.ModelForm):
    class Meta:
        model = RequirementDefinition
        fields = [
            'stage', 'label', 'kind', 'responsible', 'is_required', 'instructions',
            'accepted_file_types', 'valid_for_days', 'review_guidance',
            'registry_check', 'always_human_review',
        ]

    def __init__(self, *args, template=None, **kwargs):
        super().__init__(*args, **kwargs)
        template = template or getattr(self.instance, 'template', None)
        self.fields['stage'].queryset = (
            template.stages.all() if template else TemplateStage.objects.none()
        )

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('kind') == 'staff_check' and cleaned.get('responsible') == 'external':
            self.add_error('responsible', _('A staff verification is always done by staff.'))
        return cleaned


class CaseForm(_BootstrapMixin, forms.ModelForm):
    class Meta:
        model = DiligenceCase
        fields = [
            'template', 'title', 'counterparty_name', 'counterparty_email', 'due_date',
            'external_system', 'external_ref',
        ]
        widgets = {'due_date': forms.DateInput(attrs={'type': 'date'})}

    def __init__(self, *args, templates=None, **kwargs):
        super().__init__(*args, **kwargs)
        if templates is not None:
            self.fields['template'].queryset = templates
        default_system = getattr(settings, 'DILIGENCE_EXTERNAL_SYSTEM', '')
        if default_system and not self.is_bound:
            self.fields['external_system'].initial = default_system


class CaseDetailsForm(_BootstrapMixin, forms.ModelForm):
    """Edit a case's descriptive details. The template and items are not touched."""

    class Meta:
        model = DiligenceCase
        fields = [
            'title', 'counterparty_name', 'counterparty_email', 'due_date',
            'external_system', 'external_ref',
        ]
        widgets = {'due_date': forms.DateInput(attrs={'type': 'date'})}


class CaseRequirementForm(_BootstrapMixin, forms.ModelForm):
    """Add an item to one case without touching its template."""

    class Meta:
        model = CaseRequirement
        fields = [
            'stage', 'label', 'kind', 'responsible', 'is_required', 'instructions',
            'accepted_file_types', 'review_guidance', 'registry_check', 'always_human_review',
        ]

    def __init__(self, *args, case=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['stage'].queryset = case.stages.all()

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('kind') == 'staff_check' and cleaned.get('responsible') == 'external':
            self.add_error('responsible', _('A staff verification is always done by staff.'))
        return cleaned
