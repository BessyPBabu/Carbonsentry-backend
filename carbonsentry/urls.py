"""
URL configuration for carbonsentry project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.0/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""

import hmac

from django.conf import settings
from django.contrib import admin
from django.http import Http404
from django.urls import path,include
from django_prometheus import exports


def metrics_view(request):
    """
    Prometheus metrics. Locally nginx hides this path. When hosted there is no
    nginx, so if METRICS_TOKEN is set the scraper must send it as a Bearer token.
    """
    token = getattr(settings, "METRICS_TOKEN", "")
    if token:
        sent = request.headers.get("Authorization", "")
        if not hmac.compare_digest(sent, f"Bearer {token}"):
            raise Http404()
    return exports.ExportToDjangoView(request)


urlpatterns = [
    path("metrics", metrics_view, name="prometheus-django-metrics"),
    path("admin/", admin.site.urls),
    path("api/accounts/", include("accounts.urls")),
    path('api/vendors/', include('vendors.urls')),
    path('api/ai-validation/', include('ai_validation.urls')),
    path('api/communication/', include('communication.urls')),
    path('api/audit_logs/', include('audit_logs.urls')),
    path('api/reports/', include('reports.urls')),

]

