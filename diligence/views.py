"""Staff screens for templates and cases, plus the outside submission link."""
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.mail import send_mail
from django.db.models import Q
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from datetime import timedelta

from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views import View
from django.views.generic import DetailView, ListView

from . import services, timeline
from .forms import (
    CaseDetailsForm,
    CaseForm,
    CaseRequirementForm,
    RequirementDefinitionForm,
    StageForm,
    TemplateForm,
)
from .models import (
    CaseDocument,
    CaseRequirement,
    CaseStage,
    DiligenceCase,
    DiligenceTemplate,
    RequirementKind,
    Responsible,
)
from .permissions import (
    agency_ref,
    resolve_subject,
    can_edit_template,
    is_diligence_manager,
    is_diligence_staff,
    scope_cases,
    scope_templates,
)


def _error_text(exc):
    return ' '.join(exc.messages) if hasattr(exc, 'messages') else str(exc)


class StaffRequiredMixin(LoginRequiredMixin, UserPassesTestMixin):
    raise_exception = True

    def test_func(self):
        return is_diligence_staff(self.request.user)


class ManagerRequiredMixin(LoginRequiredMixin, UserPassesTestMixin):
    raise_exception = True

    def test_func(self):
        return is_diligence_manager(self.request.user)


def _base_url(request):
    return request.build_absolute_uri('/').rstrip('/')


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------
def _next_action(case, items, is_manager):
    """What the case needs from staff right now, in one line."""
    to_review = [r for r in items if r.status == CaseRequirement.Status.SUBMITTED]
    if to_review:
        verified = sum(1 for r in to_review if r.is_pre_verified)
        if verified == len(to_review):
            return _('Confirm %(n)d pre-verified item(s)') % {'n': verified}
        flagged = sum(1 for r in to_review if r.is_flagged)
        if flagged:
            return _('Review %(n)d item(s), %(f)d flagged by the check') % {'n': len(to_review), 'f': flagged}
        return _('Review %(n)d item(s), %(v)d pre-verified') % {'n': len(to_review), 'v': verified}
    checks = [
        r for r in items
        if r.is_required and not r.is_satisfied and r.responsible == Responsible.INTERNAL
    ]
    if checks:
        return _('%(n)d staff check(s) to do') % {'n': len(checks)}
    unsigned = [
        s for s in case.stages.all()
        if s.requires_signoff and not s.signed_off_at and s.items_satisfied
    ]
    if unsigned:
        if is_manager:
            return _('Sign off: %(stage)s') % {'stage': unsigned[0].name}
        return _('Waiting for manager sign-off')
    if not case.completion_blockers():
        return _('Complete the case') if is_manager else _('Ready for a manager to complete')
    return ''


class DashboardView(StaffRequiredMixin, View):
    """Each person's working view: what needs them now, soonest deadline first."""

    def get(self, request):
        user = request.user
        is_manager = is_diligence_manager(user)
        scoped = scope_cases(DiligenceCase.objects.all(), user)
        view = request.GET.get('view') or ('all' if is_manager else 'mine')
        open_cases = scoped.filter(status=DiligenceCase.Status.OPEN)
        if view == 'mine':
            open_cases = open_cases.filter(owner=user)
        open_cases = open_cases.select_related('template', 'owner').prefetch_related(
            'requirements', 'stages__requirements',
        )

        ready, waiting = [], []
        to_review_total = signoffs = 0
        for case in open_cases:
            items = list(case.requirements.all())
            outstanding = [
                r for r in items
                if r.is_required and r.responsible == Responsible.EXTERNAL and not r.is_in
            ]
            row = {
                'case': case,
                'outstanding': len(outstanding),
                'rejected': sum(1 for r in outstanding if r.status == CaseRequirement.Status.REJECTED),
                'action': _next_action(case, items, is_manager),
            }
            to_review_total += sum(1 for r in items if r.status == CaseRequirement.Status.SUBMITTED)
            signoffs += sum(
                1 for s in case.stages.all()
                if s.requires_signoff and not s.signed_off_at and s.items_satisfied
            )
            has_review = any(r.status == CaseRequirement.Status.SUBMITTED for r in items)
            # Until the outside party has finished, the case is theirs to move,
            # unless something they already sent is waiting for review.
            if row['action'] and (has_review or not outstanding):
                ready.append(row)
            else:
                waiting.append(row)

        far = timezone.now() + timedelta(days=3650)
        ready.sort(key=lambda r: (
            r['case'].decision_due_at or far,
            r['case'].submission_complete_at or r['case'].created_at,
        ))
        waiting.sort(key=lambda r: r['case'].created_at)
        on_clock = sum(1 for r in ready if r['case'].decision_due_at)

        stats = [
            {'value': on_clock, 'label': _('Priority, on the clock'), 'icon': 'bi-lightning-charge', 'color': 'gold'},
            {'value': to_review_total, 'label': _('Items to review'), 'icon': 'bi-inbox', 'color': 'blue'},
            {'value': signoffs, 'label': _('Awaiting sign-off'), 'icon': 'bi-pen', 'color': 'purple'},
            {'value': len(waiting), 'label': _('Waiting on outside party'),
             'icon': 'bi-hourglass-split', 'color': 'teal'},
        ]
        return render(request, 'diligence/dashboard.html', {
            'ready': ready, 'waiting': waiting, 'stats': stats, 'view': view,
            'is_manager': is_manager,
            'scorecard': services.fast_track_scorecard(scoped),
        })


# ---------------------------------------------------------------------------
# Templates
# ---------------------------------------------------------------------------
class TemplateListView(StaffRequiredMixin, ListView):
    template_name = 'diligence/template_list.html'
    context_object_name = 'templates'

    def get_queryset(self):
        return scope_templates(
            DiligenceTemplate.objects.prefetch_related('stages', 'requirements'),
            self.request.user,
        )

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['can_manage'] = is_diligence_manager(self.request.user)
        return ctx


class TemplateCreateView(ManagerRequiredMixin, View):
    def get(self, request):
        return render(request, 'diligence/template_form.html', {'form': TemplateForm()})

    def post(self, request):
        form = TemplateForm(request.POST)
        if not form.is_valid():
            return render(request, 'diligence/template_form.html', {'form': form})
        template = form.save(commit=False)
        template.slug = services.unique_slug(template.name)
        template.agency_ref = agency_ref(request.user)
        template.created_by = request.user
        template.save()
        services.log_audit(request.user, 'create', 'DiligenceTemplate', template.pk,
                           f'Created template "{template.name}"')
        messages.success(request, _('Template created. Add its stages next.'))
        return redirect(template)


def _get_template(request, pk, for_edit=False):
    template = get_object_or_404(scope_templates(DiligenceTemplate.objects.all(), request.user), pk=pk)
    if for_edit and not can_edit_template(request.user, template):
        raise PermissionDenied
    return template


class TemplateDetailView(StaffRequiredMixin, View):
    """The template editor: stages down the page, requirements inside each."""

    def get(self, request, pk):
        template = _get_template(request, pk)
        stages = template.stages.prefetch_related('requirements')
        return render(request, 'diligence/template_detail.html', {
            'template': template,
            'stages': stages,
            'can_edit': can_edit_template(request.user, template),
            'can_manage': is_diligence_manager(request.user),
            'case_count': template.cases.count(),
        })


class TemplateUpdateView(ManagerRequiredMixin, View):
    def get(self, request, pk):
        template = _get_template(request, pk, for_edit=True)
        return render(request, 'diligence/template_form.html', {
            'form': TemplateForm(instance=template), 'template': template,
        })

    def post(self, request, pk):
        template = _get_template(request, pk, for_edit=True)
        form = TemplateForm(request.POST, instance=template)
        if not form.is_valid():
            return render(request, 'diligence/template_form.html', {
                'form': form, 'template': template,
            })
        form.save()
        messages.success(request, _('Template saved.'))
        return redirect(template)


class TemplateDuplicateView(ManagerRequiredMixin, View):
    def post(self, request, pk):
        template = _get_template(request, pk)
        copy = services.duplicate_template(template, request.user, agency_ref(request.user))
        messages.success(request, _('Copied. This version is yours to customize.'))
        return redirect(copy)


class StageSaveView(ManagerRequiredMixin, View):
    """Create (``stage_pk`` absent) or edit a stage."""

    def _context(self, request, pk, stage_pk):
        template = _get_template(request, pk, for_edit=True)
        stage = get_object_or_404(template.stages, pk=stage_pk) if stage_pk else None
        return template, stage

    def get(self, request, pk, stage_pk=None):
        template, stage = self._context(request, pk, stage_pk)
        return render(request, 'diligence/stage_form.html', {
            'form': StageForm(instance=stage), 'template': template, 'stage': stage,
        })

    def post(self, request, pk, stage_pk=None):
        template, stage = self._context(request, pk, stage_pk)
        form = StageForm(request.POST, instance=stage)
        if not form.is_valid():
            return render(request, 'diligence/stage_form.html', {
                'form': form, 'template': template, 'stage': stage,
            })
        obj = form.save(commit=False)
        if stage is None:
            obj.template = template
            obj.order = services.next_order(template.stages)
            obj.created_by = request.user
        obj.save()
        messages.success(request, _('Stage saved.'))
        return redirect(template)


class StageDeleteView(ManagerRequiredMixin, View):
    def post(self, request, pk, stage_pk):
        template = _get_template(request, pk, for_edit=True)
        stage = get_object_or_404(template.stages, pk=stage_pk)
        stage.delete()
        messages.success(request, _('Stage removed. Existing cases are not affected.'))
        return redirect(template)


class StageMoveView(ManagerRequiredMixin, View):
    def post(self, request, pk, stage_pk, direction):
        template = _get_template(request, pk, for_edit=True)
        stage = get_object_or_404(template.stages, pk=stage_pk)
        services.move(stage, template.stages.all(), direction)
        return redirect(template)


class RequirementSaveView(ManagerRequiredMixin, View):
    """Create (``req_pk`` absent) or edit a template requirement."""

    def _context(self, request, pk, req_pk):
        template = _get_template(request, pk, for_edit=True)
        req = get_object_or_404(template.requirements, pk=req_pk) if req_pk else None
        return template, req

    def get(self, request, pk, req_pk=None):
        template, req = self._context(request, pk, req_pk)
        initial = {}
        if req is None and request.GET.get('stage'):
            initial['stage'] = request.GET['stage']
        return render(request, 'diligence/requirement_form.html', {
            'form': RequirementDefinitionForm(instance=req, template=template, initial=initial),
            'template': template, 'requirement': req,
        })

    def post(self, request, pk, req_pk=None):
        template, req = self._context(request, pk, req_pk)
        form = RequirementDefinitionForm(request.POST, instance=req, template=template)
        if not form.is_valid():
            return render(request, 'diligence/requirement_form.html', {
                'form': form, 'template': template, 'requirement': req,
            })
        obj = form.save(commit=False)
        if req is None:
            obj.template = template
            obj.order = services.next_order(obj.stage.requirements)
            obj.created_by = request.user
        obj.save()
        messages.success(request, _('Requirement saved.'))
        return redirect(template)


class RequirementDeleteView(ManagerRequiredMixin, View):
    def post(self, request, pk, req_pk):
        template = _get_template(request, pk, for_edit=True)
        get_object_or_404(template.requirements, pk=req_pk).delete()
        messages.success(request, _('Requirement removed. Existing cases are not affected.'))
        return redirect(template)


class RequirementMoveView(ManagerRequiredMixin, View):
    def post(self, request, pk, req_pk, direction):
        template = _get_template(request, pk, for_edit=True)
        req = get_object_or_404(template.requirements, pk=req_pk)
        services.move(req, req.stage.requirements.all(), direction)
        return redirect(template)


# ---------------------------------------------------------------------------
# Cases
# ---------------------------------------------------------------------------
def _get_case(request, pk):
    return get_object_or_404(scope_cases(DiligenceCase.objects.all(), request.user), pk=pk)


def _get_requirement(request, pk):
    qs = CaseRequirement.objects.select_related('case', 'stage').filter(
        case__in=scope_cases(DiligenceCase.objects.all(), request.user),
    )
    return get_object_or_404(qs, pk=pk)


class CaseListView(StaffRequiredMixin, ListView):
    template_name = 'diligence/case_list.html'
    context_object_name = 'cases'
    paginate_by = 25

    def get_queryset(self):
        qs = scope_cases(
            DiligenceCase.objects.select_related('template').prefetch_related(
                'requirements', 'stages__requirements',
            ),
            self.request.user,
        )
        query = self.request.GET.get('q', '').strip()
        if query:
            # A search looks across every status: people search by record
            # number precisely when they do not know where a case stands.
            return qs.filter(
                Q(title__icontains=query) | Q(counterparty_name__icontains=query)
                | Q(external_ref__icontains=query)
            )
        status = self.request.GET.get('status', 'open')
        if status in DiligenceCase.Status.values:
            qs = qs.filter(status=status)
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['query'] = self.request.GET.get('q', '').strip()
        ctx['status_filter'] = 'all' if ctx['query'] else self.request.GET.get('status', 'open')
        ctx['statuses'] = DiligenceCase.Status.choices
        return ctx


class CaseCreateView(StaffRequiredMixin, View):
    """Start a case. ``?ct=<content type id>&obj=<pk>`` attaches a subject."""

    def _subject(self, request):
        ct_id, obj_id = request.GET.get('ct'), request.GET.get('obj')
        if not (ct_id and obj_id):
            return None
        return resolve_subject(request.user, ct_id, obj_id)

    def _templates(self, request):
        return scope_templates(DiligenceTemplate.objects.filter(is_active=True), request.user)

    def get(self, request):
        subject = self._subject(request)
        initial = {'title': str(subject)} if subject is not None else {}
        return render(request, 'diligence/case_form.html', {
            'form': CaseForm(templates=self._templates(request), initial=initial),
            'subject': subject,
        })

    def post(self, request):
        subject = self._subject(request)
        form = CaseForm(request.POST, templates=self._templates(request))
        if form.is_valid():
            data = form.cleaned_data
            try:
                case = services.start_case(
                    data['template'], request.user, data['title'],
                    agency_ref=agency_ref(request.user), subject=subject,
                    counterparty_name=data['counterparty_name'],
                    counterparty_email=data['counterparty_email'],
                    due_date=data['due_date'],
                    external_system=data['external_system'],
                    external_ref=data['external_ref'],
                )
            except ValidationError as exc:
                form.add_error(None, _error_text(exc))
            else:
                messages.success(request, _('Case started.'))
                return redirect(case)
        return render(request, 'diligence/case_form.html', {'form': form, 'subject': subject})


class CaseDetailView(StaffRequiredMixin, DetailView):
    template_name = 'diligence/case_detail.html'
    context_object_name = 'case'

    def get_queryset(self):
        return scope_cases(
            DiligenceCase.objects.select_related('template').prefetch_related(
                'stages__requirements__documents', 'requirements',
            ),
            self.request.user,
        )

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        case, user = self.object, self.request.user
        ctx.update({
            'progress': case.progress(),
            'current_stage': case.current_stage,
            'blockers': case.completion_blockers(),
            'transitions': case.get_available_transitions(user),
            'is_manager': is_diligence_manager(user),
            'portal_url': self.request.build_absolute_uri(case.get_portal_path()),
            'ai_available': services.ai_available(),
            'history': case.status_history.select_related('changed_by')[:10],
            'pre_verified_count': sum(1 for r in case.requirements.all() if r.is_pre_verified),
            'track_record': services.completed_case_count(case.agency_ref, case.counterparty_email),
        })
        return ctx


class CaseTransitionView(StaffRequiredMixin, View):
    def post(self, request, pk):
        case = _get_case(request, pk)
        try:
            services.transition_case(
                case, request.user, request.POST.get('target', ''),
                comment=request.POST.get('comment', ''),
            )
            messages.success(request, _('Case updated.'))
        except (ValidationError, PermissionDenied) as exc:
            messages.error(request, _error_text(exc) or _('You cannot make that change.'))
        return redirect(case)


class CaseRotateLinkView(ManagerRequiredMixin, View):
    def post(self, request, pk):
        case = _get_case(request, pk)
        case.rotate_token()
        services.log_audit(request.user, 'update', 'DiligenceCase', case.pk,
                           'Issued a new outside link')
        messages.success(request, _('New link issued. The old link no longer works.'))
        return redirect(case)


class CaseSendLinkView(StaffRequiredMixin, View):
    """Email the outside link to the counterparty on file."""

    def post(self, request, pk):
        case = _get_case(request, pk)
        if not case.counterparty_email:
            messages.error(request, _('Add a contact email to this case first.'))
            return redirect(case)
        if not case.portal_is_open:
            messages.error(request, _('The outside link is closed or expired. Issue a new one first.'))
            return redirect(case)
        link = request.build_absolute_uri(case.get_portal_path())
        body = _(
            'Hello %(name)s,\n\n'
            'Documents are requested for: %(title)s.\n\n'
            'Use this secure link to see what is needed and upload it:\n%(link)s\n\n'
            'The link is private to you. Please do not forward it.'
        ) % {'name': case.counterparty_name or '', 'title': case.title, 'link': link}
        try:
            send_mail(
                _('Documents requested: %(title)s') % {'title': case.title},
                body, None, [case.counterparty_email],
            )
        except Exception:
            messages.error(request, _('The email could not be sent. Copy the link instead.'))
            return redirect(case)
        services.log_audit(request.user, 'update', 'DiligenceCase', case.pk,
                           f'Emailed outside link to {case.counterparty_email}')
        messages.success(request, _('Link emailed to %(email)s.') % {'email': case.counterparty_email})
        return redirect(case)


class CaseUpdateView(StaffRequiredMixin, View):
    """Edit a case's title, outside party, due date and external record."""

    def get(self, request, pk):
        case = _get_case(request, pk)
        return render(request, 'diligence/case_details_form.html', {
            'form': CaseDetailsForm(instance=case), 'case': case,
        })

    def post(self, request, pk):
        case = _get_case(request, pk)
        form = CaseDetailsForm(request.POST, instance=case)
        if not form.is_valid():
            return render(request, 'diligence/case_details_form.html', {'form': form, 'case': case})
        form.save()
        services.log_audit(request.user, 'update', 'DiligenceCase', case.pk,
                           f'Edited details of case "{case.title}"')
        messages.success(request, _('Case details saved.'))
        return redirect(case)


class CaseAcceptVerifiedView(StaffRequiredMixin, View):
    """One click to accept every item that needs only a person's confirmation."""

    def post(self, request, pk):
        case = _get_case(request, pk)
        try:
            count = services.accept_pre_verified(case, request.user)
        except (ValidationError, PermissionDenied) as exc:
            messages.error(request, _error_text(exc) or _('You cannot make that change.'))
            return redirect(case)
        if count:
            messages.success(request, _('Accepted %(n)d pre-verified item(s).') % {'n': count})
        else:
            messages.info(request, _('Nothing was waiting for confirmation.'))
        return redirect(case)


class CaseAssignView(StaffRequiredMixin, View):
    def post(self, request, pk):
        services.assign_case(_get_case(request, pk), request.user)
        messages.success(request, _('This case is now yours.'))
        return redirect('diligence:case-detail', pk=pk)


class CaseFastTrackView(StaffRequiredMixin, View):
    def post(self, request, pk):
        case = _get_case(request, pk)
        services.set_fast_track(case, request.user, request.POST.get('enabled') == '1')
        messages.success(request, _('Priority updated.'))
        return redirect(case)


class CaseRequirementAddView(ManagerRequiredMixin, View):
    """Customize one case: add an item its template does not have."""

    def get(self, request, pk):
        case = _get_case(request, pk)
        return render(request, 'diligence/case_requirement_form.html', {
            'form': CaseRequirementForm(case=case), 'case': case,
        })

    def post(self, request, pk):
        case = _get_case(request, pk)
        form = CaseRequirementForm(request.POST, case=case)
        if not form.is_valid():
            return render(request, 'diligence/case_requirement_form.html', {
                'form': form, 'case': case,
            })
        obj = form.save(commit=False)
        obj.case = case
        obj.order = services.next_order(obj.stage.requirements)
        obj.created_by = request.user
        obj.save()
        # A new required item invalidates a sign-off already given for its stage.
        if obj.is_required and obj.stage.signed_off_at:
            CaseStage.objects.filter(pk=obj.stage_id).update(signed_off_at=None, signed_off_by=None)
        services.refresh_clock(case)
        services.log_audit(request.user, 'create', 'CaseRequirement', obj.pk,
                           f'Added "{obj.label}" to case "{case.title}"')
        messages.success(request, _('Item added to this case.'))
        return redirect(case)


class RequirementReviewView(StaffRequiredMixin, View):
    def post(self, request, pk):
        requirement = _get_requirement(request, pk)
        try:
            services.review_requirement(
                requirement, request.user, request.POST.get('target', ''),
                notes=request.POST.get('notes', ''), base_url=_base_url(request),
            )
            messages.success(request, _('Item updated.'))
        except (ValidationError, PermissionDenied) as exc:
            messages.error(request, _error_text(exc) or _('You cannot make that change.'))
        return redirect(requirement.case)


class RequirementSubmitView(StaffRequiredMixin, View):
    """Staff submit an item themselves, or on the outside party's behalf."""

    def post(self, request, pk):
        requirement = _get_requirement(request, pk)
        try:
            services.submit_requirement(
                requirement, user=request.user,
                uploaded_file=request.FILES.get('file'),
                response_text=request.POST.get('response_text', ''),
                base_url=_base_url(request),
            )
            messages.success(request, _('Submitted.'))
        except ValidationError as exc:
            messages.error(request, _error_text(exc))
        return redirect(requirement.case)


class RequirementAICheckView(StaffRequiredMixin, View):
    def post(self, request, pk):
        requirement = _get_requirement(request, pk)
        try:
            services.run_check(requirement, base_url=_base_url(request))
            requirement.refresh_from_db()
            if requirement.status == CaseRequirement.Status.ACCEPTED:
                messages.success(request, _('Checked with no issues and accepted automatically.'))
            else:
                messages.success(request, _('Check complete. See the result on the item.'))
        except ValidationError as exc:
            messages.error(request, _error_text(exc))
        return redirect(requirement.case)


class StageSignoffView(ManagerRequiredMixin, View):
    def post(self, request, pk):
        stage = get_object_or_404(
            CaseStage.objects.select_related('case').filter(
                case__in=scope_cases(DiligenceCase.objects.all(), request.user),
            ),
            pk=pk,
        )
        try:
            services.sign_off_stage(stage, request.user)
            messages.success(request, _('Stage signed off.'))
        except ValidationError as exc:
            messages.error(request, _error_text(exc))
        return redirect(stage.case)


class DocumentDownloadView(StaffRequiredMixin, View):
    """Files are streamed through an access check, never linked directly."""

    def get(self, request, pk):
        document = get_object_or_404(
            CaseDocument.objects.filter(
                requirement__case__in=scope_cases(DiligenceCase.objects.all(), request.user),
            ),
            pk=pk,
        )
        if not document.file:
            raise Http404
        return FileResponse(
            document.file.open('rb'), as_attachment=True,
            filename=document.filename or document.file.name.rsplit('/', 1)[-1],
        )


# ---------------------------------------------------------------------------
# Outside link (no account)
# ---------------------------------------------------------------------------
def _portal_case(token):
    case = get_object_or_404(
        DiligenceCase.objects.select_related('template').prefetch_related(
            'stages__requirements__documents', 'requirements__status_history', 'status_history',
        ),
        access_token=token,
    )
    return case


class PortalView(View):
    """What the outside party sees: their items only, and nothing internal.

    The token is the credential. Uploaded files are listed by name but never
    served back through this link.
    """

    template_name = 'diligence/portal.html'

    def _context(self, case):
        items = [
            r for stage in case.stages.all() for r in stage.requirements.all()
            if r.responsible == Responsible.EXTERNAL and r.kind != RequirementKind.STAFF_CHECK
        ]
        outstanding = [
            r for r in items
            if r.is_required
            and r.status in (CaseRequirement.Status.REQUESTED, CaseRequirement.Status.REJECTED)
        ]
        return {
            'case': case, 'items': items, 'outstanding_count': len(outstanding),
            'portal_open': case.portal_is_open, 'timeline': timeline.build(case),
            'all_pre_verified': bool(items) and not outstanding and all(
                r.is_satisfied or r.is_pre_verified for r in items if r.is_required
            ),
            'track_record': (
                services.completed_case_count(case.agency_ref, case.counterparty_email)
            ),
        }

    def get(self, request, token):
        case = _portal_case(token)
        response = render(request, self.template_name, self._context(case))
        response['Referrer-Policy'] = 'no-referrer'
        response['Cache-Control'] = 'no-store'
        return response

    def post(self, request, token):
        case = _portal_case(token)
        if not case.portal_is_open:
            messages.error(request, _('This link is closed. Contact the person who sent it.'))
            return redirect(reverse('diligence:portal', kwargs={'token': token}))
        requirement = get_object_or_404(
            case.requirements.filter(responsible=Responsible.EXTERNAL),
            pk=request.POST.get('requirement'),
        )
        try:
            services.submit_requirement(
                requirement, user=None,
                submitter_name=request.POST.get('submitter_name', '')[:255],
                uploaded_file=request.FILES.get('file'),
                response_text=request.POST.get('response_text', ''),
                base_url=_base_url(request),
            )
            messages.success(request, _('Received: %(label)s') % {'label': requirement.label})
        except ValidationError as exc:
            messages.error(request, _error_text(exc))
        return redirect(reverse('diligence:portal', kwargs={'token': token}))
