from django.urls import path

from . import views

app_name = 'diligence'

urlpatterns = [
    path('', views.DashboardView.as_view(), name='home'),
    path('cases/', views.CaseListView.as_view(), name='case-list'),
    path('cases/new/', views.CaseCreateView.as_view(), name='case-create'),
    path('cases/<uuid:pk>/', views.CaseDetailView.as_view(), name='case-detail'),
    path('cases/<uuid:pk>/edit/', views.CaseUpdateView.as_view(), name='case-update'),
    path('cases/<uuid:pk>/transition/', views.CaseTransitionView.as_view(), name='case-transition'),
    path('cases/<uuid:pk>/link/rotate/', views.CaseRotateLinkView.as_view(), name='case-rotate-link'),
    path('cases/<uuid:pk>/link/send/', views.CaseSendLinkView.as_view(), name='case-send-link'),
    path('cases/<uuid:pk>/accept-verified/', views.CaseAcceptVerifiedView.as_view(), name='case-accept-verified'),
    path('cases/<uuid:pk>/assign/', views.CaseAssignView.as_view(), name='case-assign'),
    path('cases/<uuid:pk>/fast-track/', views.CaseFastTrackView.as_view(), name='case-fast-track'),
    path('cases/<uuid:pk>/items/add/', views.CaseRequirementAddView.as_view(), name='case-requirement-add'),
    path('items/<uuid:pk>/review/', views.RequirementReviewView.as_view(), name='requirement-review'),
    path('items/<uuid:pk>/submit/', views.RequirementSubmitView.as_view(), name='requirement-submit'),
    path('items/<uuid:pk>/ai-check/', views.RequirementAICheckView.as_view(), name='requirement-ai-check'),
    path('stages/<uuid:pk>/sign-off/', views.StageSignoffView.as_view(), name='stage-signoff'),
    path('documents/<uuid:pk>/download/', views.DocumentDownloadView.as_view(), name='document-download'),

    path('templates/', views.TemplateListView.as_view(), name='template-list'),
    path('templates/new/', views.TemplateCreateView.as_view(), name='template-create'),
    path('templates/<uuid:pk>/', views.TemplateDetailView.as_view(), name='template-detail'),
    path('templates/<uuid:pk>/edit/', views.TemplateUpdateView.as_view(), name='template-update'),
    path('templates/<uuid:pk>/duplicate/', views.TemplateDuplicateView.as_view(), name='template-duplicate'),
    path('templates/<uuid:pk>/stages/new/', views.StageSaveView.as_view(), name='stage-create'),
    path('templates/<uuid:pk>/stages/<uuid:stage_pk>/', views.StageSaveView.as_view(), name='stage-update'),
    path('templates/<uuid:pk>/stages/<uuid:stage_pk>/delete/', views.StageDeleteView.as_view(), name='stage-delete'),
    path('templates/<uuid:pk>/stages/<uuid:stage_pk>/move/<str:direction>/',
         views.StageMoveView.as_view(), name='stage-move'),
    path('templates/<uuid:pk>/items/new/', views.RequirementSaveView.as_view(), name='requirement-create'),
    path('templates/<uuid:pk>/items/<uuid:req_pk>/', views.RequirementSaveView.as_view(), name='requirement-update'),
    path('templates/<uuid:pk>/items/<uuid:req_pk>/delete/',
         views.RequirementDeleteView.as_view(), name='requirement-delete'),
    path('templates/<uuid:pk>/items/<uuid:req_pk>/move/<str:direction>/',
         views.RequirementMoveView.as_view(), name='requirement-move'),

    path('submit/<str:token>/', views.PortalView.as_view(), name='portal'),
]
