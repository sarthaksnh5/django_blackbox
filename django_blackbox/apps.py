from django.apps import AppConfig


class DjangoBlackboxConfig(AppConfig):
    """App configuration for django_blackbox."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "django_blackbox"
    verbose_name = "Django Black Box"

    def ready(self):
        from django.core.signals import setting_changed
        from django.db.models.signals import post_delete

        from django_blackbox import checks  # noqa: F401 - registers system checks
        from django_blackbox.activity_tracking import connect_signals
        from django_blackbox.conf import _on_setting_changed
        from django_blackbox.documents import delete_stored_file
        from django_blackbox.models import RequestDocument

        connect_signals()
        post_delete.connect(
            delete_stored_file,
            sender=RequestDocument,
            dispatch_uid="django_blackbox_delete_stored_document",
        )
        setting_changed.connect(_on_setting_changed, dispatch_uid="django_blackbox_setting_changed")
