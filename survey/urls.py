from django.urls import path
from .views import (
    RegisterView, LoginView, LogoutView, MeView, TokenRefreshView, ChangePasswordView,
    PasswordResetRequestView, PasswordResetConfirmView,
    LocationListView, LocationDetailView, LocationPreviewView, LocationResolveAlertsView, StatusView,
    SurveyListView, SurveyDetailView,
    QuestionListView, QuestionDetailView,
    AlertListView, AlertDetailView,
    InsightsView, CommentFeedView, OrganizationView,
    QRCodeView,
    PublicSurveyDetailView, SurveyResponseView, QrSessionView,
    NfcTagView, TagSessionView,
    AdminOverviewView, AdminOrganizationListView, AdminOrgDetailView, AdminOrgTagsView,
    AdminTagListView, AdminTagDetailView, AdminRecentSignupsView, AdminOrgLocationsView,
    CheckoutView, PortalView, StartTrialView, WebhookView,
    IncentiveListCreateView, IncentiveDetailView, IncentiveAssignView,
    RedeemValidateView, RedeemUseView,
    ContactSubmissionView,
    PlacardDetailView, PlacardSessionView, PlacardTapView, PlacardByCodeView, PlacardClaimView, BusinessPlacardListView, BusinessPlacardView, PlacardCheckView,
    AdminPlacardBatchListView, AdminPlacardBatchView, AdminPlacardBatchChipsView,
    AdminPlacardBatchExportView, AdminPlacardListView, AdminPlacardDetailView,
    AdminPlacardActionView, AdminPairingView,
    DemoSessionView,
    AdminContactListView,
    AdminContactDetailView,
)

urlpatterns = [
    # Auth
    path('auth/register/',                  RegisterView.as_view()),
    path('auth/login/',                     LoginView.as_view()),
    path('auth/logout/',                    LogoutView.as_view()),
    path('auth/token/refresh/',             TokenRefreshView.as_view()),
    path('auth/me/',                        MeView.as_view()),
    path('auth/change-password/',           ChangePasswordView.as_view()),
    path('auth/password-reset/',            PasswordResetRequestView.as_view()),
    path('auth/password-reset/confirm/',    PasswordResetConfirmView.as_view()),

    # Dashboard — locations
    path('dashboard/locations/',                        LocationListView.as_view()),
    path('dashboard/locations/<uuid:pk>/',              LocationDetailView.as_view()),
    path('dashboard/locations/<uuid:pk>/qr/',           QRCodeView.as_view()),
    path('dashboard/locations/<uuid:pk>/preview/',      LocationPreviewView.as_view()),
    path('dashboard/locations/<uuid:pk>/resolve-alerts/', LocationResolveAlertsView.as_view()),
    path('dashboard/status/',                           StatusView.as_view()),
    path('dashboard/placards/',                         BusinessPlacardListView.as_view()),
    path('dashboard/placards/<uuid:pk>/',               BusinessPlacardView.as_view()),
    path('dashboard/placards/<uuid:pk>/report/',        BusinessPlacardView.as_view(), {'action': 'report'}),
    path('dashboard/placards/<uuid:pk>/restore/',       BusinessPlacardView.as_view(), {'action': 'restore'}),

    # Dashboard — surveys
    path('dashboard/surveys/',              SurveyListView.as_view()),
    path('dashboard/surveys/<uuid:pk>/',    SurveyDetailView.as_view()),

    # Dashboard — questions (nested under survey)
    path('dashboard/surveys/<uuid:survey_pk>/questions/',           QuestionListView.as_view()),
    path('dashboard/surveys/<uuid:survey_pk>/questions/<uuid:pk>/', QuestionDetailView.as_view()),

    # Dashboard — alerts
    path('dashboard/alerts/',           AlertListView.as_view()),
    path('dashboard/alerts/<uuid:pk>/', AlertDetailView.as_view()),

    # Dashboard — insights
    path('dashboard/insights/', InsightsView.as_view()),

    # Dashboard — comments
    path('dashboard/comments/', CommentFeedView.as_view()),

    # Dashboard — organization
    path('dashboard/organization/', OrganizationView.as_view()),

    # Incentives
    path('dashboard/incentives/',                       IncentiveListCreateView.as_view()),
    path('dashboard/incentives/<uuid:pk>/',             IncentiveDetailView.as_view()),
    path('dashboard/incentives/<uuid:pk>/assign/',      IncentiveAssignView.as_view()),
    path('dashboard/redeem/',                           RedeemValidateView.as_view()),
    path('dashboard/redeem/<str:code>/use/',            RedeemUseView.as_view()),

    # Public survey PWA — session_token is a UUID string minted by TagSessionView
    path('survey/<str:session_token>/',             PublicSurveyDetailView.as_view()),
    path('survey/<str:session_token>/response/',    SurveyResponseView.as_view()),
    path('survey/location/<uuid:location_id>/session/', QrSessionView.as_view()),

    # NFC tag claim + session mint
    path('tags/<uuid:tag_id>/',             NfcTagView.as_view()),
    path('tags/<uuid:tag_id>/session/',     TagSessionView.as_view()),

    # Placards — public entry, business claim
    path('placards/check/',                         PlacardCheckView.as_view()),
    path('placards/code/<str:code>/',               PlacardByCodeView.as_view()),
    path('placards/<uuid:pk>/',                     PlacardDetailView.as_view()),
    path('placards/<uuid:pk>/session/',             PlacardSessionView.as_view()),
    path('placards/<uuid:pk>/tap/',                 PlacardTapView.as_view()),
    path('placards/<uuid:pk>/claim/',               PlacardClaimView.as_view()),

    # Contact form (public)
    path('contact/', ContactSubmissionView.as_view()),

    # Demo session (public)
    path('demo/session/', DemoSessionView.as_view()),

    # Admin
    path('admin/overview/',                         AdminOverviewView.as_view()),
    path('admin/organizations/',                    AdminOrganizationListView.as_view()),
    path('admin/tags/',                             AdminTagListView.as_view()),
    path('admin/signups/',                          AdminRecentSignupsView.as_view()),
    path('admin/tags/<uuid:tag_id>/release/',       AdminTagDetailView.as_view()),
    path('admin/orgs/<uuid:org_id>/',               AdminOrgDetailView.as_view()),
    path('admin/orgs/<uuid:org_id>/tags/',          AdminOrgTagsView.as_view()),
    path('admin/orgs/<uuid:org_id>/locations/',     AdminOrgLocationsView.as_view()),
    path('admin/contacts/',                         AdminContactListView.as_view()),
    path('admin/contacts/<uuid:pk>/',               AdminContactDetailView.as_view()),
    path('admin/placard-batches/',                  AdminPlacardBatchListView.as_view()),
    path('admin/placard-batches/<uuid:pk>/',        AdminPlacardBatchView.as_view()),
    path('admin/placard-batches/<uuid:pk>/chips/',  AdminPlacardBatchChipsView.as_view()),
    path('admin/placard-batches/<uuid:pk>/export.csv', AdminPlacardBatchExportView.as_view(), {'fmt': 'csv'}),
    path('admin/placard-batches/<uuid:pk>/audit.csv', AdminPlacardBatchExportView.as_view(), {'fmt': 'audit'}),
    path('admin/placard-batches/<uuid:pk>/qr.zip',  AdminPlacardBatchExportView.as_view(), {'fmt': 'zip'}),
    path('admin/placards/',                         AdminPlacardListView.as_view()),
    path('admin/placards/<uuid:pk>/',               AdminPlacardDetailView.as_view()),
    path('admin/placards/<uuid:pk>/unpair/',        AdminPlacardActionView.as_view(), {'action': 'unpair'}),
    path('admin/placards/<uuid:pk>/release/',       AdminPlacardActionView.as_view(), {'action': 'release'}),
    path('admin/placards/<uuid:pk>/retire/',        AdminPlacardActionView.as_view(), {'action': 'retire'}),
    path('admin/placards/<uuid:pk>/restore/',       AdminPlacardActionView.as_view(), {'action': 'restore'}),
    path('admin/placards/<uuid:pk>/sent/',          AdminPlacardActionView.as_view(), {'action': 'sent'}),
    path('admin/pairing/',                          AdminPairingView.as_view()),

    # Billing
    path('billing/checkout/', CheckoutView.as_view()),
    path('billing/portal/',   PortalView.as_view()),
    path('billing/trial/',    StartTrialView.as_view()),
    path('billing/webhook/',  WebhookView.as_view()),
]