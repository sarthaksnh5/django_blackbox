"""Settings for running the django-blackbox test suite.

Uses PostgreSQL because ``Incident.tags`` is an ``ArrayField`` when
``django.contrib.postgres`` is importable. Point it at a server with the
``BLACKBOX_TEST_DB_*`` environment variables.
"""
import os

SECRET_KEY = "django-blackbox-tests"
DEBUG = False
USE_TZ = True
TIME_ZONE = "UTC"
ALLOWED_HOSTS = ["*"]

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "rest_framework",
    "django_blackbox",
    "tests.apps.TestsConfig",
]

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.environ.get("BLACKBOX_TEST_DB_NAME", "blackbox"),
        "USER": os.environ.get("BLACKBOX_TEST_DB_USER", "postgres"),
        "PASSWORD": os.environ.get("BLACKBOX_TEST_DB_PASSWORD", ""),
        "HOST": os.environ.get("BLACKBOX_TEST_DB_HOST", "localhost"),
        "PORT": os.environ.get("BLACKBOX_TEST_DB_PORT", "5432"),
    }
}



class _DisableMigrations(dict):
    """The library ships no migrations (projects own them), so every app's
    tables are built straight from the models."""

    def __contains__(self, item):
        return True

    def __getitem__(self, item):
        return None


MIGRATION_MODULES = _DisableMigrations()

MIDDLEWARE = [
    "django_blackbox.middleware.BodyCaptureMiddleware",
    "django_blackbox.middleware.RequestIDMiddleware",
    "django_blackbox.middleware.ActivityLoggingMiddleware",
    "django_blackbox.middleware.Capture5xxMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
]

ROOT_URLCONF = "tests.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ]
        },
    }
]

STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.InMemoryStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}

REST_FRAMEWORK = {
    "EXCEPTION_HANDLER": "django_blackbox.drf.exception_handler.incident_exception_handler",
}

DJANGO_BLACKBOX = {
    "FALLBACK_FILE_LOG": False,
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
