"""
System checks (``manage.py check``) for common django-blackbox setup mistakes.
"""
from django.conf import settings
from django.core.checks import Error, Tags, Warning, register
from django.core.exceptions import ImproperlyConfigured

BODY = "django_blackbox.middleware.BodyCaptureMiddleware"
REQUEST_ID = "django_blackbox.middleware.RequestIDMiddleware"
ACTIVITY = "django_blackbox.middleware.ActivityLoggingMiddleware"
CAPTURE = "django_blackbox.middleware.Capture5xxMiddleware"


@register(Tags.compatibility)
def check_settings(app_configs, **kwargs):
    from django_blackbox.conf import get_conf, reset_config

    reset_config()
    try:
        config = get_conf()
    except ImproperlyConfigured as exc:
        return [Error(str(exc), id="django_blackbox.E001")]

    problems = []
    migration_modules = getattr(settings, "MIGRATION_MODULES", {}) or {}
    if "django_blackbox" not in migration_modules:
        problems.append(
            Warning(
                "django_blackbox ships no migrations; your project owns them.",
                hint=(
                    "Add MIGRATION_MODULES = {'django_blackbox': '<your_package>.blackbox_migrations'} "
                    "and commit that folder. Without it, makemigrations writes into "
                    "site-packages, where files are lost on reinstall."
                ),
                id="django_blackbox.W001",
            )
        )

    low_codes = []
    for rule in config.CAPTURE_STATUS_CODES:
        start = rule[0] if isinstance(rule, (tuple, list)) else rule
        if isinstance(start, int) and start < 400:
            low_codes.append(rule)
    if low_codes:
        problems.append(
            Warning(
                f"CAPTURE_STATUS_CODES includes {low_codes}: successful responses will create incidents.",
                hint="Use [(500, 599)] unless you really want incidents for these codes.",
                id="django_blackbox.W002",
            )
        )

    middleware = list(getattr(settings, "MIDDLEWARE", []) or [])

    def index(name):
        return middleware.index(name) if name in middleware else None

    body, rid, activity, capture = index(BODY), index(REQUEST_ID), index(ACTIVITY), index(CAPTURE)
    order_hint = (
        "Order: BodyCaptureMiddleware, RequestIDMiddleware, ActivityLoggingMiddleware, "
        "Capture5xxMiddleware, near the top of MIDDLEWARE."
    )
    if activity is not None and body is None:
        problems.append(
            Warning("ActivityLoggingMiddleware is installed without BodyCaptureMiddleware.", hint=order_hint, id="django_blackbox.W003")
        )
    pairs = [(body, activity), (rid, activity), (activity, capture)]
    if any(a is not None and b is not None and a > b for a, b in pairs):
        problems.append(Warning("django-blackbox middleware is out of order.", hint=order_hint, id="django_blackbox.W004"))

    if config.DATABASE_ALIAS not in settings.DATABASES:
        problems.append(
            Error(f"DATABASE_ALIAS '{config.DATABASE_ALIAS}' is not in DATABASES.", id="django_blackbox.E002")
        )

    if config.DOCUMENT_STORE:
        try:
            from django_blackbox.documents import get_document_storage

            get_document_storage()
        except Exception as exc:  # noqa: BLE001
            problems.append(Error(f"DOCUMENT_STORAGE is not usable: {exc}", id="django_blackbox.E003"))

    if not config.REDACT_SENSITIVE_DATA and not settings.DEBUG:
        problems.append(
            Warning(
                "REDACT_SENSITIVE_DATA is off: passwords, tokens and OTPs are stored as sent.",
                id="django_blackbox.W005",
            )
        )
    return problems
