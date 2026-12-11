"""Attribute names shared between modules (kept import-free on purpose)."""

# Set on the Django HttpRequest (and on the DRF Request wrapper, if any).
INCIDENT_FLAG = "_django_blackbox_incident_created"
INCIDENT_ATTR = "_django_blackbox_incident"
# Set on a response by helpers.add_stacktrace_to_response.
STACKTRACE_ATTR = "_django_blackbox_stacktrace"
