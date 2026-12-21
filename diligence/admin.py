from django.contrib import admin

from .models import (
    CaseRequirement,
    CaseStage,
    DiligenceCase,
    DiligenceTemplate,
    RequirementDefinition,
    TemplateStage,
)


class TemplateStageInline(admin.TabularInline):
    model = TemplateStage
    extra = 0
    fields = ['order', 'name', 'requires_signoff']


@admin.register(DiligenceTemplate)
class DiligenceTemplateAdmin(admin.ModelAdmin):
    list_display = ['name', 'agency_ref', 'is_active', 'updated_at']
    list_filter = ['is_active']
    search_fields = ['name', 'slug']
    prepopulated_fields = {'slug': ['name']}
    inlines = [TemplateStageInline]


@admin.register(RequirementDefinition)
class RequirementDefinitionAdmin(admin.ModelAdmin):
    list_display = ['label', 'template', 'stage', 'kind', 'responsible', 'is_required']
    list_filter = ['kind', 'responsible', 'is_required', 'template']
    search_fields = ['label']


class CaseStageInline(admin.TabularInline):
    model = CaseStage
    extra = 0
    fields = ['order', 'name', 'requires_signoff', 'signed_off_by', 'signed_off_at']
    readonly_fields = ['signed_off_by', 'signed_off_at']


@admin.register(DiligenceCase)
class DiligenceCaseAdmin(admin.ModelAdmin):
    list_display = ['title', 'template', 'status', 'counterparty_name', 'due_date', 'created_at']
    list_filter = ['status', 'template']
    search_fields = ['title', 'counterparty_name', 'external_ref']
    # The outside link is a credential: keep it out of the admin.
    exclude = ['access_token']
    readonly_fields = ['status', 'completed_at']
    inlines = [CaseStageInline]


@admin.register(CaseRequirement)
class CaseRequirementAdmin(admin.ModelAdmin):
    list_display = ['label', 'case', 'kind', 'status', 'is_required']
    list_filter = ['status', 'kind']
    search_fields = ['label', 'case__title']
    readonly_fields = ['status', 'ai_review']
