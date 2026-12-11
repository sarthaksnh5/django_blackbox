"""
Django Black Box: traceable incident IDs for server errors, a per-request
activity log, and optional storage of the documents requests send and return.
"""

__version__ = "0.2.0"

__all__ = [
    "ServerIncident",
    "add_stacktrace_to_response",
    "create_error_response",
    "log_request_activity_change",
    "set_request_activity_change",
]

_LAZY = {
    "ServerIncident": "django_blackbox.exceptions",
    "add_stacktrace_to_response": "django_blackbox.helpers",
    "create_error_response": "django_blackbox.helpers",
    "log_request_activity_change": "django_blackbox.activity",
    "set_request_activity_change": "django_blackbox.activity",
}


def __getattr__(name):
    # Imported lazily so that listing "django_blackbox" in INSTALLED_APPS
    # does not import DRF or models before the app registry is ready.
    if name in _LAZY:
        import importlib

        return getattr(importlib.import_module(_LAZY[name]), name)
    raise AttributeError(f"module 'django_blackbox' has no attribute {name!r}")
