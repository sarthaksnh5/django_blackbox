"""
One redaction engine for everything blackbox stores: headers, query strings,
request and response bodies, and model snapshots.

A key is sensitive when the whole key, or any word in it, is in the configured
field list. Words are split on separators and camelCase, so with "token" in the
list, ``refresh_token``, ``refreshToken`` and ``X-Refresh-Token`` all match,
while ``footprint`` does not.
"""
from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode

from django_blackbox.conf import get_conf

# JSON Web Tokens are masked wherever they appear, whatever the key is
# called ("access", "refresh", "jwt" ...).
_JWT = re.compile(r"eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}")
_WORD_SPLIT = re.compile(r"[^0-9a-zA-Z]+")
_CAMEL_SPLIT = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")

# "key": "value" pairs in JSON-ish text that could not be parsed (for example
# because it was truncated). Only string values are masked here.
_JSON_PAIR = re.compile(r'("(?P<key>[^"\\]{1,100})"\s*:\s*)"(?:[^"\\]|\\.)*"')
# key=value pairs in form or query text.
_FORM_PAIR = re.compile(r"(?P<prefix>(?:^|[&;?])(?P<key>[^=&;]{1,100})=)[^&;]*")


def _words(key: str) -> list[str]:
    parts = []
    for chunk in _WORD_SPLIT.split(key):
        if chunk:
            parts.extend(p.lower() for p in _CAMEL_SPLIT.split(chunk) if p)
    return parts


def is_sensitive_key(key: Any, fields: frozenset | None = None) -> bool:
    """Return True when ``key`` names a value that must not be stored."""
    if not isinstance(key, str):
        return False
    if fields is None:
        fields = get_conf()._redact_fields
    lowered = key.lower()
    if lowered in fields:
        return True
    words = _words(key)
    if any(w in fields for w in words):
        return True
    # "access_token" style entries with separators: match the joined words.
    joined = "_".join(words)
    return joined in fields


def _enabled() -> bool:
    return get_conf().REDACT_SENSITIVE_DATA


def redact_value(value: Any, mask: str | None = None) -> Any:
    """Recursively mask sensitive keys in dicts and lists."""
    if not _enabled():
        return value
    conf = get_conf()
    mask = conf.REDACT_MASK if mask is None else mask
    return _redact(value, conf._redact_fields, mask)


def _redact(value: Any, fields: frozenset, mask: str) -> Any:
    if isinstance(value, dict):
        return {
            k: (mask if is_sensitive_key(k, fields) else _redact(v, fields, mask))
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact(v, fields, mask) for v in value]
    if isinstance(value, str) and "eyJ" in value:
        return _JWT.sub(mask, value)
    return value


def redact_headers(headers: dict) -> dict:
    """Mask sensitive headers by name and by the words in their name."""
    if not _enabled():
        return dict(headers)
    conf = get_conf()
    out = {}
    for key, value in headers.items():
        lowered = str(key).lower()
        if lowered in conf._redact_headers or is_sensitive_key(lowered, conf._redact_fields):
            out[key] = conf.REDACT_MASK
        elif isinstance(value, str) and "eyJ" in value:
            out[key] = _JWT.sub(conf.REDACT_MASK, value)
        else:
            out[key] = value
    return out


def redact_query_string(query_string: str) -> str:
    """Mask sensitive parameters in a raw query string."""
    if not query_string or not _enabled():
        return query_string or ""
    conf = get_conf()
    try:
        pairs = parse_qsl(query_string, keep_blank_values=True)
    except ValueError:
        return redact_text(query_string)
    return urlencode(
        [(k, conf.REDACT_MASK if is_sensitive_key(k, conf._redact_fields) else v) for k, v in pairs]
    )


def redact_text(text: str) -> str:
    """Best-effort masking for text that is not parseable JSON or form data."""
    if not text or not _enabled():
        return text
    conf = get_conf()
    fields = conf._redact_fields
    mask = conf.REDACT_MASK
    mask_json = json.dumps(mask)

    def _json_sub(m: re.Match) -> str:
        if is_sensitive_key(m.group("key"), fields):
            return f"{m.group(1)}{mask_json}"
        return m.group(0)

    def _form_sub(m: re.Match) -> str:
        if is_sensitive_key(m.group("key"), fields):
            return f"{m.group('prefix')}{mask}"
        return m.group(0)

    text = _JSON_PAIR.sub(_json_sub, text)
    text = _FORM_PAIR.sub(_form_sub, text)
    return _JWT.sub(mask, text)


def redact_body_text(text: str, content_type: str | None) -> str:
    """Redact a body given as text, using its content type to parse it."""
    if not text or not _enabled():
        return text
    ct = (content_type or "").lower()
    if "json" in ct:
        try:
            return json.dumps(redact_value(json.loads(text)), ensure_ascii=False, default=str)
        except (ValueError, TypeError):
            return redact_text(text)
    if "x-www-form-urlencoded" in ct:
        return redact_query_string(text)
    return redact_text(text)
