import json
import shlex
import uuid

from django.contrib.auth import get_user_model
from django.test import RequestFactory

from django_blackbox.models import Incident, RequestActivity
from django_blackbox.redaction import is_sensitive_key, redact_query_string
from django_blackbox.utils import extract_ip_address

from .base import BlackboxTestCase, blackbox_settings

User = get_user_model()


class RedactionTests(BlackboxTestCase):
    def test_sensitive_keys_match_words_not_substrings(self):
        for key in ["password", "refresh_token", "refreshToken", "X-Refresh-Token", "otp", "otp_token", "client_secret"]:
            self.assertTrue(is_sensitive_key(key), key)
        for key in ["footprint", "username", "pincode", "tokenizer_name"]:
            self.assertFalse(is_sensitive_key(key), key)

    def test_request_body_is_redacted_recursively(self):
        body = {"username": "u1", "password": "p1", "nested": {"refreshToken": "r1"}, "otp": "4321"}
        self.client.post("/echo/", data=json.dumps(body), content_type="application/json")
        stored = RequestActivity.objects.get().request_body
        self.assertIn("u1", stored)
        for secret in ('"p1"', '"r1"', "4321"):
            self.assertNotIn(secret, stored)

    def test_form_and_query_values_are_redacted(self):
        self.client.post("/echo/?token=qs-secret&page=2", data={"password": "form-secret", "name": "n"})
        activity = RequestActivity.objects.get()
        self.assertNotIn("qs-secret", activity.request_body)
        self.assertNotIn("qs-secret", activity.full_path)
        self.assertIn("page=2", activity.full_path)
        self.assertNotIn("form-secret", activity.request_body)

    def test_response_body_tokens_are_redacted(self):
        self.client.get("/login/")
        body = RequestActivity.objects.get().response_body
        self.assertNotIn("eyJ", body)
        self.assertNotIn("plain-refresh", body)
        self.assertIn('"name": "a"', body)

    @blackbox_settings(REDACT_FIELDS=["aadhaar"])
    def test_user_lists_extend_defaults(self):
        self.client.post(
            "/echo/", data=json.dumps({"aadhaar": "1111", "otp": "2222"}), content_type="application/json"
        )
        stored = RequestActivity.objects.get().request_body
        self.assertNotIn("1111", stored)
        self.assertNotIn("2222", stored)

    def test_query_string_helper(self):
        result = redact_query_string("a=1&api_key=x")
        self.assertIn("a=1", result)
        self.assertNotIn("api_key=x", result)


class AdminEscapingTests(BlackboxTestCase):
    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_superuser("root", "root@example.com", "pw")
        self.client.force_login(self.admin)

    def test_stored_markup_is_escaped_in_admin(self):
        activity = RequestActivity.objects.create(
            method="POST", path="/x", http_status=200,
            request_body='<script>alert("body")</script>',
            request_headers={"User-Agent": "<img src=x onerror=alert(1)>"},
        )
        incident = Incident.objects.create(
            request_id=uuid.uuid4(), incident_id="INCIDENT-0001", http_status=500,
            method="GET", path="/x", dedup_hash="h", stacktrace="<script>alert('st')</script>",
        )
        page = self.client.get(f"/admin/django_blackbox/requestactivity/{activity.pk}/change/").content.decode()
        self.assertNotIn('<script>alert("body")', page)
        self.assertNotIn("<img src=x", page)
        self.assertIn("&lt;script&gt;", page)
        page = self.client.get(f"/admin/django_blackbox/incident/{incident.pk}/change/").content.decode()
        self.assertNotIn("<script>alert('st')", page)

    def test_activity_rows_are_read_only(self):
        activity = RequestActivity.objects.create(method="GET", path="/x", http_status=200)
        response = self.client.post(
            f"/admin/django_blackbox/requestactivity/{activity.pk}/change/", {"path": "/changed"}
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.client.get("/admin/django_blackbox/requestactivity/add/").status_code, 403)

    def test_mark_resolved_sets_resolved_at(self):
        incident = Incident.objects.create(
            request_id=uuid.uuid4(), incident_id="INCIDENT-0001", http_status=500,
            method="GET", path="/x", dedup_hash="h",
        )
        self.client.post(
            "/admin/django_blackbox/incident/",
            {"action": "mark_resolved", "_selected_action": [incident.pk]},
        )
        incident.refresh_from_db()
        self.assertEqual(incident.status, "RESOLVED")
        self.assertIsNotNone(incident.resolved_at)


class RequestIdTests(BlackboxTestCase):
    def test_valid_incoming_uuid_is_reused(self):
        rid = str(uuid.uuid4())
        response = self.client.get("/echo/", HTTP_X_REQUEST_ID=rid)
        self.assertEqual(response["X-Request-ID"], rid)
        self.assertEqual(RequestActivity.objects.get().request_id, rid)

    def test_invalid_or_long_incoming_id_is_replaced(self):
        response = self.client.get("/echo/", HTTP_X_REQUEST_ID="x" * 500)
        self.assertNotEqual(response["X-Request-ID"], "x" * 500)
        uuid.UUID(response["X-Request-ID"])
        self.assertEqual(RequestActivity.objects.count(), 1)

    @blackbox_settings(TRUST_REQUEST_ID_HEADER=False)
    def test_incoming_id_can_be_ignored(self):
        rid = str(uuid.uuid4())
        self.assertNotEqual(self.client.get("/echo/", HTTP_X_REQUEST_ID=rid)["X-Request-ID"], rid)


class ApiTests(BlackboxTestCase):
    HEADER_PAYLOAD = "$(touch /tmp/blackbox-pwned) `id`"
    BODY_PAYLOAD = "a=$(id)&b='quoted'"

    def setUp(self):
        super().setUp()
        self.incident = Incident.objects.create(
            request_id=uuid.uuid4(), incident_id="INCIDENT-0001", http_status=500, method="POST",
            path="/x", dedup_hash="h", content_type="application/x-www-form-urlencoded",
            headers={"User-Agent": self.HEADER_PAYLOAD},
            body_preview=self.BODY_PAYLOAD,
            session_key="abc",
        )

    def _staff_login(self):
        User.objects.create_user("staff", password="pw", is_staff=True)
        self.client.login(username="staff", password="pw")

    def test_staff_only(self):
        self.assertIn(self.client.get("/api/blackbox/incidents/").status_code, (401, 403))
        self._staff_login()
        response = self.client.get("/api/blackbox/incidents/")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("session_key", response.content.decode())

    def test_curl_is_shell_safe(self):
        self._staff_login()
        curl = self.client.get(f"/api/blackbox/incidents/{self.incident.request_id}/curl/").json()["curl"]
        args = shlex.split(curl)
        self.assertIn(f"User-Agent: {self.HEADER_PAYLOAD}", args)
        self.assertIn(self.BODY_PAYLOAD, args)


class HelperLeakTests(BlackboxTestCase):
    def test_stacktrace_is_not_sent_to_client(self):
        response = self.client.get("/drf/helper-error/")
        self.assertEqual(response.status_code, 500)
        self.assertNotIn("stacktrace", response.json())
        self.assertNotIn("Traceback", response.content.decode())
        incident = Incident.objects.get()
        self.assertIn("KeyError", incident.stacktrace)


class IpAddressTests(BlackboxTestCase):
    def _request(self, xff):
        return RequestFactory().get("/", HTTP_X_FORWARDED_FOR=xff, REMOTE_ADDR="10.0.0.1")

    def test_legacy_default_uses_left_most(self):
        self.assertEqual(extract_ip_address(self._request("1.1.1.1, 2.2.2.2")), "1.1.1.1")

    @blackbox_settings(NUM_PROXIES=1)
    def test_num_proxies_uses_right_side(self):
        self.assertEqual(extract_ip_address(self._request("6.6.6.6, 2.2.2.2")), "2.2.2.2")

    @blackbox_settings(NUM_PROXIES=0)
    def test_zero_proxies_ignores_header(self):
        self.assertEqual(extract_ip_address(self._request("6.6.6.6")), "10.0.0.1")


class SessionKeyTests(BlackboxTestCase):
    def test_session_key_is_hashed(self):
        user = User.objects.create_user("u", password="pw")
        self.client.force_login(user)
        session_key = self.client.session.session_key
        self.client.raise_request_exception = False
        self.client.get("/boom/", HTTP_ACCEPT="application/json")
        stored = Incident.objects.get().session_key
        self.assertIsNotNone(stored)
        self.assertNotEqual(stored, session_key)
        self.assertEqual(len(stored), 64)
