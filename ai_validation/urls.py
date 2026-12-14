from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .overview_views import EmissionsOverviewView
from .views import (
    DocumentValidationViewSet,
    VendorRiskProfileViewSet,
    ManualReviewQueueViewSet,
    AIMonitoringView,
    IndustryEmissionThresholdListView
)

router = DefaultRouter()
router.include_root_view = False  # nothing uses it, and it skipped role checks
router.register(r'validations', DocumentValidationViewSet, basename='validation')
router.register(r'risk-profiles', VendorRiskProfileViewSet, basename='risk-profile')
router.register(r'manual-reviews', ManualReviewQueueViewSet, basename='manual-review')

urlpatterns = [
    path('', include(router.urls)),
    path('monitoring/', AIMonitoringView.as_view(), name='ai-monitoring'),
    path('emissions-overview/', EmissionsOverviewView.as_view(), name='emissions-overview'),
    path('thresholds/', IndustryEmissionThresholdListView.as_view(), name='emission-thresholds')
]