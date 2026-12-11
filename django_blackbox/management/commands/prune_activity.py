"""
Delete request activity rows older than the retention period, in batches.

Stored documents belonging to those rows are deleted with them (rows through
the database cascade, files through the RequestDocument post_delete signal).

Schedule it daily, for example from cron or Celery beat:

    python manage.py prune_activity
"""
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from django_blackbox.conf import get_conf
from django_blackbox.models import RequestActivity


class Command(BaseCommand):
    help = (
        "Delete RequestActivity rows (and their stored documents) older than "
        "ACTIVITY_RETENTION_DAYS, falling back to RETENTION_DAYS."
    )

    def add_arguments(self, parser):
        parser.add_argument("--older-than", type=int, help="Age in days; overrides the setting.")
        parser.add_argument("--batch-size", type=int, default=1000, help="Rows deleted per transaction.")
        parser.add_argument("--dry-run", action="store_true", help="Only report how many rows match.")

    def handle(self, *args, **options):
        config = get_conf()
        days = options["older_than"]
        if days is None:
            days = config.activity_retention_days
        batch_size = max(1, options["batch_size"])
        alias = config.DATABASE_ALIAS
        cutoff = timezone.now() - timedelta(days=days)

        queryset = RequestActivity.objects.using(alias).filter(created_at__lt=cutoff)
        if options["dry_run"]:
            self.stdout.write(
                self.style.WARNING(
                    f"[DRY RUN] {queryset.count()} activity rows are older than {days} days."
                )
            )
            return

        total = 0
        while True:
            ids = list(queryset.order_by("id").values_list("id", flat=True)[:batch_size])
            if not ids:
                break
            with transaction.atomic(using=alias):
                RequestActivity.objects.using(alias).filter(id__in=ids).delete()
            total += len(ids)
            self.stdout.write(f"Deleted {total} activity rows so far...")

        self.stdout.write(self.style.SUCCESS(f"Deleted {total} activity rows older than {days} days."))
