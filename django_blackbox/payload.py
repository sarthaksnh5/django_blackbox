"""
Turning request and response bodies into safe, bounded text for storage.

Rules shared by incidents and activity rows:

* Binary content is never stored as text. It is described instead
  (content type, size, file names), because Postgres rejects NUL bytes and
  the bytes are useless in a text column anyway.
* Everything is redacted before it is truncated.
* NUL characters are removed from whatever text remains.
"""
from __future__ import annotations

import json
from typing import Any

from django.http import QueryDict
from django.http.request import RawPostDataException

from django_blackbox.redaction import redact_body_text, redact_text, redact_value

TEXT_CONTENT_TYPES = (
    "application/json",
    "application/x-www-form-urlencoded",
    "application/xml",
    "application/javascript",
    "application/graphql",
)


def unwrap_request(request: Any) -> Any:
    """Return the Django HttpRequest behind a DRF Request (or the request itself)."""
    return getattr(request, "_request", request)


def base_content_type(content_type: str | None) -> str:
    return (content_type or "").split(";")[0].strip().lower()


def is_textual_content_type(content_type: str | None) -> bool:
    ct = base_content_type(content_type)
    if not ct:
        return True
    if ct.startswith("text/"):
        return True
    if ct.endswith("+json") or ct.endswith("+xml"):
        return True
    return ct in TEXT_CONTENT_TYPES


def is_multipart(content_type: str | None) -> bool:
    return base_content_type(content_type).startswith("multipart/")


def clean_text(value: Any) -> Any:
    """Remove NUL characters, which Postgres text columns reject."""
    if isinstance(value, str) and "\x00" in value:
        return value.replace("\x00", "")
    return value


def clean_json(value: Any) -> Any:
    """Recursively remove NUL characters from strings in JSON-like data."""
    if isinstance(value, str):
        return clean_text(value)
    if isinstance(value, dict):
        return {clean_text(k) if isinstance(k, str) else k: clean_json(v) for k, v in value.items()}
    if isinstance(value, list):
        return [clean_json(v) for v in value]
    return value


def truncate_text(text: str, max_bytes: int) -> str:
    data = text.encode("utf-8")
    if len(data) <= max_bytes:
        return text
    return data[:max_bytes].decode("utf-8", errors="ignore") + "..."


def _querydict_to_dict(qd: QueryDict) -> dict:
    return {k: (qd.getlist(k) if len(qd.getlist(k)) > 1 else qd.get(k)) for k in qd.keys()}


def describe_file(field_name: str, uploaded: Any) -> dict:
    return {
        "field": field_name,
        "name": clean_text(getattr(uploaded, "name", "") or ""),
        "content_type": getattr(uploaded, "content_type", "") or "",
        "size": getattr(uploaded, "size", None),
    }


def request_files(request: Any) -> list[tuple[str, Any]]:
    """(field name, UploadedFile) pairs already parsed for this request.

    Only looks at files that were parsed; never forces a parse of an unread
    stream outside a multipart request.
    """
    django_request = unwrap_request(request)
    if not is_multipart(django_request.META.get("CONTENT_TYPE")):
        return []
    try:
        files = django_request.FILES
    except Exception:
        return []
    pairs = []
    for field_name in files.keys():
        for uploaded in files.getlist(field_name):
            pairs.append((field_name, uploaded))
    return pairs


def _raw_body(request: Any) -> bytes | None:
    django_request = unwrap_request(request)
    cached = getattr(django_request, "_django_blackbox_raw_body", None)
    if isinstance(cached, bytes):
        return cached
    try:
        body = django_request.body
    except (RawPostDataException, Exception):
        return None
    return body if isinstance(body, bytes) else None


def _parsed_body(request: Any) -> Any:
    """Body as Python data when it can be obtained without side effects."""
    django_request = unwrap_request(request)
    content_type = django_request.META.get("CONTENT_TYPE", "")
    ct = base_content_type(content_type)

    if is_multipart(ct) or ct == "application/x-www-form-urlencoded":
        try:
            post = django_request.POST
        except Exception:
            post = None
        data: dict = _querydict_to_dict(post) if isinstance(post, QueryDict) else {}
        files = [describe_file(name, f) for name, f in request_files(django_request)]
        if files:
            data = dict(data)
            data["__files__"] = files
        return data or None

    raw = _raw_body(django_request)
    if not raw:
        return None
    if not is_textual_content_type(ct):
        return {"__binary__": {"content_type": ct, "size": len(raw)}}
    text = raw.decode("utf-8", errors="replace")
    if "json" in ct:
        try:
            return json.loads(text)
        except ValueError:
            return text
    return text


def build_activity_request_body(request: Any, max_bytes: int) -> str:
    """JSON text with redacted query parameters and body for an activity row."""
    django_request = unwrap_request(request)
    payload: dict = {}

    try:
        query = _querydict_to_dict(django_request.GET) if django_request.GET else {}
    except Exception:
        query = {}
    if query:
        payload["query"] = redact_value(query)

    method = (django_request.method or "").upper()
    if method in ("POST", "PUT", "PATCH", "DELETE"):
        body = _parsed_body(django_request)
        if isinstance(body, str):
            payload["raw"] = redact_text(body)
        elif body is not None:
            payload["body"] = redact_value(body)

    if not payload:
        return ""
    text = json.dumps(payload, default=str, separators=(",", ":"), ensure_ascii=False)
    return clean_text(truncate_text(text, max_bytes))


def build_incident_body_preview(request: Any, max_bytes: int, content_types: list) -> str | None:
    """Redacted body text for an incident, in the shape it was sent."""
    django_request = unwrap_request(request)
    content_type = django_request.META.get("CONTENT_TYPE", "")
    ct = base_content_type(content_type)
    if ct not in {base_content_type(c) for c in content_types}:
        return None

    if is_multipart(ct):
        body = _parsed_body(django_request)
        if body is None:
            return None
        text = json.dumps(redact_value(body), default=str, ensure_ascii=False)
    else:
        raw = _raw_body(django_request)
        if not raw:
            return None
        if not is_textual_content_type(ct):
            return f"[Binary content: {len(raw)} bytes]"
        text = redact_body_text(raw.decode("utf-8", errors="replace"), ct)
    return clean_text(truncate_text(text, max_bytes))


def build_response_body(response: Any, max_bytes: int, document: dict | None = None) -> str:
    """Redacted, bounded response body text for an activity row."""
    if response is None:
        return ""
    if document is not None:
        return json.dumps({"__document__": document}, default=str, ensure_ascii=False)
    if getattr(response, "streaming", False):
        return json.dumps(
            {"__streaming__": {"content_type": base_content_type(response.get("Content-Type"))}}
        )
    try:
        content = response.content
    except Exception:
        return ""
    if not isinstance(content, bytes) or not content:
        return ""
    content_type = response.get("Content-Type", "") if hasattr(response, "get") else ""
    if not is_textual_content_type(content_type):
        return json.dumps(
            {"__binary__": {"content_type": base_content_type(content_type), "size": len(content)}}
        )

    # Parse and redact bodies up to a sane size; regex-redact a prefix of
    # anything larger rather than parsing megabytes of JSON per request.
    limit = max(max_bytes * 64, 256 * 1024)
    if len(content) <= limit:
        text = redact_body_text(content.decode("utf-8", errors="replace"), content_type)
    else:
        text = redact_text(content[: max_bytes * 4].decode("utf-8", errors="ignore"))
    return clean_text(truncate_text(text, max_bytes))
