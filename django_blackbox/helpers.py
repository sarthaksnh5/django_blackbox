"""
Helpers for views that catch an exception and still return a 500 response.

The stacktrace is attached to the response object for django-blackbox to
store. It is never put in the response body, so clients do not see it.
"""
from __future__ import annotations

import traceback
from typing import Any

from django_blackbox.constants import STACKTRACE_ATTR


def _format(exception: BaseException) -> str:
    return "".join(traceback.format_exception(type(exception), exception, exception.__traceback__))


def add_stacktrace_to_response(response: Any, exception: BaseException) -> Any:
    """
    Attach ``exception``'s stacktrace to ``response`` for incident capture.

    Usage::

        try:
            ...
        except Exception as e:
            response = Response({"detail": "Report generation failed."}, status=500)
            return add_stacktrace_to_response(response, e)
    """
    setattr(response, STACKTRACE_ATTR, _format(exception))
    return response


def create_error_response(message: str, exception: BaseException, status: int = 500) -> Any:
    """
    A DRF 500 response with ``message`` as its detail; the stacktrace is kept
    for the incident and not sent to the client.

    Keep ``message`` generic: do not put ``str(exception)`` in it, because
    internal error text then reaches the client.
    """
    from rest_framework.response import Response

    response = Response({"detail": message}, status=status)
    return add_stacktrace_to_response(response, exception)
