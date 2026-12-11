"""
Views for the read-only API.
"""
import shlex

from rest_framework import filters, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from django_blackbox.models import Incident, RequestActivity
from .permissions import DEFAULT_PERMISSION_CLASS
from .serializers import IncidentSerializer, RequestActivitySerializer


class IncidentViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Read-only ViewSet for Incident model.
    
    Provides:
    - GET /api/incidents/               - List all incidents
    - GET /api/incidents/{incident_id}/  - Retrieve a specific incident
    """
    
    queryset = Incident.objects.all()
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ["incident_id", "path", "exception_class"]
    ordering_fields = ["occurred_at", "occurrence_count", "http_status"]
    serializer_class = IncidentSerializer
    permission_classes = [DEFAULT_PERMISSION_CLASS]
    lookup_field = "request_id"

    @action(detail=True, methods=["get"])
    def curl(self, request, *args, **kwargs):
        """
        A curl command that reproduces the original request.

        Redacted values stay redacted. Every argument is shell-quoted, so
        pasting the command never runs anything stored in the incident.
        """
        incident = self.get_object()
        base_url = request.build_absolute_uri("/").rstrip("/")
        url = f"{base_url}{incident.path}"
        if incident.query_string:
            url = f"{url}{'&' if '?' in url else '?'}{incident.query_string}"

        parts = ["curl", "-X", shlex.quote(incident.method)]
        seen = set()
        for name, value in (incident.headers or {}).items():
            lowered = name.lower()
            if lowered in ("host", "content-length"):
                continue
            parts += ["-H", shlex.quote(f"{name}: {value}")]
            seen.add(lowered)

        body_methods = ("POST", "PUT", "PATCH", "DELETE")
        has_body = bool(incident.body_preview) and incident.method.upper() in body_methods
        if has_body:
            if incident.content_type and "content-type" not in seen:
                parts += ["-H", shlex.quote(f"Content-Type: {incident.content_type}")]
            parts += ["--data-raw", shlex.quote(incident.body_preview)]

        parts.append(shlex.quote(url))
        return Response({
            "curl": " ".join(parts),
            "method": incident.method,
            "url": url,
            "headers_count": len(incident.headers or {}),
            "has_body": has_body,
        })


class RequestActivityViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Read-only ViewSet for RequestActivity model.
    
    Provides:
    - GET /api/activities/               - List all activities
    - GET /api/activities/{id}/          - Retrieve a specific activity
    """
    
    queryset = RequestActivity.objects.select_related("user", "content_type").prefetch_related("documents")
    serializer_class = RequestActivitySerializer
    permission_classes = [DEFAULT_PERMISSION_CLASS]
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = [
        "method",
        "http_status",
        "user",
        "action",
        "custom_action",
        "request_id",
        "is_authenticated",
    ]
    ordering_fields = [
        "created_at",
        "http_status",
        "response_time_ms",
        "method",
        "path",
    ]
    ordering = ["-created_at"]
    search_fields = [
        "path",
        "request_id",
        "ip_address",
        "custom_action",
        "view_name",
        "route_name",
    ]