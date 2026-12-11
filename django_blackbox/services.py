"""
Core services for creating incidents and building error responses.
"""
from __future__ import annotations

import json
import logging
import random
import traceback
import uuid
from types import SimpleNamespace
from typing import Any

from django.db import IntegrityError
from django.http import JsonResponse

from django_blackbox.conf import get_conf
from django_blackbox.models import Incident
from django_blackbox.payload import unwrap_request
from django_blackbox.request_id import new_request_id
from django_blackbox.utils import (
    collect_request_meta,
    compute_signature,
    safe_log_to_file,
    should_capture_status_code,
)

logger = logging.getLogger(__name__)

from django_blackbox.constants import INCIDENT_ATTR, INCIDENT_FLAG, STACKTRACE_ATTR  # noqa: E402

_MAX_CREATE_ATTEMPTS = 5


def _json_500(message: str, incident_id: str | None, status: int = 500) -> JsonResponse:
    """JSON error response carrying the incident ID."""
    config = get_conf()
    response_status = status
    if config.RETURN_400_INSTEAD_OF_500 and status >= 500:
        response_status = 400

    if config.CUSTOM_ERROR_FORMAT:
        body = {}
        for key, value in config.CUSTOM_ERROR_FORMAT.items():
            if isinstance(value, str) and incident_id:
                value = value.replace("<incident_id>", str(incident_id))
            body[key] = value
        if "incident_id" not in body and incident_id:
            body["incident_id"] = str(incident_id)
    else:
        body = {"detail": message}
        if config.INCLUDE_INCIDENT_ID_IN_BODY and incident_id:
            body["incident_id"] = str(incident_id)

    return JsonResponse(body, status=response_status)


def mark_incident(request: Any, incident: Any) -> None:
    """Record on the Django request (and the DRF wrapper) that an incident exists."""
    targets = [request]
    django_request = unwrap_request(request)
    if django_request is not request:
        targets.append(django_request)
    for target in targets:
        try:
            setattr(target, INCIDENT_FLAG, True)
            setattr(target, INCIDENT_ATTR, incident)
        except Exception:  # noqa: BLE001
            pass


def incident_already_captured(request: Any) -> bool:
    return bool(
        getattr(request, INCIDENT_FLAG, False)
        or getattr(unwrap_request(request), INCIDENT_FLAG, False)
    )


def is_client_error(exc: BaseException) -> bool:
    """Exceptions Django itself turns into 4xx responses (404, 403, 400)."""
    from django.core.exceptions import BadRequest, PermissionDenied, SuspiciousOperation
    from django.http import Http404

    return isinstance(exc, (Http404, PermissionDenied, SuspiciousOperation, BadRequest))


def exception_is_ignored(exception_class: str | None) -> bool:
    if not exception_class:
        return False
    return any(exception_class.startswith(prefix) for prefix in get_conf().IGNORE_EXCEPTIONS)


def _should_capture(
    request: Any,
    exception_class: str | None = None,
    http_status: int | None = None,
) -> bool:
    """Apply ENABLED, IGNORE_PATHS, IGNORE_EXCEPTIONS, status rules and sampling."""
    config = get_conf()
    if not config.ENABLED:
        return False
    path = getattr(unwrap_request(request), "path", "") or ""
    if any(p.search(path) for p in config._compiled_ignore_paths):
        return False
    if exception_is_ignored(exception_class):
        return False
    if http_status is not None and not should_capture_status_code(http_status):
        return False
    if config.SAMPLE_RATE < 1.0 and random.random() >= config.SAMPLE_RATE:
        return False
    return True


def _fallback_incident(request_id: uuid.UUID) -> SimpleNamespace:
    # Not in the database, but still a value support can grep the fallback file for.
    return SimpleNamespace(
        incident_id=f"INCIDENT-UNSAVED-{uuid.uuid4().hex[:8].upper()}",
        request_id=request_id,
        pk=None,
    )


def safe_persist_incident(
    meta: dict,
    http_status: int,
    exception_class: str | None,
    exception_message: str | None,
    stacktrace: str | None,
    dedup_hash: str,
) -> Any:
    """Create or increment an incident; on database failure write the fallback file."""
    config = get_conf()
    from django_blackbox.payload import clean_text

    request_id_str = meta.get("request_id") or new_request_id()
    try:
        request_id = uuid.UUID(str(request_id_str))
    except (ValueError, TypeError):
        request_id = uuid.uuid4()

    if not stacktrace and exception_message and "Traceback" in exception_message:
        stacktrace = exception_message

    defaults = {
        "request_id": request_id,
        "status": Incident.Status.OPEN,
        "http_status": http_status,
        "method": (meta.get("method") or "GET")[:10],
        "path": clean_text(meta.get("path", "")),
        "query_string": clean_text(meta.get("query_string", "")),
        "user_id": meta.get("user_id"),
        "session_key": meta.get("session_key"),
        "ip_address": meta.get("ip_address"),
        "user_agent": clean_text(meta.get("user_agent")),
        "headers": meta.get("headers", {}),
        "body_preview": clean_text(meta.get("body_preview")),
        "content_type": meta.get("content_type"),
        "exception_class": exception_class,
        "exception_message": clean_text(exception_message),
        "stacktrace": clean_text(stacktrace),
        "dedup_hash": dedup_hash,
        "occurrence_count": 1,
    }

    manager = Incident.objects.db_manager(config.DATABASE_ALIAS)
    try:
        for attempt in range(_MAX_CREATE_ATTEMPTS):
            try:
                incident, _created = manager.create_or_increment(
                    signature=dedup_hash,
                    defaults=defaults,
                    window_seconds=config.DEDUP_WINDOW_SECONDS,
                )
                return incident
            except IntegrityError as exc:
                # Another worker took the same INCIDENT-<n>; try the next one.
                if "incident_id" in str(exc) and attempt < _MAX_CREATE_ATTEMPTS - 1:
                    continue
                raise
    except Exception as exc:  # noqa: BLE001 - capture must never fail the request
        incident = _fallback_incident(request_id)
        logger.error("Failed to persist incident to database: %s", exc)
        safe_log_to_file({
            "request_id": str(request_id),
            "incident_id": incident.incident_id,
            "method": meta.get("method"),
            "path": meta.get("path"),
            "http_status": http_status,
            "exception_class": exception_class,
            "exception_message": exception_message,
            "persist_error": str(exc),
        })
        return incident
    return _fallback_incident(request_id)


def _format_stacktrace(exc: BaseException) -> str:
    return "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))


def capture_exception(request: Any, exc: BaseException, http_status: int = 500) -> Any:
    """Create (or count) an incident for ``exc``. Returns the incident."""
    config = get_conf()
    exception_class = f"{exc.__class__.__module__}.{exc.__class__.__name__}"
    meta = collect_request_meta(request)
    exception_message = str(exc)
    stacktrace = _format_stacktrace(exc) if config.CAPTURE_STACKTRACE else None
    signature = compute_signature(exception_class, meta["path"], exception_message)
    incident = safe_persist_incident(
        meta=meta,
        http_status=http_status,
        exception_class=exception_class,
        exception_message=exception_message,
        stacktrace=stacktrace,
        dedup_hash=signature,
    )
    mark_incident(request, incident)
    return incident


def decorate_response(response: Any, request_id: str | None, incident: Any) -> Any:
    config = get_conf()
    if config.ADD_REQUEST_ID_HEADER and request_id:
        response["X-Request-ID"] = request_id
    if config.ADD_INCIDENT_ID_HEADER and incident is not None:
        response["X-Incident-ID"] = incident.incident_id
    return response


def log_exception_and_build_response(request: Any, exc: Exception) -> JsonResponse | None:
    """Capture an exception raised by a view and maybe build a JSON response."""
    config = get_conf()
    if is_client_error(exc):
        return None
    exception_class = f"{exc.__class__.__module__}.{exc.__class__.__name__}"
    if not _should_capture(request, exception_class=exception_class):
        return None

    incident = capture_exception(request, exc)
    logger.error(
        "Unhandled exception in %s (incident %s)",
        getattr(unwrap_request(request), "path", ""),
        incident.incident_id,
        exc_info=(type(exc), exc, exc.__traceback__),
    )
    request_id = getattr(unwrap_request(request), "django_blackbox_request_id", None)

    if not config.RETURN_400_INSTEAD_OF_500:
        if not config.EXPOSE_JSON_ERROR_BODY:
            return None
        accept = unwrap_request(request).META.get("HTTP_ACCEPT", "")
        if "application/json" not in accept.lower():
            return None

    resp = _json_500(config.GENERIC_ERROR_MESSAGE, incident.incident_id, status=500)
    return decorate_response(resp, request_id, incident)


def _message_from_response(response: Any, config) -> tuple[str | None, str | None]:
    """(message, stacktrace) carried by an error response, if any."""
    stacktrace = getattr(response, STACKTRACE_ATTR, None)
    message = None
    data = getattr(response, "data", None)
    if not isinstance(data, dict):
        try:
            data = json.loads(response.content.decode("utf-8"))
        except Exception:  # noqa: BLE001
            data = None
    if isinstance(data, dict):
        for key in ("detail", "error", "error_message", "message"):
            value = data.get(key)
            if value and str(value) != config.GENERIC_ERROR_MESSAGE:
                message = str(value)
                break
        # Responses built with the pre-0.2 helpers carried the stacktrace in the body.
        if not stacktrace and isinstance(data.get("stacktrace"), str):
            stacktrace = data["stacktrace"]
    elif not getattr(response, "streaming", False):
        try:
            text = response.content.decode("utf-8", errors="ignore")
            if text and len(text) < 1000:
                message = text
        except Exception:  # noqa: BLE001
            pass
    return message, stacktrace


def log_5xx_response_and_decorate(request: Any, response: Any) -> Any:
    """Capture an error response returned by a view and add incident headers."""
    config = get_conf()
    if not config.ENABLED or incident_already_captured(request):
        return response

    status_code = getattr(response, "status_code", 200)
    exc_info = getattr(unwrap_request(request), "_django_blackbox_exception_info", None)
    raised_class = None
    if exc_info and exc_info[0] is not None:
        raised_class = f"{exc_info[0].__module__}.{exc_info[0].__name__}"
    if not _should_capture(request, exception_class=raised_class, http_status=status_code):
        return response

    request_id = getattr(unwrap_request(request), "django_blackbox_request_id", None)
    if not config.CAPTURE_RESPONSE_5XX:
        return decorate_response(response, request_id, None)

    meta = collect_request_meta(request)
    exception_class = None
    stacktrace = None
    exception_message = f"HTTP {status_code}"

    if exc_info and exc_info[0] is not None:
        exc_type, exc_value, exc_tb = exc_info
        exception_class = f"{exc_type.__module__}.{exc_type.__name__}"
        exception_message = str(exc_value) if exc_value else exception_message
        if exc_tb is not None:
            stacktrace = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
    else:
        message, response_stack = _message_from_response(response, config)
        if message:
            exception_message = message
        stacktrace = response_stack

    signature = compute_signature(exception_class, meta["path"], exception_message)
    incident = safe_persist_incident(
        meta=meta,
        http_status=status_code,
        exception_class=exception_class,
        exception_message=exception_message,
        stacktrace=stacktrace,
        dedup_hash=signature,
    )
    mark_incident(request, incident)

    if config.RETURN_400_INSTEAD_OF_500 and status_code >= 500:
        resp = _json_500(config.GENERIC_ERROR_MESSAGE, incident.incident_id, status=500)
        return decorate_response(resp, meta["request_id"], incident)
    return decorate_response(response, meta["request_id"], incident)
