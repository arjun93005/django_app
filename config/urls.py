from django.apps import apps
from django.contrib import admin
from django.urls import include, path
from django.views.generic import RedirectView

from apps.core.views import healthz, readyz

urlpatterns = [
    path("healthz", healthz, name="healthz"),
    path("readyz", readyz, name="readyz"),
    path("admin/", admin.site.urls),
    path("api/v1/", include("apps.catalog.api.urls")),
    path("api/v1/crawler/", include("apps.crawler.api.urls")),
    path("api/v1/analytics/", include("apps.analytics.urls")),
    path("api/v1/exports/", include("apps.exports.urls")),
]

if apps.is_installed("apps.cockpit"):  # config.settings.cockpit only
    urlpatterns += [path("cockpit/", include("apps.cockpit.urls")), path("", RedirectView.as_view(url="/cockpit/"))]
