from django.contrib import admin
from django.urls import include, path
from rest_framework.routers import DefaultRouter

from . import views

router = DefaultRouter()
router.register("items", views.ItemViewSet, basename="item")

urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/blackbox/", include("django_blackbox.api.urls")),
    path("echo/", views.echo),
    path("boom/", views.boom),
    path("bad/", views.bad_request),
    path("login/", views.login),
    path("download/pdf/", views.pdf_download),
    path("download/stream/", views.stream_download),
    path("drf/boom/", views.DrfBoom.as_view()),
    path("drf/server-incident/", views.DrfServerIncident.as_view()),
    path("drf/helper-error/", views.DrfHelperError.as_view()),
    path("upload/", views.Upload.as_view()),
    path("upload-no-store/", views.UploadNoStore.as_view()),
    path("", include(router.urls)),
]
