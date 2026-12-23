"""Hosting (Render + R2 + Brevo) pieces: remote file storage, email API, log redaction, /metrics."""
import importlib
import logging
import os

import httpx
import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import Storage
from django.core.mail import EmailMultiAlternatives, send_mail
from django.db.models.fields.files import FieldFile
from django.test import override_settings

from ai_validation.services.orchestrator import ValidationOrchestrator
from carbonsentry import email_backends
from communication.apps import RedactChatLinkTokens
from vendors.models import Document


class _RemoteStorage(Storage):
    """Like S3/R2: files can be opened, but there is no local path (Storage.path raises)."""

    def __init__(self):
        self.files = {}

    def _save(self, name, content):
        self.files[name] = content.read()
        return name

    def _open(self, name, mode="rb"):
        if name not in self.files:
            raise FileNotFoundError(name)
        return ContentFile(self.files[name], name=name)

    def exists(self, name):
        return name in self.files

    def delete(self, name):
        self.files.pop(name, None)


class _Doc:
    id = "doc-1"

    def __init__(self, field_file):
        self.file = field_file


def _remote_file(name, content):
    """A FieldFile on storage that has no local path, like R2."""
    storage = _RemoteStorage()
    stored = storage.save(name, ContentFile(content))
    field_file = FieldFile(None, Document._meta.get_field("file"), stored)
    field_file.storage = storage
    return field_file


class TestRemoteDocumentFile:
    def test_copies_remote_file_to_a_temp_file_with_its_extension(self):
        orchestrator = ValidationOrchestrator()
        orchestrator._temp_files = []
        path = orchestrator._local_file_path(_Doc(_remote_file("vendor_documents/a.pdf", b"%PDF-1.4 data")))
        assert path.endswith(".pdf")
        with open(path, "rb") as fh:
            assert fh.read() == b"%PDF-1.4 data"
        assert orchestrator._temp_files == [path]
        os.remove(path)

    def test_temp_file_is_removed_when_the_run_ends(self, monkeypatch):
        orchestrator = ValidationOrchestrator()
        seen = {}

        def fake_run(document, validation):
            seen["path"] = orchestrator._local_file_path(document)
            assert os.path.exists(seen["path"])
            return "done"

        monkeypatch.setattr(orchestrator, "_validate_document", fake_run)
        doc = _Doc(_remote_file("vendor_documents/b.png", b"png-bytes"))
        assert orchestrator.validate_document(doc, validation=None) == "done"
        assert not os.path.exists(seen["path"])

    def test_missing_remote_file_gives_empty_path(self):
        orchestrator = ValidationOrchestrator()
        orchestrator._temp_files = []
        field_file = _remote_file("vendor_documents/c.pdf", b"x")
        field_file.storage.delete(field_file.name)
        assert orchestrator._local_file_path(_Doc(field_file)) == ""

    def test_local_storage_uses_the_stored_path(self, tmp_path):
        orchestrator = ValidationOrchestrator()
        orchestrator._temp_files = []
        with override_settings(MEDIA_ROOT=str(tmp_path)):
            field_file = FieldFile(None, Document._meta.get_field("file"), "vendor_documents/d.pdf")
            assert orchestrator._local_file_path(_Doc(field_file)) == str(tmp_path / "vendor_documents" / "d.pdf")
        assert orchestrator._temp_files == []


@pytest.fixture
def brevo_requests(monkeypatch):
    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(201, json={"messageId": "<id>"})

    real_client = httpx.Client
    monkeypatch.setattr(
        email_backends.httpx, "Client",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )
    return sent


class TestBrevoEmailBackend:
    @pytest.fixture(autouse=True)
    def _brevo_settings(self, settings):
        settings.EMAIL_BACKEND = "carbonsentry.email_backends.BrevoEmailBackend"
        settings.BREVO_API_KEY = "test-brevo-key"

    def test_send_mail_posts_to_brevo(self, brevo_requests):
        import json

        assert send_mail("Hi", "Plain body", "CarbonSentry <no-reply@x.com>", ["a@b.com"]) == 1
        request = brevo_requests[0]
        assert str(request.url) == "https://api.brevo.com/v3/smtp/email"
        assert request.headers["api-key"] == "test-brevo-key"
        body = json.loads(request.content)
        assert body["sender"] == {"email": "no-reply@x.com", "name": "CarbonSentry"}
        assert body["to"] == [{"email": "a@b.com"}]
        assert body["subject"] == "Hi"
        assert body["textContent"] == "Plain body"

    def test_html_alternative_is_sent_as_html_content(self, brevo_requests):
        import json

        msg = EmailMultiAlternatives("S", "text", "x@y.com", ["a@b.com"])
        msg.attach_alternative("<p>html</p>", "text/html")
        msg.send()
        body = json.loads(brevo_requests[0].content)
        assert body["htmlContent"] == "<p>html</p>"
        assert body["textContent"] == "text"

    def test_api_error_raises_unless_fail_silently(self, monkeypatch):
        real_client = httpx.Client
        monkeypatch.setattr(
            email_backends.httpx, "Client",
            lambda **kw: real_client(transport=httpx.MockTransport(lambda r: httpx.Response(401)), **kw),
        )
        with pytest.raises(httpx.HTTPStatusError):
            send_mail("S", "b", "x@y.com", ["a@b.com"])
        assert send_mail("S", "b", "x@y.com", ["a@b.com"], fail_silently=True) == 0


class TestTokenRedaction:
    def _redact(self, msg):
        record = logging.LogRecord("django.request", logging.WARNING, "", 0, msg, (), None)
        RedactChatLinkTokens().filter(record)
        return record.getMessage()

    def test_upload_link_token_is_cut_to_eight_characters(self):
        out = self._redact("Not Found: /api/vendors/upload/abcdefgh1234567890secret/")
        assert out == "Not Found: /api/vendors/upload/abcdefgh/"

    def test_ws_ticket_and_chat_token_query_values_are_hidden(self):
        out = self._redact("WSCONNECT /ws/chat/5/?ticket=s3cr3t&x=1 and ?chat_token=tok123")
        assert "s3cr3t" not in out and "tok123" not in out
        assert "?ticket=REDACTED&x=1" in out and "?chat_token=REDACTED" in out

    def test_chat_link_token_still_redacted(self):
        out = self._redact("Bad Request: /api/communication/validate/12345678abcdefghij/")
        assert out == "Bad Request: /api/communication/validate/12345678/"


@pytest.mark.django_db
class TestMetricsToken:
    def test_metrics_open_without_token(self, client):
        assert client.get("/metrics").status_code == 200

    def test_metrics_need_bearer_token_when_set(self, client, settings):
        settings.METRICS_TOKEN = "scrape-secret"
        assert client.get("/metrics").status_code == 404
        assert client.get("/metrics", HTTP_AUTHORIZATION="Bearer wrong").status_code == 404
        ok = client.get("/metrics", HTTP_AUTHORIZATION="Bearer scrape-secret")
        assert ok.status_code == 200


class TestHostingSettings:
    def _reload(self, monkeypatch, **env):
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        import carbonsentry.settings as base
        return importlib.reload(base)

    def test_r2_bucket_switches_default_storage_to_s3(self, monkeypatch):
        s = self._reload(
            monkeypatch, R2_BUCKET_NAME="media-bucket",
            R2_ENDPOINT_URL="https://acc.r2.cloudflarestorage.com",
        )
        default = s.STORAGES["default"]
        assert default["BACKEND"] == "storages.backends.s3.S3Storage"
        assert default["OPTIONS"]["bucket_name"] == "media-bucket"
        assert default["OPTIONS"]["default_acl"] is None
        assert default["OPTIONS"]["querystring_auth"] is True

    def test_render_host_and_frontend_origin_are_allowed(self, monkeypatch):
        s = self._reload(
            monkeypatch, RENDER_EXTERNAL_HOSTNAME="cs-web.onrender.com",
            CORS_ALLOWED_ORIGINS="https://cs.vercel.app", DJANGO_ALLOWED_HOSTS="",
            DATABASE_URL="postgres://u:p@db-host:5432/carbonsentry",
        )
        assert "cs-web.onrender.com" in s.ALLOWED_HOSTS
        assert "https://cs-web.onrender.com" in s.CSRF_TRUSTED_ORIGINS
        assert "https://cs.vercel.app" in s.WEBSOCKET_ALLOWED_ORIGINS
        assert s.DATABASES["default"]["HOST"] == "db-host"
        assert s.DATABASES["default"]["NAME"] == "carbonsentry"

    def test_vercel_origin_passes_the_websocket_origin_check(self):
        from urllib.parse import urlparse

        from channels.security.websocket import OriginValidator

        validator = OriginValidator(None, ["cs-web.onrender.com", "https://cs.vercel.app"])
        assert validator.valid_origin(urlparse("https://cs.vercel.app"))
        assert not validator.valid_origin(urlparse("https://evil.example.com"))

    @pytest.fixture(autouse=True)
    def _restore_settings_module(self):
        yield
        import carbonsentry.settings as base
        importlib.reload(base)
