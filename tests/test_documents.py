import hashlib
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.files.storage import storages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction

from django_blackbox.documents import get_document_storage
from django_blackbox.models import RequestActivity, RequestDocument

from .base import BlackboxTestCase, blackbox_settings
from .views import PDF_BYTES

User = get_user_model()


def upload(name="a.pdf", content=b"%PDF-1.4 hello", content_type="application/pdf"):
    return SimpleUploadedFile(name, content, content_type=content_type)


class MetadataOnlyTests(BlackboxTestCase):
    """DOCUMENT_STORE off (the default): activity is logged, nothing is stored."""

    def test_upload_is_described_but_not_stored(self):
        self.client.post("/upload/", data={"file": upload()})
        self.assertEqual(RequestActivity.objects.count(), 1)
        self.assertEqual(RequestDocument.objects.count(), 0)
        self.assertIn("a.pdf", RequestActivity.objects.get().request_body)


@blackbox_settings(DOCUMENT_STORE=True)
class StoreTests(BlackboxTestCase):
    def test_request_files_are_stored(self):
        self.client.post("/upload/", data={"file": [upload("a.pdf", b"one"), upload("b.pdf", b"two")]})
        docs = list(RequestDocument.objects.order_by("file_name"))
        self.assertEqual([d.file_name for d in docs], ["a.pdf", "b.pdf"])
        storage = get_document_storage()
        for doc, content in zip(docs, (b"one", b"two")):
            self.assertTrue(doc.stored)
            self.assertEqual(doc.direction, "request")
            self.assertEqual(doc.field_name, "file")
            self.assertEqual(doc.sha256, hashlib.sha256(content).hexdigest())
            self.assertTrue(doc.storage_key.startswith("blackbox/documents/"))
            self.assertNotIn(doc.file_name, doc.storage_key)
            with storage.open(doc.storage_key) as fh:
                self.assertEqual(fh.read(), content)

    def test_response_document_is_stored(self):
        self.client.get("/download/pdf/")
        doc = RequestDocument.objects.get()
        self.assertEqual(doc.direction, "response")
        self.assertEqual(doc.file_name, "report.pdf")
        self.assertEqual(doc.size, len(PDF_BYTES))
        self.assertTrue(doc.stored)

    def test_json_responses_are_not_documents(self):
        self.client.get("/echo/")
        self.assertEqual(RequestDocument.objects.count(), 0)

    def test_streaming_response_is_described_only(self):
        self.client.get("/download/stream/")
        doc = RequestDocument.objects.get()
        self.assertFalse(doc.stored)
        self.assertIn("streaming", doc.error)

    def test_view_can_opt_out(self):
        self.client.post("/upload-no-store/", data={"file": upload()})
        self.assertEqual(RequestDocument.objects.count(), 0)

    @blackbox_settings(DOCUMENT_STORE=True, DOCUMENT_MAX_BYTES=5)
    def test_oversize_file_is_recorded_not_stored(self):
        self.client.post("/upload/", data={"file": upload(content=b"x" * 50)})
        doc = RequestDocument.objects.get()
        self.assertFalse(doc.stored)
        self.assertIn("DOCUMENT_MAX_BYTES", doc.error)
        self.assertEqual(doc.storage_key, "")

    def test_storage_failure_does_not_break_request(self):
        storage = get_document_storage()
        with patch.object(type(storage), "save", side_effect=OSError("bucket down")):
            response = self.client.post("/upload/", data={"file": upload()})
        self.assertEqual(response.status_code, 200)
        doc = RequestDocument.objects.get()
        self.assertFalse(doc.stored)
        self.assertIn("bucket down", doc.error)

    def test_deleting_activity_deletes_documents_and_files(self):
        self.client.post("/upload/", data={"file": upload()})
        doc = RequestDocument.objects.get()
        storage = get_document_storage()
        self.assertTrue(storage.exists(doc.storage_key))
        with self.captureOnCommitCallbacks(execute=True):
            RequestActivity.objects.all().delete()
        self.assertEqual(RequestDocument.objects.count(), 0)
        self.assertFalse(storage.exists(doc.storage_key))

    def test_file_survives_a_rolled_back_delete(self):
        self.client.post("/upload/", data={"file": upload()})
        doc = RequestDocument.objects.get()
        try:
            with transaction.atomic():
                RequestActivity.objects.all().delete()
                raise RuntimeError("rollback")
        except RuntimeError:
            pass
        self.assertTrue(get_document_storage().exists(doc.storage_key))


@blackbox_settings(DOCUMENT_STORE=True, DOCUMENT_STORAGE={
    "BACKEND": "django.core.files.storage.InMemoryStorage",
    "OPTIONS": {"location": "custom"},
})
class CustomStorageTests(BlackboxTestCase):
    def test_dict_storage_is_used(self):
        storage = get_document_storage()
        self.assertIsNot(storage, storages["default"])
        self.assertEqual(storage.location.rstrip("/").split("/")[-1], "custom")


@blackbox_settings(DOCUMENT_STORE=True)
class DownloadAccessTests(BlackboxTestCase):
    def setUp(self):
        super().setUp()
        self.client.post("/upload/", data={"file": upload()})
        self.doc = RequestDocument.objects.get()
        self.url = f"/admin/django_blackbox/requestactivity/document/{self.doc.pk}/download/"

    def test_superuser_can_download(self):
        self.client.force_login(User.objects.create_superuser("root", "r@example.com", "pw"))
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertEqual(b"".join(response.streaming_content), b"%PDF-1.4 hello")

    def test_staff_without_permission_cannot_download(self):
        staff = User.objects.create_user("staff", password="pw", is_staff=True)
        staff.user_permissions.add(Permission.objects.get(codename="view_requestactivity"))
        self.client.force_login(staff)
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_permission_grants_download(self):
        staff = User.objects.create_user("staff", password="pw", is_staff=True)
        staff.user_permissions.add(Permission.objects.get(codename="download_requestdocument"))
        self.client.force_login(staff)
        self.assertEqual(self.client.get(self.url).status_code, 200)

    @blackbox_settings(DOCUMENT_STORE=True, DOCUMENT_ACCESS_CALLABLE="tests.test_documents.nobody")
    def test_custom_access_callable(self):
        self.client.force_login(User.objects.create_superuser("root", "r@example.com", "pw"))
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_api_exposes_metadata_only(self):
        User.objects.create_user("staff", password="pw", is_staff=True)
        self.client.login(username="staff", password="pw")
        activity = self.doc.activity
        data = self.client.get(f"/api/blackbox/activities/{activity.pk}/").json()
        self.assertEqual(data["documents"][0]["file_name"], "a.pdf")
        self.assertNotIn("storage_key", data["documents"][0])


def nobody(user):
    return False
