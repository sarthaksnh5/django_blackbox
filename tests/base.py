from django.test import TestCase, override_settings

from django_blackbox.conf import reset_config

BASE = {"FALLBACK_FILE_LOG": False}


def blackbox_settings(**overrides):
    """override_settings for DJANGO_BLACKBOX on top of the test defaults."""
    return override_settings(DJANGO_BLACKBOX={**BASE, **overrides})


class BlackboxTestCase(TestCase):
    def setUp(self):
        super().setUp()
        reset_config()
        self.addCleanup(reset_config)
