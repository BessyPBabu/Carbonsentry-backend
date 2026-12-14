import json
import re
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml
from django.utils import timezone
from prometheus_client import REGISTRY

from ai_validation import metrics, platform_metrics
from ai_validation.platform_metrics import STUCK_METRIC, PlatformQueueCollector
from ai_validation.services import langchain_client
from tests.test_platform_metrics import make_org, make_validation

ROOT = Path(__file__).resolve().parent.parent.parent
FORBIDDEN_LABELS = {"vendor", "vendor_name", "email", "document_id", "document", "user", "user_id", "organization"}


def sample(name, labels=None):
    return REGISTRY.get_sample_value(name, labels or {}) or 0


class TestMetricDefinitions:

    def test_document_type_label_on_validation_counters(self):
        assert "document_type" in metrics.validation_counter._labelnames
        assert metrics.validations_started_counter._labelnames == ("document_type",)

    def test_labels_are_low_cardinality(self):
        for metric in (
            metrics.validation_counter, metrics.validations_started_counter,
            metrics.gemini_call_counter, metrics.gemini_retry_counter, metrics.gemini_fallback_counter,
        ):
            assert not FORBIDDEN_LABELS & set(metric._labelnames)

    def test_document_type_label_is_bounded_and_never_raises(self):
        long_doc = MagicMock()
        long_doc.document_type.name = "x" * 500
        assert len(metrics.document_type_label(long_doc)) == 50
        assert metrics.document_type_label(None) == "unknown"


@pytest.mark.django_db
class TestStuckValidations:

    def test_old_processing_validation_is_stuck(self):
        org = make_org("A", "a@corp.com")
        fresh = make_validation(org, "Fresh", status="processing")
        old = make_validation(org, "Old", status="processing")
        old.started_at = timezone.now() - timedelta(minutes=platform_metrics.STUCK_AFTER_MINUTES + 5)
        old.save(update_fields=["started_at"])
        values = {f.name: f.samples[0].value for f in PlatformQueueCollector().collect()}
        assert values[STUCK_METRIC] == 1
        assert values[platform_metrics.PROCESSING_METRIC] == 2
        assert fresh.pk != old.pk

    def test_processing_without_started_at_uses_created_at(self):
        from ai_validation.models import DocumentValidation
        org = make_org("B", "b@corp.com")
        old = make_validation(org, "NoStart", status="processing")
        recent = make_validation(org, "NoStartRecent", status="processing")
        DocumentValidation.objects.filter(pk__in=[old.pk, recent.pk]).update(started_at=None)
        DocumentValidation.objects.filter(pk=old.pk).update(
            created_at=timezone.now() - timedelta(minutes=platform_metrics.STUCK_AFTER_MINUTES + 5))
        values = {f.name: f.samples[0].value for f in PlatformQueueCollector().collect()}
        assert values[STUCK_METRIC] == 1

    def test_stuck_metric_is_exposed_on_metrics_endpoint(self, client):
        assert f"{STUCK_METRIC} 0.0" in client.get("/metrics").content.decode()


class TestGeminiRetryAndFallback:

    def make_client(self):
        client = langchain_client.LangChainClient()
        return client

    def test_retry_is_counted(self):
        client = self.make_client()
        llm = MagicMock()
        llm.with_structured_output.return_value.invoke.side_effect = RuntimeError("boom")
        before = sample("carbonsentry_gemini_retries_total", {"step": "t_retry"})
        with patch.object(langchain_client.time, "sleep"):
            ok, _, _ = client._try_model(llm, "m", MagicMock(), MagicMock(), "t_retry", 5)
        assert ok is False
        assert sample("carbonsentry_gemini_retries_total", {"step": "t_retry"}) == before + 1

    def test_fallback_use_is_counted(self):
        client = self.make_client()
        before = sample("carbonsentry_gemini_fallback_total", {"step": "t_fb"})
        with patch.object(client, "_try_model", side_effect=[(False, None, "err"), (True, "r", None)]):
            ok, result, _ = client.call_structured("p", "img", MagicMock(), step="t_fb")
        assert ok is True and result == "r"
        assert sample("carbonsentry_gemini_fallback_total", {"step": "t_fb"}) == before + 1


@pytest.mark.skipif(not (ROOT / "monitoring").is_dir(), reason="root repo not alongside backend")
class TestMonitoringConfig:

    def load(self, rel):
        return yaml.safe_load((ROOT / rel).read_text(encoding="utf-8"))

    def test_prometheus_loads_alert_rules_and_file_is_mounted(self):
        prom = self.load("monitoring/prometheus.yml")
        assert prom["rule_files"] == ["/etc/prometheus/alert_rules.yml"]
        compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        assert "./monitoring/alert_rules.yml:/etc/prometheus/alert_rules.yml" in compose

    def test_required_alerts_exist(self):
        rules = self.load("monitoring/alert_rules.yml")
        alerts = {r["alert"]: r for g in rules["groups"] for r in g["rules"]}
        assert {"AIValidationFailureRateHigh", "AIValidationsStuck", "GeminiErrorsSpiking", "TargetDown"} <= set(alerts)
        assert alerts["AIValidationsStuck"]["for"] in ("0m", "1m")
        assert "carbonsentry_validations_stuck" in alerts["AIValidationsStuck"]["expr"]

    def test_scrape_targets_are_compose_services(self):
        prom = self.load("monitoring/prometheus.yml")
        services = self.load("docker-compose.yml")["services"]
        for job in prom["scrape_configs"]:
            for target in job["static_configs"][0]["targets"]:
                host, port = target.split(":")
                assert host in services
                assert port in [str(p) for p in services[host].get("expose", [])]

    def test_grafana_password_is_required_and_anonymous_off(self):
        env = self.load("docker-compose.yml")["services"]["grafana"]["environment"]
        pw = [e for e in env if e.startswith("GF_SECURITY_ADMIN_PASSWORD=")][0]
        assert "${GRAFANA_ADMIN_PASSWORD:?" in pw
        assert "GF_AUTH_ANONYMOUS_ENABLED=false" in env
        assert "ports" not in self.load("docker-compose.yml")["services"]["grafana"]

    def test_metrics_not_proxied_by_nginx(self):
        assert re.search(r"location = /metrics\s*\{\s*return 404;", (ROOT / "nginx/nginx.conf").read_text())

    def test_dashboard_queries_use_exported_metric_names(self):
        path = ROOT / "monitoring/grafana/provisioning/dashboards/carbonsentry.json"
        dash = json.loads(path.read_text(encoding="utf-8"))
        assert dash["uid"]
        exprs = " ".join(t["expr"] for p in dash["panels"] for t in p["targets"])
        for name in (
            "carbonsentry_validations_stuck", "carbonsentry_validations_started_total",
            "carbonsentry_gemini_retries_total", "carbonsentry_gemini_fallback_total",
        ):
            assert name in exprs
        exported = {n for n in re.findall(r"carbonsentry_[a-z_]+", exprs)}
        known = {
            "carbonsentry_validations_total", "carbonsentry_validation_duration_seconds_bucket",
            "carbonsentry_confidence_score_bucket", "carbonsentry_active_validations",
            "carbonsentry_gemini_calls_total", "carbonsentry_manual_review_queue_size",
            "carbonsentry_validations_processing", "carbonsentry_validations_stuck",
            "carbonsentry_validations_started_total", "carbonsentry_gemini_retries_total",
            "carbonsentry_gemini_fallback_total",
        }
        assert exported <= known
