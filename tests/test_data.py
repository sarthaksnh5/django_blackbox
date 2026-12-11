import json
import uuid
from datetime import timedelta
from io import StringIO

from django.core.management import call_command
from django.utils import timezone

from django_blackbox.activity_tracking import end_activity_context, get_activity_context, start_activity_context
from django_blackbox.models import Incident, RequestActivity, next_incident_number

from .base import BlackboxTestCase, blackbox_settings
from .models import Item
from .views import PDF_BYTES


def make_incident(number, **kwargs):
    defaults = dict(
        request_id=uuid.uuid4(), http_status=500, method="GET", path="/x", dedup_hash=uuid.uuid4().hex,
    )
    defaults.update(kwargs)
    return Incident.objects.create(incident_id=f"INCIDENT-{number:04d}", **defaults)


class IncidentNumberingTests(BlackboxTestCase):
    def test_numbering_is_numeric_past_9999(self):
        make_incident(9999)
        make_incident(10000)
        self.assertEqual(next_incident_number(Incident.objects.all()), 10001)

    def test_foreign_ids_are_ignored(self):
        make_incident(5)
        Incident.objects.create(
            request_id=uuid.uuid4(), incident_id="INCIDENT-UNSAVED-AB12", http_status=500,
            method="GET", path="/", dedup_hash="z",
        )
        self.assertEqual(next_incident_number(Incident.objects.all()), 6)

    def test_create_or_increment_dedupes_inside_window(self):
        defaults = dict(request_id=uuid.uuid4(), http_status=500, method="GET", path="/x", dedup_hash="sig")
        first, created = Incident.objects.create_or_increment("sig", dict(defaults), 300)
        second, created2 = Incident.objects.create_or_increment("sig", dict(defaults), 300)
        self.assertTrue(created)
        self.assertFalse(created2)
        self.assertEqual(first.pk, second.pk)
        second.refresh_from_db()
        self.assertEqual(second.occurrence_count, 2)

    def test_create_or_increment_creates_after_window(self):
        old = make_incident(1, dedup_hash="sig")
        Incident.objects.filter(pk=old.pk).update(occurred_at=timezone.now() - timedelta(seconds=600))
        defaults = dict(request_id=uuid.uuid4(), http_status=500, method="GET", path="/x", dedup_hash="sig")
        new, created = Incident.objects.create_or_increment("sig", defaults, 300)
        self.assertTrue(created)
        self.assertEqual(new.incident_id, "INCIDENT-0002")


class CaptureTests(BlackboxTestCase):
    def setUp(self):
        super().setUp()
        self.client.raise_request_exception = False

    def test_django_view_exception_creates_one_linked_incident(self):
        response = self.client.get("/boom/", HTTP_ACCEPT="application/json")
        self.assertEqual(response.status_code, 500)
        incident = Incident.objects.get()
        self.assertEqual(response["X-Incident-ID"], incident.incident_id)
        self.assertIn("ValueError", incident.stacktrace)
        self.assertEqual(RequestActivity.objects.get().incident_id, incident.pk)

    def test_drf_exception_creates_one_linked_incident(self):
        response = self.client.get("/drf/boom/")
        self.assertEqual(response.status_code, 500)
        self.assertEqual(Incident.objects.count(), 1)
        incident = Incident.objects.get()
        self.assertEqual(response.json()["incident_id"], incident.incident_id)
        self.assertEqual(RequestActivity.objects.get().incident_id, incident.pk)

    def test_server_incident_is_captured_once(self):
        response = self.client.get("/drf/server-incident/")
        self.assertEqual(response.status_code, 500)
        self.assertEqual(Incident.objects.count(), 1)
        self.assertEqual(RequestActivity.objects.get().incident_id, Incident.objects.get().pk)

    def test_4xx_is_not_an_incident(self):
        self.assertEqual(self.client.get("/bad/").status_code, 400)
        self.assertEqual(self.client.get("/missing/").status_code, 404)
        self.assertEqual(Incident.objects.count(), 0)
        self.assertEqual(RequestActivity.objects.count(), 2)

    @blackbox_settings(IGNORE_EXCEPTIONS=["builtins.ValueError"])
    def test_ignored_exceptions(self):
        self.client.get("/boom/")
        self.assertEqual(Incident.objects.count(), 0)

    @blackbox_settings(IGNORE_EXCEPTIONS=["builtins."])
    def test_ignored_exceptions_match_prefix(self):
        self.client.get("/drf/boom/")
        self.assertEqual(Incident.objects.count(), 0)

    @blackbox_settings(CAPTURE_STATUS_CODES=[(200, 599)])
    def test_wide_status_rules_capture_drf_5xx_once(self):
        self.client.get("/drf/server-incident/")
        self.assertEqual(Incident.objects.count(), 1)


class BodyHandlingTests(BlackboxTestCase):
    def test_nul_bytes_do_not_break_logging(self):
        self.client.post("/echo/", data=json.dumps({"q": "a\u0000b"}), content_type="application/json")
        activity = RequestActivity.objects.get()
        self.assertNotIn("\x00", activity.request_body)

    def test_binary_response_is_a_placeholder(self):
        self.client.get("/download/pdf/")
        activity = RequestActivity.objects.get()
        body = json.loads(activity.response_body)
        self.assertIn("__document__", body)
        self.assertEqual(body["__document__"]["name"], "report.pdf")
        self.assertEqual(body["__document__"]["size"], len(PDF_BYTES))

    def test_streaming_response_is_not_consumed(self):
        response = self.client.get("/download/stream/")
        self.assertEqual(b"".join(response.streaming_content), b"a,b\n1,2\n")
        self.assertIn("__document__", RequestActivity.objects.get().response_body)

    def test_multipart_files_are_described_not_read_into_body(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        upload = SimpleUploadedFile("photo.jpg", b"\xff\xd8\xff" + b"\x00" * 100, content_type="image/jpeg")
        self.client.post("/upload/", data={"file": upload, "name": "n"})
        body = json.loads(RequestActivity.objects.get().request_body)
        files = body["body"]["__files__"]
        self.assertEqual(files[0]["name"], "photo.jpg")
        self.assertEqual(files[0]["size"], 103)

    def test_json_body_after_drf_consumed_stream(self):
        self.client.post("/items/", data=json.dumps({"name": "x"}), content_type="application/json")
        self.assertEqual(json.loads(RequestActivity.objects.get().request_body)["body"], {"name": "x"})


class ChangeTrackingTests(BlackboxTestCase):
    def test_update_records_real_before_and_after(self):
        item = Item.objects.create(name="old", api_token="tok-1")
        self.client.patch(f"/items/{item.pk}/", data=json.dumps({"name": "new"}), content_type="application/json")
        activity = RequestActivity.objects.get()
        self.assertEqual(activity.action, "UPDATE")
        self.assertEqual(activity.instance_before["name"], "old")
        self.assertEqual(activity.instance_after["name"], "new")
        self.assertEqual(activity.instance_diff["name"], {"before": "old", "after": "new"})
        self.assertNotIn("tok-1", json.dumps(activity.instance_before))
        self.assertNotIn("password", activity.instance_after)

    def test_delete_is_tracked(self):
        item = Item.objects.create(name="gone")
        self.client.delete(f"/items/{item.pk}/")
        activity = RequestActivity.objects.get()
        self.assertEqual(activity.action, "DELETE")
        self.assertEqual(activity.instance_before["name"], "gone")

    @blackbox_settings(UNTRACKED_MODELS=["tests.item"])
    def test_untracked_models(self):
        item = Item.objects.create(name="old")
        self.client.patch(f"/items/{item.pk}/", data=json.dumps({"name": "new"}), content_type="application/json")
        self.assertEqual(RequestActivity.objects.get().instance_diff, {})

    def test_context_is_closed_after_request(self):
        self.client.get("/echo/")
        self.assertIsNone(get_activity_context())

    def test_context_token_reset(self):
        token = start_activity_context()
        self.assertEqual(get_activity_context(), {})
        end_activity_context(token)
        self.assertIsNone(get_activity_context())


class DatabaseFailureTests(BlackboxTestCase):
    def test_activity_write_failure_does_not_break_response(self):
        from unittest.mock import patch

        with patch("django.db.models.query.QuerySet.create", side_effect=Exception("db down")):
            response = self.client.get("/echo/")
        self.assertEqual(response.status_code, 200)


class PruneTests(BlackboxTestCase):
    def test_prune_activity(self):
        old = RequestActivity.objects.create(method="GET", path="/old", http_status=200)
        RequestActivity.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=100))
        RequestActivity.objects.create(method="GET", path="/new", http_status=200)

        out = StringIO()
        call_command("prune_activity", "--older-than", "30", "--dry-run", stdout=out)
        self.assertIn("1 activity rows", out.getvalue())
        self.assertEqual(RequestActivity.objects.count(), 2)

        call_command("prune_activity", "--older-than", "30", "--batch-size", "1", stdout=StringIO())
        self.assertEqual(list(RequestActivity.objects.values_list("path", flat=True)), ["/new"])

    def test_prune_incidents_breakdown(self):
        incident = make_incident(1)
        Incident.objects.filter(pk=incident.pk).update(occurred_at=timezone.now() - timedelta(days=100))
        out = StringIO()
        call_command("prune_incidents", "--older-than", "30", stdout=out)
        self.assertIn("OPEN: 1", out.getvalue())
        self.assertEqual(Incident.objects.count(), 0)


class ChecksTests(BlackboxTestCase):
    def _ids(self):
        from django_blackbox.checks import check_settings

        return {m.id for m in check_settings(None)}

    def test_missing_migration_modules_warns(self):
        # The test settings disable migrations with a custom mapping that has no keys.
        from django.test import override_settings

        with override_settings(MIGRATION_MODULES={}):
            self.assertIn("django_blackbox.W001", self._ids())
        with override_settings(MIGRATION_MODULES={"django_blackbox": "proj.blackbox_migrations"}):
            self.assertNotIn("django_blackbox.W001", self._ids())

    @blackbox_settings(CAPTURE_STATUS_CODES=[(200, 599)])
    def test_low_status_codes_warn(self):
        self.assertIn("django_blackbox.W002", self._ids())

    @blackbox_settings(DATABASE_ALIAS="nope")
    def test_unknown_database_alias(self):
        self.assertIn("django_blackbox.E002", self._ids())

    @blackbox_settings(NOT_A_SETTING=True)
    def test_unknown_key_is_an_error(self):
        self.assertIn("django_blackbox.E001", self._ids())

    def test_middleware_order(self):
        from django.conf import settings
        from django.test import override_settings

        reordered = list(settings.MIDDLEWARE)
        reordered.remove("django_blackbox.middleware.Capture5xxMiddleware")
        reordered.insert(0, "django_blackbox.middleware.Capture5xxMiddleware")
        with override_settings(MIDDLEWARE=reordered):
            self.assertIn("django_blackbox.W004", self._ids())
