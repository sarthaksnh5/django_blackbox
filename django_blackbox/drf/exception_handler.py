"""
Django REST Framework exception handler integration.

Set ``REST_FRAMEWORK["EXCEPTION_HANDLER"]`` to
``"django_blackbox.drf.exception_handler.incident_exception_handler"``.
"""
from __future__ import annotations

import logging

from rest_framework.views import exception_handler as drf_exception_handler
from rest_framework.views import set_rollback

from django_blackbox.conf import get_conf
from django_blackbox.services import (
    _json_500,
    _should_capture,
    capture_exception,
    decorate_response,
    incident_already_captured,
    mark_incident,
)

logger = logging.getLogger(__name__)


def _exception_class(exc) -> str:
    return f"{exc.__class__.__module__}.{exc.__class__.__name__}"


def incident_exception_handler(exc, context):
    """
    DRF exception handler that creates incidents for server errors.

    * 4xx responses from DRF's default handler are returned unchanged.
    * 5xx responses from DRF's default handler (for example ServerIncident)
      get an incident and X-Incident-ID / X-Request-ID headers.
    * Unhandled exceptions get an incident, the database transaction is
      marked for rollback, and a generic JSON 500 is returned.
    """
    config = get_conf()
    request = context.get("request")
    response = drf_exception_handler(exc, context)

    if response is not None:
        if response.status_code < 500 or request is None:
            return response
        if incident_already_captured(request) or not _should_capture(
            request, exception_class=_exception_class(exc), http_status=response.status_code
        ):
            return response
        try:
            incident = capture_exception(request, exc, http_status=response.status_code)
        except Exception:  # noqa: BLE001 - never replace the original error
            logger.exception("django-blackbox failed to capture a DRF 5xx")
            return response
        request_id = getattr(request, "django_blackbox_request_id", None)
        if config.RETURN_400_INSTEAD_OF_500:
            return decorate_response(
                _json_500(config.GENERIC_ERROR_MESSAGE, incident.incident_id, status=500),
                request_id,
                incident,
            )
        return decorate_response(response, request_id, incident)

    # DRF did not handle it: an unexpected exception.
    if request is None or not config.CAPTURE_EXCEPTIONS:
        return None
    if not _should_capture(request, exception_class=_exception_class(exc)):
        return None

    try:
        incident = capture_exception(request, exc, http_status=500)
    except Exception:  # noqa: BLE001
        logger.exception("django-blackbox failed to capture an unhandled exception")
        mark_incident(request, None)
        return None

    # Turning the exception into a response must not commit the view's
    # partial writes when ATOMIC_REQUESTS is on.
    set_rollback()
    logger.error(
        "Unhandled exception in %s (incident %s)",
        getattr(request, "path", ""),
        incident.incident_id,
        exc_info=(type(exc), exc, exc.__traceback__),
    )
    request_id = getattr(request, "django_blackbox_request_id", None)
    return decorate_response(
        _json_500(config.GENERIC_ERROR_MESSAGE, incident.incident_id, status=500),
        request_id,
        incident,
    )
