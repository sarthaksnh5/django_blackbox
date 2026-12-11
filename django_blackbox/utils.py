"""
Utility functions for hashing, metadata collection, and fallback logging.
"""
from __future__ import annotations

import datetime
import decimal
import hashlib
import json
import logging
import re
import uuid
from datetime import timedelta
from ipaddress import ip_address
from typing import Any

from django.http import HttpRequest
from django.utils import timezone

from django_blackbox import redaction
from django_blackbox.conf import get_conf
from django_blackbox.payload import (
    build_incident_body_preview,
    clean_text,
    unwrap_request,
)
from django_blackbox.request_id import get_request_id

logger = logging.getLogger(__name__)


def should_capture_status_code(status_code: int) -> bool:
    """Return True when ``status_code`` matches CAPTURE_STATUS_CODES."""
    config = get_conf()
    if not config.ENABLED:
        return False
    for rule in config.CAPTURE_STATUS_CODES:
        if isinstance(rule, (tuple, list)) and len(rule) == 2:
            start, end = rule
            if start <= status_code <= end:
                return True
        elif isinstance(rule, int) and status_code == rule:
            return True
    return False


def redact_headers(headers: dict[str, Any], keys: list[str] | None = None, mask: str | None = None) -> dict[str, Any]:
    """Mask sensitive headers.

    ``keys`` and ``mask`` are accepted for backwards compatibility; when given,
    only those header names are masked with that mask.
    """
    if keys is None:
        return redaction.redact_headers(headers)
    mask = get_conf().REDACT_MASK if mask is None else mask
    keys_lower = {k.lower() for k in keys}
    return {k: (mask if k.lower() in keys_lower else v) for k, v in headers.items()}


def redact_body(
    payload: bytes | str | dict | Any,
    fields: list[str] | None,
    mask: str,
    max_bytes: int,
    content_type: str | None,
) -> str:
    """Redact and truncate a body (kept for backwards compatibility)."""
    from django_blackbox.payload import is_textual_content_type, truncate_text

    field_set = frozenset(f.lower() for f in (fields or [])) or None
    if isinstance(payload, bytes):
        if not is_textual_content_type(content_type):
            return f"[Binary content: {len(payload)} bytes]"
        try:
            payload = payload.decode("utf-8")
        except UnicodeDecodeError:
            return f"[Binary content: {len(payload)} bytes]"
    if isinstance(payload, dict):
        text = json.dumps(_redact_with(payload, field_set, mask), separators=(",", ":"), default=str)
    elif isinstance(payload, str):
        if content_type and "json" in content_type:
            try:
                text = json.dumps(
                    _redact_with(json.loads(payload), field_set, mask),
                    separators=(",", ":"),
                    default=str,
                )
            except ValueError:
                text = redaction.redact_text(payload)
        else:
            text = redaction.redact_text(payload)
    else:
        text = str(payload)
    return clean_text(truncate_text(text, max_bytes))


def _redact_with(value: Any, fields: frozenset | None, mask: str) -> Any:
    if fields is None:
        return redaction.redact_value(value, mask)
    if isinstance(value, dict):
        return {
            k: (mask if redaction.is_sensitive_key(k, fields) else _redact_with(v, fields, mask))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact_with(v, fields, mask) for v in value]
    return value


def normalize_message(message: str) -> str:
    """Replace UUIDs, long numbers and IP addresses with placeholders."""
    message = re.sub(
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
        "<UUID>",
        message,
        flags=re.IGNORECASE,
    )
    message = re.sub(r"\b\d{5,}\b", "<ID>", message)
    message = re.sub(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", "<IP>", message)
    return message


def compute_signature(exception_class: str | None, path: str, message: str) -> str:
    """SHA-256 deduplication signature for an incident."""
    normalized_msg = normalize_message(message or "")
    signature_str = f"{exception_class or 'HTTP5xx'}|{path}|{normalized_msg}"
    return hashlib.sha256(signature_str.encode("utf-8")).hexdigest()


def _valid_ip(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return str(ip_address(value.strip()))
    except ValueError:
        return None


def extract_ip_address(request: HttpRequest) -> str | None:
    """Client IP address, honouring NUM_PROXIES.

    With NUM_PROXIES = None the left-most X-Forwarded-For value is used (the
    old behaviour; any client can forge it). With NUM_PROXIES = N the address
    N hops from the right is used, which only your own proxies can set.
    """
    request = unwrap_request(request)
    num_proxies = get_conf().NUM_PROXIES
    remote = _valid_ip(request.META.get("REMOTE_ADDR"))
    xff = request.META.get("HTTP_X_FORWARDED_FOR")

    if num_proxies is None:
        if xff:
            ip = _valid_ip(xff.split(",")[0])
            if ip:
                return ip
        ip = _valid_ip(request.META.get("HTTP_X_REAL_IP"))
        return ip or remote

    if num_proxies <= 0 or not xff:
        return remote
    hops = [h.strip() for h in xff.split(",") if h.strip()]
    if not hops:
        return remote
    index = max(len(hops) - num_proxies, 0)
    return _valid_ip(hops[index]) or remote


def extract_user_agent(request: HttpRequest) -> str | None:
    return clean_text(unwrap_request(request).META.get("HTTP_USER_AGENT"))


def resolve_user(request: HttpRequest) -> str | None:
    """A string identifier for the request's user, or None."""
    config = get_conf()
    if config.USER_RESOLUTION_CALLABLE:
        try:
            from django.utils.module_loading import import_string

            return import_string(config.USER_RESOLUTION_CALLABLE)(request)
        except Exception as exc:  # noqa: BLE001 - never break error capture
            logger.warning("Error calling USER_RESOLUTION_CALLABLE: %s", exc)

    user = getattr(request, "user", None)
    if user is not None and getattr(user, "is_authenticated", False):
        return str(user.pk)
    return None


def hash_session_key(session_key: str | None) -> str | None:
    """Store a fingerprint of the session key, never the key itself."""
    if not session_key:
        return None
    return hashlib.sha256(session_key.encode("utf-8")).hexdigest()


def request_headers(request: Any) -> dict[str, Any]:
    """Incoming HTTP headers, redacted when redaction is on."""
    django_request = unwrap_request(request)
    headers = {}
    for key, value in django_request.META.items():
        if key.startswith("HTTP_"):
            headers[key[5:].replace("_", "-").title()] = clean_text(value)
    if "CONTENT_TYPE" in django_request.META:
        headers.setdefault("Content-Type", django_request.META["CONTENT_TYPE"])
    return redaction.redact_headers(headers)


def collect_request_meta(request: HttpRequest) -> dict[str, Any]:
    """Collect redacted metadata about the request for an incident."""
    config = get_conf()
    django_request = unwrap_request(request)
    content_type = django_request.META.get("CONTENT_TYPE", "") or ""

    try:
        body_preview = build_incident_body_preview(
            django_request, config.MAX_BODY_BYTES, config.STORE_BODY_CONTENT_TYPES
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to build body preview: %s", exc)
        body_preview = "[Unable to parse body]"

    session = getattr(django_request, "session", None)
    session_key = getattr(session, "session_key", None) if session is not None else None

    return {
        "request_id": get_request_id(),
        "method": django_request.method,
        "path": clean_text(django_request.path),
        "query_string": redaction.redact_query_string(
            clean_text(django_request.META.get("QUERY_STRING", ""))
        ),
        "user_id": resolve_user(request),
        "session_key": hash_session_key(session_key),
        "ip_address": extract_ip_address(django_request),
        "user_agent": extract_user_agent(django_request),
        "headers": request_headers(django_request),
        "body_preview": body_preview,
        "content_type": content_type[:255],
    }


def safe_log_to_file(data: dict[str, Any]) -> None:
    """Append a JSON line to FALLBACK_FILE_PATH when a database write fails."""
    config = get_conf()
    if not config.FALLBACK_FILE_LOG:
        return
    try:
        entry = {"timestamp": timezone.now().isoformat(), **data}
        with open(config.FALLBACK_FILE_PATH, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to write to fallback log file: %s", exc)


def sanitize_for_json(value: Any) -> Any:
    """Recursively convert values into JSON-serialisable data without NULs."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return clean_text(value)
    if isinstance(value, (uuid.UUID, decimal.Decimal, datetime.datetime, datetime.date, datetime.time, timedelta)):
        return str(value)
    if isinstance(value, dict):
        return {str(sanitize_for_json(k)): sanitize_for_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [sanitize_for_json(v) for v in value]
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<{len(value)} bytes>"
    try:
        return clean_text(str(value))
    except Exception:  # noqa: BLE001
        return repr(value)
