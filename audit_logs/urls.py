from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .views import AuditLogViewSet

router = DefaultRouter()
router.include_root_view = False  # unused index page that skips role checks
router.register(r'', AuditLogViewSet, basename='audit-logs')

urlpatterns = [
    path('', include(router.urls)),
]