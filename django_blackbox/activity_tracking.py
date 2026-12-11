"""
Automatic before/after snapshots of model instances changed during a request.

ActivityLoggingMiddleware opens a per-request context; signal receivers fill
it, and the middleware copies the entry for the request's object into the
RequestActivity row.

* "before" is read from the database (only the fields that are loaded on the
  instance), because a ``pre_save`` instance already holds the new values.
* Snapshots never touch deferred fields or many-to-many relations, so they
  cause no lazy loading.
* Values are redacted and UNTRACKED_FIELDS are left out.
* The context is closed when the request ends.
"""
from __future__ import annotations

import contextvars
import logging
from typing import Any

from django.contrib.contenttypes.models import ContentType
from django.db.models.signals import post_save, pre_delete, pre_save

from django_blackbox.conf import get_conf
from django_blackbox.redaction import redact_value

logger = logging.getLogger(__name__)

_activity_ctx_var: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "django_blackbox_activity_context",
    default=None,
)


def start_activity_context() -> contextvars.Token:
    """Open a fresh per-request context; pass the token to ``end_activity_context``."""
    return _activity_ctx_var.set({})


def end_activity_context(token: contextvars.Token) -> None:
    try:
        _activity_ctx_var.reset(token)
    except ValueError:
        # Token from another context (should not happen); just close ours.
        _activity_ctx_var.set(None)


def get_activity_context() -> dict | None:
    """The current context, or None outside a logged request."""
    return _activity_ctx_var.get()


def _model_label(model) -> str:
    return f"{model._meta.app_label}.{model._meta.object_name}".lower()


def _is_tracked(model) -> bool:
    conf = get_conf()
    if not conf.ACTIVITY_TRACK_MODEL_CHANGES:
        return False
    if model._meta.app_label == "django_blackbox":
        return False
    label = _model_label(model)
    if label in {m.lower() for m in conf.UNTRACKED_MODELS}:
        return False
    tracked = conf.TRACKED_MODELS
    return not tracked or label in {m.lower() for m in tracked}


def _instance_key(instance: Any) -> str:
    meta = instance._meta
    return f"{meta.app_label}.{meta.model_name}:{instance.pk}"


def _snapshot_fields(instance: Any) -> list:
    """Concrete, loaded, non-excluded fields of ``instance``."""
    deferred = instance.get_deferred_fields()
    untracked = {f.lower() for f in get_conf().UNTRACKED_FIELDS}
    return [
        f
        for f in instance._meta.concrete_fields
        if f.attname not in deferred and f.name.lower() not in untracked
    ]


def _instance_to_dict(instance: Any) -> dict:
    """JSON-safe, redacted snapshot of the loaded fields of ``instance``."""
    from django_blackbox.utils import sanitize_for_json

    if instance is None:
        return {}
    data = {}
    for f in _snapshot_fields(instance):
        try:
            data[f.name] = f.value_from_object(instance)
        except Exception:  # noqa: BLE001
            continue
    return redact_value(sanitize_for_json(data))


def _db_snapshot(instance: Any, using: str | None) -> dict:
    """The stored row for ``instance``, limited to the fields it has loaded."""
    from django_blackbox.utils import sanitize_for_json

    fields = _snapshot_fields(instance)
    if not fields:
        return {}
    row = (
        type(instance)._base_manager.using(using or "default")
        .filter(pk=instance.pk)
        .values(*[f.attname for f in fields])
        .first()
    )
    if row is None:
        return {}
    data = {f.name: row.get(f.attname) for f in fields}
    return redact_value(sanitize_for_json(data))


def _compute_diff(before: dict, after: dict) -> dict:
    diff = {}
    for key in set(before) | set(after):
        b, a = before.get(key), after.get(key)
        if b != a:
            diff[key] = {"before": b, "after": a}
    return diff


def get_tracked_change_for(content_type: ContentType | None, object_id: str) -> tuple[dict, dict, dict]:
    """(before, after, diff) recorded in this request for one object."""
    if not content_type or not object_id:
        return {}, {}, {}
    ctx = get_activity_context()
    if not ctx:
        return {}, {}, {}
    try:
        model = content_type.model_class()
        if model is None:
            return {}, {}, {}
        key = f"{model._meta.app_label}.{model._meta.model_name}:{object_id}"
        entry = ctx.get(key) or {}
        before = entry.get("before") or {}
        after = entry.get("after") or {}
        return before, after, (_compute_diff(before, after) if (before or after) else {})
    except Exception:  # noqa: BLE001
        logger.debug("Failed to read tracked change for %s:%s", content_type, object_id, exc_info=True)
        return {}, {}, {}


def _pre_save(sender, instance, raw=False, using=None, **kwargs):
    ctx = get_activity_context()
    if ctx is None or raw or not _is_tracked(sender):
        return
    if instance.pk is None or instance._state.adding:
        return
    try:
        key = _instance_key(instance)
        entry = ctx.setdefault(key, {})
        if "before" not in entry:
            entry["before"] = _db_snapshot(instance, using)
    except Exception:  # noqa: BLE001 - snapshots are best effort
        logger.debug("Failed to capture pre_save state for %r", sender, exc_info=True)


def _post_save(sender, instance, raw=False, **kwargs):
    ctx = get_activity_context()
    if ctx is None or raw or not _is_tracked(sender):
        return
    try:
        entry = ctx.setdefault(_instance_key(instance), {})
        entry["after"] = _instance_to_dict(instance)
    except Exception:  # noqa: BLE001
        logger.debug("Failed to capture post_save state for %r", sender, exc_info=True)


def _pre_delete(sender, instance, using=None, **kwargs):
    ctx = get_activity_context()
    if ctx is None or not _is_tracked(sender) or instance.pk is None:
        return
    try:
        entry = ctx.setdefault(_instance_key(instance), {})
        entry.setdefault("before", _instance_to_dict(instance))
        entry["after"] = {}
        entry["deleted"] = True
    except Exception:  # noqa: BLE001
        logger.debug("Failed to capture pre_delete state for %r", sender, exc_info=True)


def connect_signals() -> None:
    pre_save.connect(_pre_save, dispatch_uid="django_blackbox_pre_save")
    post_save.connect(_post_save, dispatch_uid="django_blackbox_post_save")
    pre_delete.connect(_pre_delete, dispatch_uid="django_blackbox_pre_delete")
