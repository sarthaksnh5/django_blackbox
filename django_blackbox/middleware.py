"""
Middleware for request IDs, request activity logging, documents and 5xx
capture.

Recommended order, near the top of MIDDLEWARE (``manage.py check`` warns
when it is wrong)::

    "django_blackbox.middleware.BodyCaptureMiddleware",
    "django_blackbox.middleware.RequestIDMiddleware",
    "django_blackbox.middleware.ActivityLoggingMiddleware",
    "django_blackbox.middleware.Capture5xxMiddleware",

Any middleware that decrypts or rewrites request bodies must sit above
BodyCaptureMiddleware.
"""
from __future__ import annotations

import logging
import random
import sys
import time
import uuid
from typing import Any

from django.contrib.contenttypes.models import ContentType
from django.http.request import RawPostDataException
from django.utils.deprecation import MiddlewareMixin

from django_blackbox.conf import get_conf
from django_blackbox.payload import (
    base_content_type,
    build_activity_request_body,
    build_response_body,
    clean_text,
    is_multipart,
    is_textual_content_type,
)
from django_blackbox.redaction import redact_headers, redact_query_string
from django_blackbox.request_id import (
    get_request_id,
    new_request_id,
    normalize_request_id,
    reset_request_id,
    set_request_id,
)
from django_blackbox.services import (
    INCIDENT_ATTR,
    INCIDENT_FLAG,
    log_5xx_response_and_decorate,
    log_exception_and_build_response,
)
from django_blackbox.utils import (
    extract_ip_address,
    extract_user_agent,
    request_headers,
    safe_log_to_file,
    sanitize_for_json,
)

logger = logging.getLogger(__name__)

_MUTATING = ("POST", "PUT", "PATCH", "DELETE")


class BodyCaptureMiddleware(MiddlewareMixin):
    """
    Read and cache textual request bodies once, before DRF or CSRF consume the
    stream, so the activity log can record them.

    Multipart and binary bodies are left alone: Django streams uploads to
    temporary files, and the activity log reads uploads from ``request.FILES``
    instead of from memory.
    """

    def __call__(self, request):
        raw_body = None
        if request.method.upper() in _MUTATING:
            content_type = request.META.get("CONTENT_TYPE", "")
            if not is_multipart(content_type) and is_textual_content_type(content_type):
                try:
                    raw_body = request.body
                except RawPostDataException:
                    raw_body = None
                except Exception:  # noqa: BLE001 - e.g. RequestDataTooBig; Django reports it later
                    raw_body = None
        request._django_blackbox_raw_body = raw_body
        return self.get_response(request)


class RequestIDMiddleware(MiddlewareMixin):
    """Give every request an ID, expose it as X-Request-ID, and clear it afterwards."""

    def __call__(self, request):
        config = get_conf()
        request_id = None
        if config.TRUST_REQUEST_ID_HEADER:
            request_id = normalize_request_id(request.META.get("HTTP_X_REQUEST_ID"))
        request_id = request_id or new_request_id()

        token = set_request_id(request_id)
        request.django_blackbox_request_id = request_id
        try:
            response = self.get_response(request)
            if config.ADD_REQUEST_ID_HEADER:
                response["X-Request-ID"] = request_id
            return response
        finally:
            reset_request_id(token)


class Capture5xxMiddleware(MiddlewareMixin):
    """Create incidents for exceptions and captured error responses."""

    def process_exception(self, request, exception):
        config = get_conf()
        if not config.ENABLED or not config.CAPTURE_EXCEPTIONS:
            return None
        request._django_blackbox_exception_info = sys.exc_info()
        return log_exception_and_build_response(request, exception)

    def process_response(self, request, response):
        if getattr(request, INCIDENT_FLAG, False):
            return response
        if response.has_header("X-Incident-ID"):
            setattr(request, INCIDENT_FLAG, True)
            return response
        return log_5xx_response_and_decorate(request, response)


class ActivityLoggingMiddleware(MiddlewareMixin):
    """
    Record one RequestActivity row per request (2xx to 5xx), and the request's
    documents. Place it after RequestIDMiddleware and before
    Capture5xxMiddleware.
    """

    def __call__(self, request):
        from django_blackbox.activity_tracking import end_activity_context, start_activity_context

        config = get_conf()
        if (
            not config.ACTIVITY_LOG_ENABLED
            or any(p.search(request.path) for p in config._compiled_activity_ignore_paths)
            or (config.ACTIVITY_LOG_SAMPLE_RATE < 1.0 and random.random() >= config.ACTIVITY_LOG_SAMPLE_RATE)
        ):
            return self.get_response(request)

        token = start_activity_context()
        start_time = time.monotonic()
        request._activity_start_time = start_time
        response = None
        try:
            response = self.get_response(request)
            return response
        finally:
            try:
                self._log_activity(request, response, start_time)
            except Exception:  # noqa: BLE001 - logging must never break the response
                logger.exception("Failed to log request activity")
            finally:
                end_activity_context(token)

    # -- collection ------------------------------------------------------

    def _log_activity(self, request: Any, response: Any, start_time: float) -> None:
        from django_blackbox.activity_tracking import get_tracked_change_for
        from django_blackbox.documents import describe_response_document

        config = get_conf()
        response_time_ms = (time.monotonic() - start_time) * 1000
        request_id = getattr(request, "django_blackbox_request_id", None) or get_request_id() or ""
        http_status = getattr(response, "status_code", 500) if response is not None else 500

        query_string = redact_query_string(clean_text(request.META.get("QUERY_STRING", "")))
        full_path = clean_text(request.path) + (f"?{query_string}" if query_string else "")

        view_name, route_name = self._resolve_view_info(request)
        content_type, object_id = self._resolve_related_object(request)

        response_document = describe_response_document(response)
        request_body = build_activity_request_body(request, config.MAX_BODY_BYTES)
        response_body = ""
        if config.STORE_RESPONSE_BODY:
            response_body = build_response_body(
                response, config.MAX_RESPONSE_BODY_BYTES, document=response_document
            )

        user, is_authenticated = self._resolve_user(request)

        manual = getattr(request, "_activity_change_context", None) or {}
        tracked_before, tracked_after, tracked_diff = get_tracked_change_for(content_type, object_id)
        instance_before = manual.get("instance_before") or tracked_before
        instance_after = manual.get("instance_after") or tracked_after
        instance_diff = manual.get("instance_diff") or tracked_diff

        action = self._resolve_action(
            request.method,
            object_id,
            manual.get("action"),
            manual.get("custom_action", ""),
            instance_before,
        )

        activity = self._create_request_activity(
            config,
            method=request.method[:10],
            path=clean_text(request.path),
            full_path=full_path,
            http_status=http_status,
            response_time_ms=response_time_ms,
            view_name=view_name[:255],
            route_name=route_name[:255],
            request_id=str(request_id)[:64],
            incident=self._resolve_incident(request),
            user=user,
            is_authenticated=is_authenticated,
            ip_address=extract_ip_address(request),
            user_agent=extract_user_agent(request) or "",
            content_type=content_type,
            object_id=str(object_id)[:255],
            request_headers=request_headers(request),
            request_body=request_body,
            response_headers=self._collect_response_headers(response),
            response_body=response_body,
            action=str(action)[:64],
            instance_before=instance_before,
            instance_after=instance_after,
            instance_diff=instance_diff,
            custom_action=str(manual.get("custom_action", "") or "")[:128],
            custom_payload=manual.get("custom_payload", {}) or {},
        )

        if activity is not None:
            from django_blackbox.documents import capture_documents

            try:
                capture_documents(request, response, activity, config.DATABASE_ALIAS)
            except Exception:  # noqa: BLE001
                logger.exception("Failed to capture request documents")

    def _resolve_view_info(self, request: Any) -> tuple[str, str]:
        match = getattr(request, "resolver_match", None)
        if not match:
            return "", ""
        return (getattr(match, "view_name", "") or ""), (getattr(match, "url_name", "") or "")

    def _collect_response_headers(self, response: Any) -> dict:
        if response is None:
            return {}
        try:
            headers = {k: clean_text(str(v)) for k, v in response.items()}
        except Exception:  # noqa: BLE001
            return {}
        return redact_headers(headers)

    def _resolve_user(self, request: Any) -> tuple[Any, bool]:
        user = getattr(request, "user", None)
        if user is not None and getattr(user, "is_authenticated", False) and getattr(user, "pk", None):
            return user, True
        return None, False

    def _resolve_incident(self, request: Any) -> Any:
        if not getattr(request, INCIDENT_FLAG, False):
            return None
        incident = getattr(request, INCIDENT_ATTR, None)
        if incident is None or getattr(incident, "pk", None) is None:
            return None
        return incident

    def _resolve_related_object(self, request: Any) -> tuple[Any, str]:
        """(ContentType, object id) of the object a detail route addresses."""
        match = getattr(request, "resolver_match", None)
        if not match:
            return None, ""
        try:
            func = match.func
            view_class = getattr(func, "cls", None) or getattr(func, "view_class", None)
            model = None
            if view_class is not None:
                queryset = getattr(view_class, "queryset", None)
                model = getattr(queryset, "model", None) or getattr(view_class, "model", None)
                if model is None:
                    serializer_class = getattr(view_class, "serializer_class", None)
                    model = getattr(getattr(serializer_class, "Meta", None), "model", None)

            object_id = ""
            kwargs = match.kwargs or {}
            lookup = getattr(view_class, "lookup_url_kwarg", None) or getattr(view_class, "lookup_field", None)
            if lookup and lookup in kwargs:
                object_id = str(kwargs[lookup])
            else:
                for key in ("pk", "id", "object_id"):
                    if key in kwargs:
                        object_id = str(kwargs[key])
                        break

            content_type = ContentType.objects.get_for_model(model) if model is not None else None
            return content_type, object_id
        except Exception:  # noqa: BLE001
            logger.debug("Failed to resolve related object", exc_info=True)
            return None, ""

    @staticmethod
    def _resolve_action(method: str, object_id: str, explicit: Any, custom_action: str, instance_before: Any) -> str:
        if explicit:
            return explicit
        if custom_action:
            return "CUSTOM"
        method = (method or "").upper()
        if method == "GET":
            return "VIEW"
        if method == "POST":
            return "UPDATE" if (object_id or instance_before) else "CREATE"
        if method in ("PUT", "PATCH"):
            return "UPDATE"
        if method == "DELETE":
            return "DELETE"
        return method

    def _create_request_activity(self, config: Any, **fields: Any) -> Any:
        from django_blackbox.models import RequestActivity

        for key in ("instance_before", "instance_after", "instance_diff", "custom_payload"):
            fields[key] = sanitize_for_json(fields[key])
        try:
            return RequestActivity.objects.using(config.DATABASE_ALIAS).create(**fields)
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed to persist request activity to database: %s", exc)
            safe_log_to_file({
                "request_id": fields.get("request_id"),
                "method": fields.get("method"),
                "path": fields.get("path"),
                "http_status": fields.get("http_status"),
                "persist_error": str(exc),
            })
            return None
