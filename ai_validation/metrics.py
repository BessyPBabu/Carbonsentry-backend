import logging
from prometheus_client import Counter, Histogram, Gauge, REGISTRY

logger = logging.getLogger(__name__)


def _safe_metric(factory, *args, **kwargs):
    name = args[0]
    try:
        return factory(*args, **kwargs)
    except ValueError:
        return REGISTRY._names_to_collectors.get(name)


validation_counter = _safe_metric(
    Counter,
    "carbonsentry_validations_total",
    "Total document validations by outcome",
    ["status", "document_type"],
)

validations_started_counter = _safe_metric(
    Counter,
    "carbonsentry_validations_started_total",
    "Document validations started",
    ["document_type"],
)

gemini_retry_counter = _safe_metric(
    Counter,
    "carbonsentry_gemini_retries_total",
    "Gemini API call retries per step",
    ["step"],
)

gemini_fallback_counter = _safe_metric(
    Counter,
    "carbonsentry_gemini_fallback_total",
    "Gemini calls served by the fallback model per step",
    ["step"],
)

def document_type_label(document):
    """Bounded label value: the document type name, never an id, vendor or email."""
    try:
        return (document.document_type.name or "unknown").strip()[:50] or "unknown"
    except Exception:
        return "unknown"


validation_duration = _safe_metric(
    Histogram,
    "carbonsentry_validation_duration_seconds",
    "End-to-end validation pipeline duration",
    buckets=[1, 2, 5, 10, 20, 30, 60, 120, 300],
)

gemini_call_counter = _safe_metric(
    Counter,
    "carbonsentry_gemini_calls_total",
    "Gemini API calls per step and outcome",
    ["step", "success"],
)

confidence_histogram = _safe_metric(
    Histogram,
    "carbonsentry_confidence_score",
    "AI document confidence score distribution",
    buckets=[10, 20, 30, 40, 50, 55, 60, 70, 80, 90, 95, 100],
)

active_validations = _safe_metric(
    Gauge,
    "carbonsentry_active_validations",
    "Validations currently being processed",
    multiprocess_mode="livesum",
)
