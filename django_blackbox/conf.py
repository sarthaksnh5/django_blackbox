"""
Configuration accessor for django-blackbox.

Reads the ``DJANGO_BLACKBOX`` dict from Django settings. Every setting and its
default lives once, in the :class:`Config` dataclass below. Unknown keys raise
``ImproperlyConfigured`` so typos do not pass silently.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, fields
from typing import Any

from django.core.exceptions import ImproperlyConfigured

DEFAULT_REDACT_HEADERS = [
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "x-api-key",
    "x-auth-token",
    "x-csrftoken",
]

# Matched against a key and against each word of it ("refresh_token",
# "refreshToken" and "X-Refresh-Token" all contain the word "token").
DEFAULT_REDACT_FIELDS = [
    "password",
    "passwd",
    "pwd",
    "secret",
    "token",
    "otp",
    "pin",
    "apikey",
    "api_key",
    "authorization",
    "session",
    "sessionid",
    "cookie",
    "csrf",
    "csrfmiddlewaretoken",
    "signature",
    "private_key",
    "access_token",
    "refresh_token",
    "client_secret",
]

DEFAULT_DOCUMENT_UPLOAD_TO = "blackbox/documents/%Y/%m/%d/"


@dataclass
class Config:
    """All django-blackbox settings with their defaults."""

    # --- Incident capture -------------------------------------------------
    ENABLED: bool = True
    ADD_REQUEST_ID_HEADER: bool = True
    ADD_INCIDENT_ID_HEADER: bool = True
    EXPOSE_JSON_ERROR_BODY: bool = True
    GENERIC_ERROR_MESSAGE: str = (
        "Something broke on our side. We've logged it. Share the Incident ID with support."
    )
    INCLUDE_INCIDENT_ID_IN_BODY: bool = True
    CAPTURE_STACKTRACE: bool = True
    CAPTURE_RESPONSE_5XX: bool = True
    CAPTURE_EXCEPTIONS: bool = True
    # Status codes that create incidents: ints and (start, end) ranges.
    CAPTURE_STATUS_CODES: list = field(default_factory=lambda: [(500, 599)])
    IGNORE_PATHS: list = field(default_factory=list)
    # Dotted exception class prefixes, e.g. "django.http.Http404".
    IGNORE_EXCEPTIONS: list = field(default_factory=list)
    SAMPLE_RATE: float = 1.0
    DEDUP_WINDOW_SECONDS: int = 300
    RETURN_ORIGINAL_500_STATUS: bool = True
    RETURN_400_INSTEAD_OF_500: bool = False
    CUSTOM_ERROR_FORMAT: dict | None = None
    # Accepted for backwards compatibility; not used.
    OVERRIDE_500_TEMPLATE: str | None = None
    USER_RESOLUTION_CALLABLE: str | None = None
    RETENTION_DAYS: int = 90

    # --- Bodies -----------------------------------------------------------
    MAX_BODY_BYTES: int = 2048
    STORE_BODY_CONTENT_TYPES: list = field(
        default_factory=lambda: [
            "application/json",
            "application/x-www-form-urlencoded",
            "multipart/form-data",
        ]
    )
    STORE_RESPONSE_BODY: bool = True
    MAX_RESPONSE_BODY_BYTES: int = 1024

    # --- Redaction --------------------------------------------------------
    REDACT_SENSITIVE_DATA: bool = True
    # Your lists are added to the defaults above. Set
    # REDACT_REPLACE_DEFAULTS = True to use only your own lists.
    REDACT_HEADERS: list = field(default_factory=list)
    REDACT_FIELDS: list = field(default_factory=list)
    REDACT_REPLACE_DEFAULTS: bool = False
    REDACT_MASK: str = "[REDACTED]"

    # --- Request metadata -------------------------------------------------
    # Reuse an incoming X-Request-ID when it is a valid UUID.
    TRUST_REQUEST_ID_HEADER: bool = True
    # Number of reverse proxies in front of Django. None keeps the old
    # behaviour (left-most X-Forwarded-For value, spoofable). 0 ignores
    # X-Forwarded-For. N takes the address N hops from the right.
    NUM_PROXIES: int | None = None

    # --- Storage ----------------------------------------------------------
    # Database alias used for every blackbox write. Point it at a second
    # alias for the same database so logging never shares the request's
    # transaction.
    DATABASE_ALIAS: str = "default"
    FALLBACK_FILE_LOG: bool = True
    FALLBACK_FILE_PATH: str = "server_incidents_fallback.log"

    # --- Activity log -----------------------------------------------------
    ACTIVITY_LOG_ENABLED: bool = True
    ACTIVITY_LOG_SAMPLE_RATE: float = 1.0
    ACTIVITY_LOG_IGNORE_PATHS: list = field(default_factory=list)
    # None falls back to RETENTION_DAYS.
    ACTIVITY_RETENTION_DAYS: int | None = None
    # Automatic before/after snapshots of saved and deleted model instances.
    ACTIVITY_TRACK_MODEL_CHANGES: bool = True
    # "app_label.ModelName" entries. Empty TRACKED_MODELS means all models.
    TRACKED_MODELS: list = field(default_factory=list)
    UNTRACKED_MODELS: list = field(default_factory=list)
    # Field names never copied into snapshots (redaction also applies).
    UNTRACKED_FIELDS: list = field(default_factory=lambda: ["password"])

    # --- Documents --------------------------------------------------------
    # Files uploaded in form requests and files returned as responses.
    # False: the activity row records the file's name, type and size only.
    # True: the file is also saved to DOCUMENT_STORAGE and listed in the
    # RequestDocument table. A view can override this with a
    # ``blackbox_store_documents`` attribute.
    DOCUMENT_STORE: bool = False
    # None: the project's default storage. A string: an alias from
    # settings.STORAGES. A dict: {"BACKEND": "...", "OPTIONS": {...}}, the
    # same shape as a STORAGES entry.
    DOCUMENT_STORAGE: Any = None
    DOCUMENT_UPLOAD_TO: str = DEFAULT_DOCUMENT_UPLOAD_TO
    # Larger files are listed but not saved.
    DOCUMENT_MAX_BYTES: int = 25 * 1024 * 1024
    # Dotted path to callable(user) -> bool deciding who may download stored
    # documents from the admin. Default: active superusers only.
    DOCUMENT_ACCESS_CALLABLE: str | None = None

    _compiled_ignore_paths: list = field(default_factory=list, init=False, repr=False)
    _compiled_activity_ignore_paths: list = field(default_factory=list, init=False, repr=False)
    _redact_headers: frozenset = field(default_factory=frozenset, init=False, repr=False)
    _redact_fields: frozenset = field(default_factory=frozenset, init=False, repr=False)

    def __post_init__(self):
        try:
            self._compiled_ignore_paths = [re.compile(p) for p in self.IGNORE_PATHS]
            self._compiled_activity_ignore_paths = [
                re.compile(p) for p in self.ACTIVITY_LOG_IGNORE_PATHS
            ]
        except re.error as exc:
            raise ImproperlyConfigured(f"DJANGO_BLACKBOX: invalid path regex: {exc}") from exc

        headers = list(self.REDACT_HEADERS)
        fields_ = list(self.REDACT_FIELDS)
        if not self.REDACT_REPLACE_DEFAULTS:
            headers = DEFAULT_REDACT_HEADERS + headers
            fields_ = DEFAULT_REDACT_FIELDS + fields_
        self._redact_headers = frozenset(h.lower() for h in headers)
        self._redact_fields = frozenset(f.lower() for f in fields_)

    # Kept for code that read the old attribute.
    @property
    def _compiled_ignore_exceptions(self) -> list:
        return list(self.IGNORE_EXCEPTIONS)

    @property
    def activity_retention_days(self) -> int:
        if self.ACTIVITY_RETENTION_DAYS is None:
            return self.RETENTION_DAYS
        return self.ACTIVITY_RETENTION_DAYS


_PUBLIC_FIELDS = frozenset(f.name for f in fields(Config) if f.init)

_config: Config | None = None


def get_conf() -> Config:
    """Return the current configuration, loading it from settings on first use."""
    global _config
    if _config is None:
        _reload_config()
    return _config


def _reload_config() -> None:
    global _config
    from django.conf import settings

    user_settings = dict(getattr(settings, "DJANGO_BLACKBOX", {}) or {})
    unknown = sorted(set(user_settings) - _PUBLIC_FIELDS)
    if unknown:
        raise ImproperlyConfigured(
            "DJANGO_BLACKBOX has unknown keys: " + ", ".join(unknown)
        )
    _config = Config(**user_settings)


def reset_config() -> None:
    """Forget the cached configuration (tests, setting_changed)."""
    global _config
    _config = None


def _on_setting_changed(*, setting, **kwargs):
    if setting == "DJANGO_BLACKBOX":
        reset_config()
