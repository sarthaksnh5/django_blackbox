"""
Data models for server incidents.
"""
import uuid
from datetime import timedelta

import django
from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.db import models, transaction
from django.db.models import Max
from django.db.models.functions import Cast, Substr
from django.utils import timezone

try:
    from django.contrib.postgres.fields import ArrayField
except ImportError:
    # ArrayField not available (not using Postgres)
    ArrayField = None


INCIDENT_PREFIX = "INCIDENT-"


def next_incident_number(queryset) -> int:
    """Highest INCIDENT-<n> number in ``queryset`` plus one.

    Compares the numeric part, so INCIDENT-10000 sorts after INCIDENT-9999
    (a text sort would not, and every new ID after 9999 would collide).
    """
    result = (
        queryset.filter(incident_id__regex=r"^INCIDENT-[0-9]+$")
        .annotate(
            _num=Cast(Substr("incident_id", len(INCIDENT_PREFIX) + 1), output_field=models.BigIntegerField())
        )
        .aggregate(highest=Max("_num"))
    )
    return (result["highest"] or 0) + 1


class IncidentManager(models.Manager):
    """Manager for Incident with deduplication support."""

    def create_or_increment(
        self,
        signature: str,
        defaults: dict,
        window_seconds: int = 300,
    ) -> tuple["Incident", bool]:
        """
        Create an incident, or count another occurrence of a recent open one.

        An OPEN incident with the same signature seen within
        ``window_seconds`` gets its occurrence count increased instead of a
        new row. New incidents get the next INCIDENT-<n> ID; a concurrent
        insert of the same ID raises IntegrityError, which the caller retries.
        """
        alias = self.db
        with transaction.atomic(using=alias):
            since = timezone.now() - timedelta(seconds=window_seconds)
            existing = (
                self.filter(dedup_hash=signature, occurred_at__gte=since, status=Incident.Status.OPEN)
                .order_by("-occurred_at")
                .select_for_update()
                .first()
            )
            if existing:
                existing.occurrence_count += 1
                existing.occurred_at = timezone.now()
                for key in ("exception_message", "path", "ip_address"):
                    if key in defaults:
                        setattr(existing, key, defaults[key])
                existing.save(
                    update_fields=["occurrence_count", "occurred_at", "exception_message", "path", "ip_address"]
                )
                return existing, False

            defaults = dict(defaults)
            defaults["incident_id"] = f"{INCIDENT_PREFIX}{next_incident_number(self.all()):04d}"
            return self.create(**defaults), True


def _status_constraint() -> models.CheckConstraint:
    condition = models.Q(status__in=["OPEN", "ACKNOWLEDGED", "RESOLVED", "SUPPRESSED"])
    # Django 5.1 renamed ``check`` to ``condition``; 6.0 removed ``check``.
    if django.VERSION >= (5, 1):
        return models.CheckConstraint(condition=condition, name="valid_status")
    return models.CheckConstraint(check=condition, name="valid_status")


class Incident(models.Model):
    """
    Model to track server-side 5xx errors with rich metadata.
    
    Only captures 5xx errors, never 4xx.
    """

    class Status(models.TextChoices):
        """Incident status choices."""
        OPEN = "OPEN", "Open"
        ACKNOWLEDGED = "ACKNOWLEDGED", "Acknowledged"
        RESOLVED = "RESOLVED", "Resolved"
        SUPPRESSED = "SUPPRESSED", "Suppressed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    request_id = models.UUIDField(help_text="Per-request correlation ID")
    incident_id = models.CharField(
        max_length=50,
        unique=True,
        help_text="Public-facing incident ID returned to clients (e.g., INCIDENT-0001)",
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.OPEN,
        db_index=True,
    )
    http_status = models.PositiveSmallIntegerField()
    method = models.CharField(max_length=10)
    path = models.TextField(db_index=True)
    query_string = models.TextField(null=True, blank=True)
    user_id = models.TextField(null=True, blank=True, db_index=True)
    # SHA-256 of the session key, never the key itself.
    session_key = models.CharField(max_length=64, null=True, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True, db_index=True)
    user_agent = models.TextField(null=True, blank=True)
    headers = models.JSONField(default=dict)
    body_preview = models.TextField(null=True, blank=True)
    content_type = models.CharField(max_length=255, null=True, blank=True)
    exception_class = models.CharField(max_length=255, null=True, blank=True)
    exception_message = models.TextField(null=True, blank=True)
    stacktrace = models.TextField(null=True, blank=True)
    occurred_at = models.DateTimeField(auto_now_add=True, db_index=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    notes = models.TextField(null=True, blank=True)
    
    # Tags: Use ArrayField if Postgres, otherwise CharField
    tags = (
        ArrayField(
            models.CharField(max_length=100),
            default=list,
            blank=True,
            size=None,
        )
        if ArrayField is not None
        else models.CharField(
            max_length=1024,
            blank=True,
            default="",
        )
    )
    
    dedup_hash = models.CharField(max_length=64, db_index=True)
    occurrence_count = models.IntegerField(default=1)

    objects = IncidentManager()
    
    @classmethod
    def generate_incident_id(cls) -> str:
        """The next INCIDENT-<n> ID (informational; creation assigns its own)."""
        return f"{INCIDENT_PREFIX}{next_incident_number(cls.objects.all()):04d}"

    class Meta:
        ordering = ["-occurred_at"]
        indexes = [
            models.Index(fields=["-occurred_at"]),
            models.Index(fields=["dedup_hash"]),
            models.Index(fields=["status", "-occurred_at"]),
        ]
        constraints = [_status_constraint()]

    def __str__(self) -> str:
        """String representation."""
        return f"Incident {self.incident_id} ({self.path}) - {self.status}"

    def save(self, *args, **kwargs):
        """Override save to auto-set resolved_at when moving to RESOLVED."""
        if self.status == self.Status.RESOLVED and not self.resolved_at:
            self.resolved_at = timezone.now()
        elif self.status != self.Status.RESOLVED and self.resolved_at:
            # Clear resolved_at if status changes away from RESOLVED
            self.resolved_at = None
        super().save(*args, **kwargs)


class RequestActivity(models.Model):
    """
    Model to track all HTTP request/response activity with rich metadata.
    
    Captures 2xx, 3xx, 4xx, and 5xx responses. Can optionally track
    instance state changes for mutating operations (POST/PUT/PATCH/DELETE).
    """

    id = models.BigAutoField(primary_key=True)
    
    # Core metadata
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    method = models.CharField(max_length=10)
    path = models.TextField()
    full_path = models.TextField(blank=True)  # path + querystring
    http_status = models.IntegerField()
    response_time_ms = models.FloatField(null=True, blank=True)
    
    # View/route resolution
    view_name = models.CharField(max_length=255, blank=True)
    route_name = models.CharField(max_length=255, blank=True)
    
    # Request IDs / Correlation
    request_id = models.CharField(max_length=64, blank=True, db_index=True)
    incident = models.ForeignKey(
        "django_blackbox.Incident",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="activities",
    )
    
    # User context
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="request_activities",
    )
    is_authenticated = models.BooleanField(default=False)
    
    # Client info
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.TextField(blank=True)
    
    # Related object (Generic FK for detail views)
    content_type = models.ForeignKey(
        ContentType,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="request_activities",
    )
    object_id = models.CharField(max_length=255, blank=True)
    related_object = GenericForeignKey("content_type", "object_id")
    
    # Request & response data (JSON/text; redacted/truncated as per settings)
    request_headers = models.JSONField(default=dict, blank=True)
    request_body = models.TextField(blank=True)
    response_headers = models.JSONField(default=dict, blank=True)
    response_body = models.TextField(blank=True)
    
    # Instance state change tracking for POST/PUT/PATCH/DELETE
    # High-level action label, e.g. "create", "update", "delete", "custom"
    action = models.CharField(max_length=64, blank=True)
    
    # JSON snapshots of instance state BEFORE and AFTER the operation
    # (e.g. serializer data or model_to_dict output)
    instance_before = models.JSONField(default=dict, blank=True)
    instance_after = models.JSONField(default=dict, blank=True)
    
    # Optional computed diff between before/after (field -> [old, new])
    instance_diff = models.JSONField(default=dict, blank=True)
    
    # Custom action and payload for developer-defined activities
    custom_action = models.CharField(max_length=128, blank=True)
    custom_payload = models.JSONField(default=dict, blank=True)
    
    # Any extra metadata (e.g. tags, feature flags, etc.)
    extra = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["created_at"]),
            models.Index(fields=["http_status"]),
            models.Index(fields=["method", "path"]),
            models.Index(fields=["user", "created_at"]),
        ]

    def __str__(self):
        return f"{self.method} {self.path} [{self.http_status}] ({self.request_id})"


class RequestDocument(models.Model):
    """
    A file sent in a form request or returned as a response, for one
    RequestActivity row.

    The bytes live in DOCUMENT_STORAGE under ``storage_key``; this table only
    holds metadata. Deleting the row (directly or through its activity) also
    deletes the stored file.
    """

    class Direction(models.TextChoices):
        REQUEST = "request", "Request"
        RESPONSE = "response", "Response"

    id = models.BigAutoField(primary_key=True)
    activity = models.ForeignKey(
        "django_blackbox.RequestActivity",
        on_delete=models.CASCADE,
        related_name="documents",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    direction = models.CharField(max_length=10, choices=Direction.choices)
    field_name = models.CharField(max_length=255, blank=True)
    file_name = models.CharField(max_length=255, blank=True)
    content_type = models.CharField(max_length=255, blank=True)
    size = models.BigIntegerField(null=True, blank=True)
    sha256 = models.CharField(max_length=64, blank=True)
    stored = models.BooleanField(default=False)
    storage_key = models.CharField(max_length=512, blank=True)
    error = models.TextField(blank=True)

    class Meta:
        ordering = ["id"]
        permissions = [("download_requestdocument", "Can download stored request documents")]

    def __str__(self):
        return f"{self.direction}: {self.file_name or '(unnamed)'} ({self.size or 0} bytes)"


# Explicit exports for public API
__all__ = [
    "Incident",
    "RequestActivity",
    "RequestDocument",
    "IncidentManager",
]

