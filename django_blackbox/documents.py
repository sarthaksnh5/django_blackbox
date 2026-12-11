"""
Document logging: files uploaded in form requests and files returned as
responses.

With ``DOCUMENT_STORE = False`` (the default) the activity row only describes
each file (name, content type, size). With ``DOCUMENT_STORE = True`` each file
is also saved to ``DOCUMENT_STORAGE`` and gets a RequestDocument row. A view
can override the setting with a ``blackbox_store_documents`` attribute (on a
function view, a class-based view, or a DRF viewset).

Stored files are removed when their RequestDocument row is deleted, which
also happens when the parent RequestActivity row is deleted.
"""
from __future__ import annotations

import hashlib
import logging
import posixpath
import uuid
from typing import Any

from django.core.exceptions import ImproperlyConfigured
from django.core.files.base import ContentFile, File
from django.db import transaction
from django.utils import timezone
from django.utils.module_loading import import_string

from django_blackbox.conf import get_conf
from django_blackbox.payload import (
    base_content_type,
    clean_text,
    describe_file,
    is_textual_content_type,
    request_files,
    unwrap_request,
)

logger = logging.getLogger(__name__)

_CHUNK = 64 * 1024


# --------------------------------------------------------------------------
# Storage
# --------------------------------------------------------------------------

def get_document_storage():
    """The storage backend for stored documents.

    DOCUMENT_STORAGE may be None (the project's default storage), an alias
    from settings.STORAGES, or a dict shaped like a STORAGES entry:
    ``{"BACKEND": "dotted.path.Storage", "OPTIONS": {...}}``.
    """
    from django.core.files.storage import storages

    spec = get_conf().DOCUMENT_STORAGE
    if spec is None:
        return storages["default"]
    if isinstance(spec, str):
        return storages[spec]
    if isinstance(spec, dict):
        backend = spec.get("BACKEND")
        if not backend:
            raise ImproperlyConfigured("DJANGO_BLACKBOX['DOCUMENT_STORAGE'] needs a 'BACKEND'.")
        return import_string(backend)(**(spec.get("OPTIONS") or {}))
    raise ImproperlyConfigured(
        "DJANGO_BLACKBOX['DOCUMENT_STORAGE'] must be None, a STORAGES alias or a dict."
    )


def build_storage_key(file_name: str) -> str:
    """A collision-free key. The client's file name only contributes its extension."""
    prefix = timezone.now().strftime(get_conf().DOCUMENT_UPLOAD_TO)
    ext = posixpath.splitext(file_name or "")[1].lower()
    if not ext[1:].isalnum() or len(ext) > 10:
        ext = ""
    return posixpath.join(prefix, f"{uuid.uuid4().hex}{ext}")


# --------------------------------------------------------------------------
# Deciding what is a document
# --------------------------------------------------------------------------

def _view_override(request: Any) -> bool | None:
    match = getattr(unwrap_request(request), "resolver_match", None)
    if match is None:
        return None
    func = match.func
    for candidate in (getattr(func, "cls", None), getattr(func, "view_class", None), func):
        if candidate is not None and hasattr(candidate, "blackbox_store_documents"):
            return bool(candidate.blackbox_store_documents)
    return None


def should_store_documents(request: Any) -> bool:
    override = _view_override(request)
    if override is not None:
        return override
    return get_conf().DOCUMENT_STORE


def _response_file_name(response: Any) -> str:
    disposition = response.get("Content-Disposition", "") if hasattr(response, "get") else ""
    for part in disposition.split(";"):
        part = part.strip()
        if part.lower().startswith("filename*="):
            value = part.split("=", 1)[1]
            return clean_text(value.split("''", 1)[-1].strip('"'))[:255]
        if part.lower().startswith("filename="):
            return clean_text(part.split("=", 1)[1].strip('"'))[:255]
    return ""


def describe_response_document(response: Any) -> dict | None:
    """Metadata for a response that is a document, or None for API/HTML output.

    A response is a document when it says it is an attachment, or when its
    content type is not textual (images, PDF, spreadsheets, archives).
    """
    if response is None or not hasattr(response, "get"):
        return None
    content_type = response.get("Content-Type", "")
    disposition = (response.get("Content-Disposition", "") or "").lower()
    if "attachment" not in disposition and is_textual_content_type(content_type):
        return None
    streaming = bool(getattr(response, "streaming", False))
    size = None
    if not streaming:
        try:
            size = len(response.content)
        except Exception:  # noqa: BLE001
            size = None
    elif response.get("Content-Length"):
        try:
            size = int(response["Content-Length"])
        except (TypeError, ValueError):
            size = None
    return {
        "name": _response_file_name(response),
        "content_type": base_content_type(content_type),
        "size": size,
        "streaming": streaming,
    }


def describe_request_documents(request: Any) -> list[dict]:
    return [describe_file(name, f) for name, f in request_files(request)]


# --------------------------------------------------------------------------
# Saving
# --------------------------------------------------------------------------

def _hash_file(fileobj: Any) -> str:
    digest = hashlib.sha256()
    if hasattr(fileobj, "seek"):
        fileobj.seek(0)
    if hasattr(fileobj, "chunks"):
        for chunk in fileobj.chunks(_CHUNK):
            digest.update(chunk)
    else:
        for chunk in iter(lambda: fileobj.read(_CHUNK), b""):
            digest.update(chunk)
    if hasattr(fileobj, "seek"):
        fileobj.seek(0)
    return digest.hexdigest()


def _store(document: dict, content: Any, storage) -> None:
    """Hash ``content`` and save it, filling ``document`` in place."""
    conf = get_conf()
    size = document.get("size")
    if size is not None and size > conf.DOCUMENT_MAX_BYTES:
        document["error"] = f"Not stored: {size} bytes exceeds DOCUMENT_MAX_BYTES ({conf.DOCUMENT_MAX_BYTES})."
        return
    try:
        document["sha256"] = _hash_file(content)
        key = build_storage_key(document.get("file_name", ""))
        document["storage_key"] = storage.save(key, content)
        document["stored"] = True
    except Exception as exc:  # noqa: BLE001 - a storage outage must not fail the request
        logger.warning("django-blackbox could not store a document: %s", exc)
        document["stored"] = False
        document["error"] = f"Not stored: {exc.__class__.__name__}: {exc}"[:1000]


def capture_documents(request: Any, response: Any, activity: Any, alias: str) -> None:
    """Save request and response documents for ``activity`` when storing is on."""
    from django_blackbox.models import RequestDocument

    if not should_store_documents(request):
        return

    storage = get_document_storage()
    rows: list[dict] = []

    for field_name, uploaded in request_files(request):
        meta = describe_file(field_name, uploaded)
        doc = {
            "direction": RequestDocument.Direction.REQUEST,
            "field_name": clean_text(field_name)[:255],
            "file_name": meta["name"][:255],
            "content_type": (meta["content_type"] or "")[:255],
            "size": meta["size"],
        }
        if getattr(uploaded, "closed", False):
            doc["error"] = "Not stored: the uploaded file was closed by the view."
        else:
            wrapped = uploaded if hasattr(uploaded, "chunks") else File(uploaded)
            _store(doc, wrapped, storage)
        rows.append(doc)

    response_meta = describe_response_document(response)
    if response_meta is not None:
        doc = {
            "direction": RequestDocument.Direction.RESPONSE,
            "file_name": response_meta["name"],
            "content_type": response_meta["content_type"][:255],
            "size": response_meta["size"],
        }
        if response_meta["streaming"]:
            doc["error"] = "Not stored: streaming responses are described, not copied."
        else:
            _store(doc, ContentFile(response.content, name=response_meta["name"] or "response"), storage)
        rows.append(doc)

    for doc in rows:
        try:
            RequestDocument.objects.using(alias).create(activity=activity, **doc)
        except Exception as exc:  # noqa: BLE001
            logger.error("django-blackbox could not save a RequestDocument row: %s", exc)
            if doc.get("storage_key"):
                _delete_file(doc["storage_key"])


# --------------------------------------------------------------------------
# Deleting
# --------------------------------------------------------------------------

def _delete_file(key: str) -> None:
    try:
        get_document_storage().delete(key)
    except Exception as exc:  # noqa: BLE001
        logger.warning("django-blackbox could not delete stored document %s: %s", key, exc)


def delete_stored_file(sender, instance, using=None, **kwargs) -> None:
    """post_delete receiver: remove the file once the deletion commits."""
    key = instance.storage_key
    if not key:
        return
    transaction.on_commit(lambda: _delete_file(key), using=using)


# --------------------------------------------------------------------------
# Access
# --------------------------------------------------------------------------

def default_document_access(user) -> bool:
    """Active users holding ``django_blackbox.download_requestdocument``.

    Superusers hold every permission, so by default only superusers pass.
    """
    return bool(
        user is not None
        and getattr(user, "is_active", False)
        and user.has_perm("django_blackbox.download_requestdocument")
    )


def can_download_documents(user) -> bool:
    path = get_conf().DOCUMENT_ACCESS_CALLABLE
    if not path:
        return default_document_access(user)
    try:
        return bool(import_string(path)(user))
    except Exception as exc:  # noqa: BLE001
        logger.error("DOCUMENT_ACCESS_CALLABLE failed: %s", exc)
        return False
