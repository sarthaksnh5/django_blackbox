"""
Admin for incidents, request activity and request documents.

Everything shown here came from untrusted clients, so values are always
escaped. Activity rows are read-only; only superusers may delete them.
Stored documents can be downloaded only by users that pass
DOCUMENT_ACCESS_CALLABLE (by default, superusers).
"""
import json

from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html, format_html_join

from django_blackbox.documents import can_download_documents, get_document_storage
from django_blackbox.models import Incident, RequestActivity, RequestDocument

_PRE_STYLE = (
    "background: #f5f5f5; padding: 10px; border-radius: 4px; overflow-x: auto; "
    "max-height: 400px; overflow-y: auto; white-space: pre-wrap;"
)


def _pre(value):
    """Escaped <pre> block for any stored value (dicts are pretty-printed)."""
    if value in (None, "", {}, []):
        return "-"
    if isinstance(value, (dict, list)):
        value = json.dumps(value, indent=2, ensure_ascii=False, default=str)
    return format_html('<pre style="{}">{}</pre>', _PRE_STYLE, str(value))


def _headers_text(headers):
    if not headers:
        return None
    return "\n".join(f"{k}: {v}" for k, v in headers.items())


def _truncate(text, length=50):
    text = text or ""
    return f"{text[: length - 3]}..." if len(text) > length else text


@admin.register(Incident)
class IncidentAdmin(admin.ModelAdmin):
    list_display = [
        "incident_id",
        "status",
        "http_status",
        "method",
        "path_truncated",
        "occurred_at",
        "occurrence_count",
    ]
    list_filter = ["status", "http_status", ("occurred_at", admin.DateFieldListFilter)]
    search_fields = ["path", "incident_id", "request_id", "exception_class", "user_id", "ip_address"]
    readonly_fields = [
        "id",
        "request_id",
        "incident_id",
        "occurred_at",
        "resolved_at",
        "occurrence_count",
        "dedup_hash",
        "session_key",
        "formatted_stacktrace",
        "formatted_headers",
        "formatted_body_preview",
    ]
    fieldsets = (
        (
            "Identifiers",
            {
                "fields": ("incident_id", "request_id", "status", "occurred_at", "resolved_at"),
                "classes": ("wide",),
            },
        ),
        (
            "Request Information",
            {
                "fields": (
                    "http_status",
                    "method",
                    "path",
                    "query_string",
                    "content_type",
                ),
                "classes": ("wide",),
            },
        ),
        (
            "User Information",
            {
                "fields": (
                    "user_id",
                    "session_key",
                    "ip_address",
                    "user_agent",
                ),
                "classes": ("collapse",),
            },
        ),
        (
            "Exception Details",
            {
                "fields": (
                    "exception_class",
                    "exception_message",
                    "formatted_stacktrace",
                ),
                "classes": ("collapse",),
            },
        ),
        (
            "Request Data",
            {
                "fields": (
                    "formatted_headers",
                    "formatted_body_preview",
                ),
                "classes": ("collapse",),
            },
        ),
        (
            "Deduplication",
            {
                "fields": ("dedup_hash", "occurrence_count"),
                "classes": ("collapse",),
            },
        ),
        (
            "Notes",
            {
                "fields": ("notes", "tags"),
            },
        ),
    )
    actions = ["mark_acknowledged", "mark_resolved", "mark_suppressed"]

    @admin.display(description="Path")
    def path_truncated(self, obj):
        return _truncate(obj.path)

    @admin.display(description="Stacktrace")
    def formatted_stacktrace(self, obj):
        return _pre(obj.stacktrace)

    @admin.display(description="Headers")
    def formatted_headers(self, obj):
        return _pre(_headers_text(obj.headers))

    @admin.display(description="Body Preview")
    def formatted_body_preview(self, obj):
        return _pre(obj.body_preview)

    @admin.action(description="Mark as Acknowledged")
    def mark_acknowledged(self, request, queryset):
        queryset.update(status=Incident.Status.ACKNOWLEDGED, resolved_at=None)

    @admin.action(description="Mark as Resolved")
    def mark_resolved(self, request, queryset):
        queryset.update(status=Incident.Status.RESOLVED, resolved_at=timezone.now())

    @admin.action(description="Mark as Suppressed")
    def mark_suppressed(self, request, queryset):
        queryset.update(status=Incident.Status.SUPPRESSED, resolved_at=None)


class RequestDocumentInline(admin.TabularInline):
    model = RequestDocument
    extra = 0
    can_delete = False
    fields = ["direction", "field_name", "file_name", "content_type", "size", "sha256", "stored", "error"]
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(RequestActivity)
class RequestActivityAdmin(admin.ModelAdmin):
    list_display = [
        "created_at",
        "method",
        "path_truncated",
        "http_status",
        "user",
        "action",
        "custom_action",
        "request_id",
        "response_time_ms",
    ]
    list_filter = ["method", "http_status", ("created_at", admin.DateFieldListFilter), "action", "is_authenticated"]
    list_select_related = ["user"]
    show_full_result_count = False
    date_hierarchy = "created_at"
    search_fields = ["path", "request_id", "ip_address", "custom_action", "view_name", "route_name"]
    inlines = [RequestDocumentInline]
    readonly_fields = [
        "id",
        "created_at",
        "method",
        "path",
        "full_path",
        "http_status",
        "response_time_ms",
        "view_name",
        "route_name",
        "request_id",
        "incident",
        "user",
        "is_authenticated",
        "ip_address",
        "user_agent",
        "content_type",
        "object_id",
        "formatted_request_headers",
        "formatted_request_body",
        "document_list",
        "formatted_response_headers",
        "formatted_response_body",
        "action",
        "formatted_instance_before",
        "formatted_instance_after",
        "formatted_instance_diff",
        "custom_action",
        "formatted_custom_payload",
        "formatted_extra",
    ]
    fieldsets = (
        (
            "Request Information",
            {
                "fields": (
                    "created_at",
                    "method",
                    "path",
                    "full_path",
                    "http_status",
                    "response_time_ms",
                    "view_name",
                    "route_name",
                ),
                "classes": ("wide",),
            },
        ),
        (
            "Correlation",
            {
                "fields": ("request_id", "incident"),
                "classes": ("wide",),
            },
        ),
        (
            "User Information",
            {
                "fields": (
                    "user",
                    "is_authenticated",
                    "ip_address",
                    "user_agent",
                ),
                "classes": ("collapse",),
            },
        ),
        (
            "Related Object",
            {
                "fields": ("content_type", "object_id"),
                "classes": ("collapse",),
            },
        ),
        (
            "Request Data",
            {
                "fields": (
                    "formatted_request_headers",
                    "formatted_request_body",
                    "document_list",
                ),
                "classes": ("collapse",),
            },
        ),
        (
            "Response Data",
            {
                "fields": (
                    "formatted_response_headers",
                    "formatted_response_body",
                ),
                "classes": ("collapse",),
            },
        ),
        (
            "Instance Change Tracking",
            {
                "fields": (
                    "action",
                    "formatted_instance_before",
                    "formatted_instance_after",
                    "formatted_instance_diff",
                ),
                "classes": ("collapse",),
            },
        ),
        (
            "Custom Activity",
            {
                "fields": (
                    "custom_action",
                    "formatted_custom_payload",
                    "formatted_extra",
                ),
                "classes": ("collapse",),
            },
        ),
    )

    # Activity rows are an audit trail: read-only, deletable by superusers.
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return bool(request.user.is_superuser)

    def get_urls(self):
        urls = [
            path(
                "document/<int:document_id>/download/",
                self.admin_site.admin_view(self.download_document),
                name="django_blackbox_requestdocument_download",
            ),
        ]
        return urls + super().get_urls()

    def download_document(self, request, document_id):
        if not can_download_documents(request.user):
            raise PermissionDenied
        document = get_object_or_404(RequestDocument, pk=document_id)
        if not document.stored or not document.storage_key:
            raise Http404("This document was not stored.")
        try:
            handle = get_document_storage().open(document.storage_key, "rb")
        except (FileNotFoundError, OSError) as exc:
            raise Http404("The stored file is missing.") from exc
        response = FileResponse(
            handle,
            as_attachment=True,
            filename=document.file_name or f"document-{document.pk}",
            content_type="application/octet-stream",
        )
        response["X-Content-Type-Options"] = "nosniff"
        response["Content-Security-Policy"] = "default-src 'none'; sandbox"
        return response

    @admin.display(description="Path")
    def path_truncated(self, obj):
        return _truncate(obj.path)

    @admin.display(description="Documents")
    def document_list(self, obj):
        # Links are shown to every admin viewer; the download view itself
        # enforces DOCUMENT_ACCESS_CALLABLE.
        documents = list(obj.documents.all())
        if not documents:
            return "-"
        parts = []
        for doc in documents:
            label = f"{doc.direction}: {doc.file_name or '(unnamed)'} ({doc.size or 0} bytes)"
            if doc.stored:
                url = reverse(
                    f"{self.admin_site.name}:django_blackbox_requestdocument_download",
                    args=[doc.pk],
                )
                parts.append(format_html('<a href="{}">{}</a>', url, label))
            else:
                parts.append(format_html("{} - not stored", label))
        return format_html_join(format_html("<br>"), "{}", ((p,) for p in parts))

    @admin.display(description="Request Headers")
    def formatted_request_headers(self, obj):
        return _pre(_headers_text(obj.request_headers))

    @admin.display(description="Request Body")
    def formatted_request_body(self, obj):
        return _pre(obj.request_body)

    @admin.display(description="Response Headers")
    def formatted_response_headers(self, obj):
        return _pre(_headers_text(obj.response_headers))

    @admin.display(description="Response Body")
    def formatted_response_body(self, obj):
        return _pre(obj.response_body)

    @admin.display(description="Instance Before")
    def formatted_instance_before(self, obj):
        return _pre(obj.instance_before)

    @admin.display(description="Instance After")
    def formatted_instance_after(self, obj):
        return _pre(obj.instance_after)

    @admin.display(description="Instance Diff")
    def formatted_instance_diff(self, obj):
        return _pre(obj.instance_diff)

    @admin.display(description="Custom Payload")
    def formatted_custom_payload(self, obj):
        return _pre(obj.custom_payload)

    @admin.display(description="Extra")
    def formatted_extra(self, obj):
        return _pre(obj.extra)
