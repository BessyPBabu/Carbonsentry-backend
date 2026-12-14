import os
import subprocess
import sys
import uuid
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.conf import settings
from prometheus_client import REGISTRY, CollectorRegistry, multiprocess

from ai_validation import worker_metrics

BASE_DIR = Path(__file__).resolve().parent.parent

RECORD_SCRIPT = """
from ai_validation import metrics
metrics.validation_counter.labels(status="valid", document_type="x").inc(3)
metrics.active_validations.inc()
metrics.confidence_histogram.observe(80)
print("ok")
"""


def run_python(script, multiproc_dir=None):
    env = {k: v for k, v in os.environ.items() if k != "PROMETHEUS_MULTIPROC_DIR"}
    if multiproc_dir is not None:
        env["PROMETHEUS_MULTIPROC_DIR"] = str(multiproc_dir)
    code = "import sys; sys.path.insert(0, " + repr(str(BASE_DIR)) + ")\n" + script
    return subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True, text=True, env=env, cwd=BASE_DIR, timeout=60,
    )


def collect(directory):
    registry = CollectorRegistry()
    multiprocess.MultiProcessCollector(registry, path=str(directory))
    return registry


class TestMetricsImport:

    def test_imports_cleanly_without_multiproc_env(self):
        result = run_python(RECORD_SCRIPT)
        assert result.returncode == 0, result.stderr
        assert "ok" in result.stdout

    def test_imports_cleanly_with_multiproc_env_and_writes_files(self, tmp_path):
        result = run_python(RECORD_SCRIPT, tmp_path)
        assert result.returncode == 0, result.stderr
        assert list(tmp_path.glob("counter_*.db"))

        registry = collect(tmp_path)
        assert registry.get_sample_value("carbonsentry_validations_total", {"status": "valid", "document_type": "x"}) == 3
        assert registry.get_sample_value("carbonsentry_active_validations") == 1
        assert registry.get_sample_value("carbonsentry_confidence_score_count") == 1

    def test_gauges_declare_live_multiprocess_modes(self):
        from ai_validation import metrics

        assert metrics.active_validations._multiprocess_mode == "livesum"
        assert not hasattr(metrics, "manual_review_queue_size")

    def test_safe_metric_returns_existing_collector_on_duplicate(self):
        from prometheus_client import Counter

        from ai_validation.metrics import _safe_metric, validation_counter

        again = _safe_metric(
            Counter, "carbonsentry_validations_total", "Total document validations by outcome", ["status"],
        )
        assert again is validation_counter

    def test_two_processes_are_summed(self, tmp_path):
        assert run_python(RECORD_SCRIPT, tmp_path).returncode == 0
        assert run_python(RECORD_SCRIPT, tmp_path).returncode == 0

        registry = collect(tmp_path)
        assert registry.get_sample_value("carbonsentry_validations_total", {"status": "valid", "document_type": "x"}) == 6
        assert registry.get_sample_value("carbonsentry_active_validations") == 2


class TestWorkerSignals:

    def test_child_exit_marks_process_dead(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path))
        with patch.object(worker_metrics.multiprocess, "mark_process_dead") as mark:
            worker_metrics.mark_child_dead(pid=4321, exitcode=0)
        mark.assert_called_once_with(4321)

    def test_child_exit_is_ignored_without_multiproc_env(self, monkeypatch):
        monkeypatch.delenv("PROMETHEUS_MULTIPROC_DIR", raising=False)
        with patch.object(worker_metrics.multiprocess, "mark_process_dead") as mark:
            worker_metrics.mark_child_dead(pid=4321, exitcode=0)
        mark.assert_not_called()

    def test_mark_process_dead_failure_does_not_raise(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path))
        with patch.object(worker_metrics.multiprocess, "mark_process_dead", side_effect=OSError("x")):
            worker_metrics.mark_child_dead(pid=1)

    def test_worker_ready_serves_a_multiprocess_registry_once(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path))
        monkeypatch.delenv("CELERY_METRICS_PORT", raising=False)
        monkeypatch.setattr(worker_metrics, "_server_started", False)
        with patch.object(worker_metrics, "start_http_server") as start:
            worker_metrics.serve_worker_metrics()
            worker_metrics.serve_worker_metrics()

        start.assert_called_once()
        assert start.call_args.args == (9808,)
        assert start.call_args.kwargs["addr"] == "0.0.0.0"
        assert start.call_args.kwargs["registry"] is not REGISTRY

    def test_worker_ready_does_nothing_without_multiproc_env(self, monkeypatch):
        monkeypatch.delenv("PROMETHEUS_MULTIPROC_DIR", raising=False)
        monkeypatch.setattr(worker_metrics, "_server_started", False)
        with patch.object(worker_metrics, "start_http_server") as start:
            worker_metrics.serve_worker_metrics()
        start.assert_not_called()

    def test_bind_failure_is_logged_not_raised(self, tmp_path, monkeypatch, caplog):
        monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path))
        monkeypatch.setattr(worker_metrics, "_server_started", False)
        with patch.object(worker_metrics, "start_http_server", side_effect=OSError("in use")):
            with caplog.at_level("ERROR"):
                worker_metrics.serve_worker_metrics()
        assert "could not start metrics server" in caplog.text
        assert worker_metrics._server_started is False

    def test_signals_are_connected(self):
        from celery.signals import worker_process_shutdown, worker_ready

        shutdown = [ref() for _, ref in worker_process_shutdown.receivers]
        ready = [ref() for _, ref in worker_ready.receivers]
        assert worker_metrics.mark_child_dead in shutdown
        assert worker_metrics.serve_worker_metrics in ready


class TestResetMultiprocessDir:

    def test_removes_only_metric_files(self, tmp_path):
        (tmp_path / "counter_1.db").write_text("x")
        (tmp_path / "gauge_livesum_2.db").write_text("x")
        (tmp_path / "keep.txt").write_text("x")

        assert worker_metrics.reset_multiprocess_dir(tmp_path) == 2
        assert [p.name for p in tmp_path.iterdir()] == ["keep.txt"]

    def test_creates_missing_directory(self, tmp_path):
        target = tmp_path / "nested" / "metrics"
        assert worker_metrics.reset_multiprocess_dir(target) == 0
        assert target.is_dir()

    def test_noop_without_env(self, monkeypatch):
        monkeypatch.delenv("PROMETHEUS_MULTIPROC_DIR", raising=False)
        assert worker_metrics.reset_multiprocess_dir() == 0


def test_prometheus_url_setting_is_gone():
    assert not hasattr(settings, "PROMETHEUS_URL")
    assert hasattr(settings, "GRAFANA_URL")


def sample(name, labels=None):
    return REGISTRY.get_sample_value(name, labels or {}) or 0


@pytest.mark.django_db
class TestPipelineCounters:

    @pytest.fixture
    def task_document(self, db):
        from accounts.models import Organization
        from accounts.utils.email_verification import generate_verification_token, hash_token
        from vendors.models import Document, DocumentType, Industry, Vendor

        org = Organization.objects.create(
            name="Metrics Corp", industry="Tech", country="India",
            primary_email="m@corp.com", is_verified=True,
            email_verification_token=hash_token(generate_verification_token()),
        )
        vendor = Vendor.objects.create(
            organization=org, name="V", industry=Industry.objects.create(name="Technology"),
            country="India", contact_email="v@vendor.com",
        )
        return Document.objects.create(
            vendor=vendor, document_type=DocumentType.objects.create(name="Report"),
            status="uploaded", file="vendor_documents/2024/01/test.pdf",
        )

    def fake_validation(self, status="completed", manual_review=False):
        validation = MagicMock()
        validation.status = status
        validation.requires_manual_review = manual_review
        validation.overall_confidence = Decimal("82")
        validation.id = uuid.uuid4()
        validation.current_step = "completed"
        return validation

    def run_task(self, document, result=None, error=None):
        from ai_validation.tasks import validate_document_async

        with patch("ai_validation.services.orchestrator.ValidationOrchestrator") as orchestrator:
            if error is not None:
                orchestrator.return_value.validate_document.side_effect = error
            else:
                orchestrator.return_value.validate_document.return_value = result
            try:
                return validate_document_async.apply(args=[str(document.id)])
            except Exception:
                return None

    def test_success_increments_valid(self, task_document):
        before = sample("carbonsentry_validations_total", {"status": "valid", "document_type": "Report"})
        self.run_task(task_document, self.fake_validation())
        assert sample("carbonsentry_validations_total", {"status": "valid", "document_type": "Report"}) == before + 1

    def test_manual_review_increments_manual_review(self, task_document):
        before = sample("carbonsentry_validations_total", {"status": "manual_review", "document_type": "Report"})
        self.run_task(task_document, self.fake_validation(manual_review=True))
        assert sample("carbonsentry_validations_total", {"status": "manual_review", "document_type": "Report"}) == before + 1

    def test_failed_validation_increments_failed(self, task_document):
        before = sample("carbonsentry_validations_total", {"status": "failed", "document_type": "Report"})
        self.run_task(task_document, self.fake_validation(status="failed"))
        assert sample("carbonsentry_validations_total", {"status": "failed", "document_type": "Report"}) == before + 1

    def test_pipeline_exception_increments_failed(self, task_document):
        before = sample("carbonsentry_validations_total", {"status": "failed", "document_type": "Report"})
        self.run_task(task_document, error=RuntimeError("gemini down"))
        assert sample("carbonsentry_validations_total", {"status": "failed", "document_type": "Report"}) >= before + 1

    def test_started_counter_increments_by_document_type(self, task_document):
        labels = {"document_type": "Report"}
        before = sample("carbonsentry_validations_started_total", labels)
        self.run_task(task_document, self.fake_validation())
        assert sample("carbonsentry_validations_started_total", labels) == before + 1

    def test_active_validations_returns_to_baseline(self, task_document):
        before = sample("carbonsentry_active_validations")
        self.run_task(task_document, self.fake_validation())
        assert sample("carbonsentry_active_validations") == before
