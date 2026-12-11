"""
Context variable management for per-request request IDs.

Each request gets a UUID exposed in the X-Request-ID header. An incoming
X-Request-ID is reused only when it is a valid UUID, so a client cannot inject
arbitrary text into logs or response headers.
"""
from __future__ import annotations

import uuid
from contextvars import ContextVar, Token
from typing import Any

_request_id: ContextVar[Any] = ContextVar("django_blackbox_request_id", default=None)


def get_request_id() -> str | None:
    """The current request ID, or None outside a request."""
    return _request_id.get()


def set_request_id(value: str | None) -> Token:
    """Set the current request ID and return a token for ``reset_request_id``."""
    return _request_id.set(value)


def reset_request_id(token: Token) -> None:
    _request_id.reset(token)


def new_request_id() -> str:
    """A new UUID4 request ID."""
    return str(uuid.uuid4())


def normalize_request_id(value: str | None) -> str | None:
    """Return ``value`` as a canonical UUID string, or None when it is not one."""
    if not value or len(value) > 64:
        return None
    try:
        return str(uuid.UUID(value.strip()))
    except (ValueError, AttributeError, TypeError):
        return None
