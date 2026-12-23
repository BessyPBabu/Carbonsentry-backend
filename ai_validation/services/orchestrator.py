import logging
import os
import re
import shutil
import tempfile
import unicodedata
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout, as_completed
from datetime import date
from decimal import Decimal

from celery.exceptions import SoftTimeLimitExceeded
from django.db import transaction
from django.utils import timezone

from .document_preprocessor import DocumentPreprocessor
from .input_gate import run as gate_run
from .relevance_classifier import RelevanceClassifier
from .authenticity_analyzer import AuthenticityAnalyzer
from .metadata_extractor import MetadataExtractor
from .risk_calculator import RiskCalculator
from .units import to_tonnes
from .run_guard import StaleRun, current_run
from .errors import AIServiceError
from audit_logs.context import SYSTEM
from audit_logs.services import log_action
from ..models import DocumentValidation, ManualReviewQueue
from ..constants import MIN_AUTO_APPROVE_CONFIDENCE, VALID_DOCUMENT_TYPES

logger = logging.getLogger(__name__)

_PARALLEL_TIMEOUT = 45

_EMISSION_TYPES = ("Emission Report", "GHG Inventory Report")

# Names that describe the same kind of document, so neither counts as a mismatch for the other
_EQUIVALENT_TYPES = (
    set(_EMISSION_TYPES),
    {"Carbon Credit Certificate", "Carbon Offset Certificate"},
)

# Plain-English reason per preprocessing / input gate error code
_FAILURE_REASONS = {
    "file_not_found": "The file could not be found",
    "file_too_small": "The file is empty or too small to be a readable document",
    "file_is_empty": "The file is empty or too small to be a readable document",
    "file_too_large": "The file is larger than the upload limit",
    "unsupported_extension": "The file type is not supported",
    "unsupported_mime": "The file type is not supported",
    "blank_or_corrupt": "The file is blank or corrupt",
    "blank_page": "The document page is blank, so it could not be read",
    "pdf_encrypted": "The PDF is password protected",
    "pdf_no_pages": "The PDF has no pages",
    "pdf_error": "The file is corrupt or could not be opened",
    "image_error": "The file is corrupt or could not be opened",
}

_LEGAL_SUFFIXES = frozenset({
    "ltd", "limited", "pvt", "private", "inc", "incorporated", "llc", "llp", "plc",
    "corp", "corporation", "co", "company", "gmbh", "the",
})


def _name_tokens(name) -> list[str]:
    text = unicodedata.normalize("NFKC", str(name)).lower().replace(".", "").replace("&", " and ")
    return [t for t in re.split(r"[\W_]+", text) if t and t not in _LEGAL_SUFFIXES]


def _names_match(found, expected) -> bool:
    a, b = _name_tokens(found), _name_tokens(expected)
    if not a or not b:
        return True
    short, long = sorted(("".join(a), "".join(b)), key=len)
    if short == long:
        return True
    padded_a, padded_b = f" {' '.join(a)} ", f" {' '.join(b)} "
    return padded_a in padded_b or padded_b in padded_a


def _is_expired(metadata) -> bool:
    expiry = getattr(metadata, "expiry_date", None)
    return isinstance(expiry, date) and expiry < date.today()


class ValidationOrchestrator:

    def __init__(self):
        self.preprocessor = DocumentPreprocessor()
        self.relevance = RelevanceClassifier()
        self.authenticity = AuthenticityAnalyzer()
        self.extractor = MetadataExtractor()
        self.risk = RiskCalculator()

    def validate_document(self, document, validation) -> DocumentValidation:
        self._temp_files = []
        try:
            return self._validate_document(document, validation)
        finally:
            for path in self._temp_files:
                try:
                    os.remove(path)
                except OSError:
                    pass

    def _local_file_path(self, document) -> str:
        """
        A path on this machine for the document's file. With local storage it is
        the stored file. With R2 (hosting) the file is copied to a temp file,
        removed when the run ends, since the AI steps read it from disk.
        """
        if not document.file:
            return ""
        try:
            return document.file.path
        except NotImplementedError:
            pass
        suffix = os.path.splitext(document.file.name or "")[1].lower()
        fd, tmp_path = tempfile.mkstemp(suffix=suffix)
        self._temp_files.append(tmp_path)
        try:
            with os.fdopen(fd, "wb") as out, document.file.open("rb") as src:
                shutil.copyfileobj(src, out)
        except Exception as exc:  # missing object or storage error
            logger.error("orchestrator: could not fetch file document=%s — %s", document.id, exc)
            return ""
        return tmp_path

    def _validate_document(self, document, validation) -> DocumentValidation:
        logger.info("orchestrator: start document=%s validation=%s", document.id, validation.id)

        # The file this run is about; set by the task when it took the document
        if vars(validation).get("run_file_name") is None:
            validation.run_file_name = (
                type(document).objects.filter(pk=document.pk)
                .values_list("file", flat=True).first() or ""
            )

        if validation.status != "processing":
            validation.status = "processing"
            if not validation.started_at:
                validation.started_at = timezone.now()
            with self._guard(validation):
                validation.save(update_fields=["status", "started_at"])

        file_path = self._local_file_path(document)

        # ── Gate 1: local fast-fail (no Gemini cost) ────────────────────────
        passed, reason = gate_run(file_path)
        if not passed:
            logger.info("orchestrator: gate rejected document=%s reason=%s", document.id, reason)
            return self._fail(validation, "input_gate", f"rejected_by_gate:{reason}")

        # ── Preprocess ───────────────────────────────────────────────────────
        self._step(validation, "readability")
        ok, image_b64, err = self.preprocessor.process(file_path)
        if not ok:
            if err == "poppler_not_installed":
                raise AIServiceError(
                    err, "Document processing service unavailable, validation did not finish"
                )
            return self._fail(validation, "preprocessing", err)

        # ── Parallel: relevance + authenticity ──────────────────────────────
        self._step(validation, "relevance")
        rel_result, auth_result = self._parallel_classify(image_b64, validation, file_path)

        validation.is_relevant = rel_result.get("is_relevant", True)
        validation.detected_document_type = rel_result.get("document_type", "")
        validation.relevance_confidence = rel_result.get("confidence")

        validation.authenticity_score = auth_result.get("score")
        validation.authenticity_indicators = auth_result.get("indicators", [])
        validation.authenticity_red_flags = auth_result.get("red_flags", [])
        validation.readability_passed = True
        validation.readability_score = None
        validation.readability_issues = []

        with self._guard(validation):
            validation.save(update_fields=[
                "is_relevant", "detected_document_type", "relevance_confidence",
                "authenticity_score", "authenticity_indicators", "authenticity_red_flags",
                "readability_passed", "readability_score", "readability_issues",
            ])

        # Early exit: clearly irrelevant — skip extraction to save time and API cost
        if not validation.is_relevant and (rel_result.get("confidence") or 0) >= 70:
            logger.info(
                "orchestrator: early exit — irrelevant document=%s confidence=%.1f",
                document.id, rel_result.get("confidence", 0),
            )
            validation.overall_confidence = Decimal("20.0")
            validation.requires_manual_review = True
            validation.flagged_reason = "Document is not a carbon compliance document"
            with self._guard(validation):
                validation.save(update_fields=["overall_confidence", "requires_manual_review", "flagged_reason"])
                self._queue(validation, "high", "Not a compliance document")
            return self._complete(validation, document, metadata=None)

        # ── Extraction ───────────────────────────────────────────────────────
        self._step(validation, "extraction")
        ok, metadata, err = self.extractor.extract(image_b64, validation, file_path)
        if not ok:
            raise AIServiceError(f"extraction: {err}")

        # ── Confidence + flag decision ────────────────────────────────────────
        confidence = self._confidence(validation, metadata)
        validation.overall_confidence = confidence

        should_flag, flag_reason = self._flag_decision(validation, metadata)
        # An expired document needs a new upload, not a review
        if _is_expired(metadata):
            should_flag, flag_reason = False, "document_expired"
        validation.requires_manual_review = should_flag
        validation.flagged_reason = flag_reason
        with self._guard(validation):
            validation.save(update_fields=["overall_confidence", "requires_manual_review", "flagged_reason"])

            if should_flag:
                self._queue(validation, self._priority(validation), flag_reason)

        return self._complete(validation, document, metadata)

    # ── Helpers ──────────────────────────────────────────────────────────────

    def _parallel_classify(self, image_b64: str, validation, file_path: str) -> tuple[dict, dict]:
        rel_result = None
        auth_result = None

        pool = ThreadPoolExecutor(max_workers=2)
        try:
            f_rel = pool.submit(self.relevance.classify, image_b64, validation, file_path)
            f_auth = pool.submit(self.authenticity.analyze, image_b64, validation, file_path)

            for future in as_completed([f_rel, f_auth], timeout=_PARALLEL_TIMEOUT):
                ok, result, err = future.result()
                if not ok or result is None:
                    step = "relevance" if future is f_rel else "authenticity"
                    raise AIServiceError(f"{step}: {err}")
                if future is f_rel:
                    rel_result = result
                else:
                    auth_result = result

        except FuturesTimeout as exc:
            # Threads that didn't finish continue in the background — they may still
            # write audit log rows but cannot affect the validation result.
            logger.warning(
                "orchestrator: parallel classify timed out after %ds validation=%s "
                "rel_done=%s auth_done=%s",
                _PARALLEL_TIMEOUT,
                validation.id,
                rel_result is not None,
                auth_result is not None,
            )
            raise AIServiceError("parallel_classify_timeout") from exc
        except (AIServiceError, SoftTimeLimitExceeded):
            raise
        except Exception as exc:
            logger.error("orchestrator: parallel classify unexpected error — %s", exc)
            raise AIServiceError(str(exc)) from exc
        finally:
            # Non-blocking — if threads are still running we let them finish in the
            # background rather than blocking the Celery task waiting for them.
            pool.shutdown(wait=False)

        return rel_result, auth_result

    def _confidence(self, validation, metadata) -> Decimal:
        score = 0.0
        relevance = (
            float(validation.relevance_confidence)
            if validation.relevance_confidence is not None else 60.0
        )
        authenticity = (
            float(validation.authenticity_score)
            if validation.authenticity_score is not None else 60.0
        )
        score += relevance * 0.30
        score += authenticity * 0.30

        if metadata:
            fields = [
                metadata.co2_extraction_confidence,
                metadata.issue_date_confidence,
                metadata.expiry_date_confidence,
                metadata.issuing_authority_confidence,
            ]
            values = [float(f) for f in fields if f is not None]
            avg_extraction = sum(values) / len(values) if values else 30.0
        else:
            avg_extraction = 30.0

        score += avg_extraction * 0.40
        return Decimal(str(round(score, 2)))

    def _flag_decision(self, validation, metadata) -> tuple[bool, str]:
        reasons = []

        conf = float(validation.overall_confidence or 0)
        if conf < MIN_AUTO_APPROVE_CONFIDENCE:
            reasons.append(f"low_confidence:{conf:.1f}")

        red_flags = validation.authenticity_red_flags or []
        if len(red_flags) >= 2:
            reasons.append(f"authenticity_red_flags:{','.join(red_flags[:3])}")

        if validation.is_relevant is False:
            reasons.append("irrelevant_document")

        if metadata and metadata.expiry_date:
            if metadata.expiry_date < date.today():
                reasons.append("document_expired")

        requested = validation.document.document_type.name
        detected = validation.detected_document_type
        if (
            requested in VALID_DOCUMENT_TYPES
            and detected in VALID_DOCUMENT_TYPES
            and requested != detected
            and not any({requested, detected} <= group for group in _EQUIVALENT_TYPES)
        ):
            reasons.append("document_type_mismatch")

        raw = getattr(metadata, "raw_extracted_data", None)
        has_content = isinstance(raw, dict)
        is_emission = detected in _EMISSION_TYPES or (has_content and requested in _EMISSION_TYPES)

        if metadata and metadata.co2_value is None and is_emission:
            reasons.append("missing_co2_value")

        if has_content:
            reasons.extend(self._content_reasons(validation, metadata, raw, is_emission))

        if metadata and metadata.co2_value is not None:
            try:
                threshold = self.risk._get_threshold(validation.document.vendor.industry)
                co2 = to_tonnes(metadata.co2_value, metadata.co2_unit)
                if co2 is not None and co2 > threshold.high_threshold:
                    reasons.append(f"exceeds_emission_threshold:{co2}")
            except Exception:
                logger.warning(
                    "orchestrator: emission threshold check failed validation=%s",
                    validation.id, exc_info=True,
                )

        if reasons:
            return True, ";".join(reasons)
        return False, ""

    def _content_reasons(self, validation, metadata, raw: dict, is_emission: bool) -> list[str]:
        issues = list(raw.get("issues") or [])
        reasons = list(issues)

        vendor_name = raw.get("vendor_name")
        if not vendor_name:
            reasons.append("missing_vendor_name")
        elif not _names_match(vendor_name, validation.document.vendor.name):
            reasons.append("vendor_name_mismatch")

        if not metadata.issuing_authority:
            reasons.append("missing_issuing_authority")

        if not metadata.issue_date and not {"invalid_issue_date", "future_issue_date"} & set(issues):
            reasons.append("missing_issue_date")

        if metadata.co2_value is not None and not metadata.co2_unit:
            reasons.append("unknown_co2_unit")

        if is_emission and not raw.get("reporting_period"):
            reasons.append("missing_reporting_period")

        return reasons

    def _priority(self, validation) -> str:
        red_flags = validation.authenticity_red_flags or []
        if len(red_flags) >= 3:
            return "high"
        conf = float(validation.overall_confidence or 0)
        if conf < 40:
            return "high"
        if conf < MIN_AUTO_APPROVE_CONFIDENCE:
            return "medium"
        return "low"

    def _guard(self, validation):
        return current_run(validation.document_id, validation.run_file_name)

    def _queue(self, validation, priority: str, reason: str):
        try:
            # A resolved review belongs to an earlier run and must not suppress a new one
            if not ManualReviewQueue.objects.filter(
                document_validation=validation, status__in=("pending", "in_progress"),
            ).exists():
                with transaction.atomic():
                    ManualReviewQueue.objects.create(
                        document_validation=validation, priority=priority, reason=reason[:255],
                    )
        except Exception as exc:
            logger.error(
                "orchestrator: review queue insert failed validation=%s — %s",
                validation.id, exc,
            )
            return  

    def _step(self, validation, step: str):
        try:
            with self._guard(validation):
                validation.current_step = step
                validation.save(update_fields=["current_step"])
        except StaleRun:
            raise
        except Exception as exc:
            logger.warning("orchestrator: step save failed step=%s — %s", step, exc)

    def _complete(self, validation, document, metadata) -> DocumentValidation:
        completed_at = timezone.now()
        elapsed = self._elapsed(validation.started_at, completed_at)

        try:
            with self._guard(validation):
                validation.status = "completed"
                validation.current_step = "completed"
                validation.completed_at = completed_at
                validation.total_processing_time_seconds = elapsed
                validation.save(update_fields=[
                    "status", "current_step", "completed_at", "total_processing_time_seconds"
                ])

                was_expired = document.status == "expired"
                document.status = "flagged" if validation.requires_manual_review else "valid"
                if _is_expired(metadata):
                    document.status = "expired"
                changed = ["status"]

                if metadata and metadata.expiry_date:
                    document.expiry_date = metadata.expiry_date
                    changed.append("expiry_date")

                document.save(update_fields=changed)

                if document.status == "expired" and not was_expired:
                    log_action(
                        action="document_expired",
                        entity_type="Document",
                        entity_id=str(document.id),
                        organization=document.vendor.organization,
                        actor=SYSTEM,
                        details={
                            "vendor_id": str(document.vendor_id),
                            "expiry_date": str(document.expiry_date),
                        },
                    )

        except StaleRun:
            raise
        except Exception as exc:
            logger.error("orchestrator: complete save failed document=%s — %s", document.id, exc)

        try:
            self.risk.calculate(document.vendor)
        except Exception as exc:
            logger.warning(
                "orchestrator: risk calc failed document=%s — %s", document.id, exc
            )

        logger.info(
            "orchestrator: done document=%s confidence=%.1f flagged=%s elapsed=%ss",
            document.id,
            float(validation.overall_confidence or 0),
            validation.requires_manual_review,
            elapsed,
        )
        return validation

    def _fail(self, validation, step: str, error: str | None) -> DocumentValidation:
        logger.error(
            "orchestrator: fail validation=%s step=%s error=%s", validation.id, step, error
        )
        completed_at = timezone.now()
        code = str(error or "").removeprefix("rejected_by_gate:").split(":")[0]
        reason = _FAILURE_REASONS.get(code, "The file could not be read")
        try:
            with self._guard(validation):
                validation.status = "failed"
                validation.current_step = step
                validation.error_message = str(error or "")[:1000]
                validation.completed_at = completed_at
                validation.requires_manual_review = True
                # The code is matched by the public upload page, the sentence is for people
                validation.flagged_reason = f"failed_at:{step};{reason}"
                validation.total_processing_time_seconds = self._elapsed(
                    validation.started_at, completed_at
                )
                validation.save()

                self._queue(validation, "high", reason)

                try:
                    validation.document.status = "invalid"
                    validation.document.save(update_fields=["status"])
                except Exception as exc:
                    logger.error("orchestrator: document status update failed — %s", exc)

            try:
                self.risk.calculate(validation.document.vendor)
            except Exception as exc:
                logger.warning(
                    "orchestrator: risk calc failed (fail path) validation=%s — %s",
                    validation.id, exc,
                )

        except StaleRun:
            raise
        except Exception as exc:
            logger.error(
                "orchestrator: fail save itself failed validation=%s — %s", validation.id, exc
            )

        return validation

    @staticmethod
    def _elapsed(started_at, completed_at) -> int | None:
        try:
            if started_at and completed_at:
                return int((completed_at - started_at).total_seconds())
        except Exception:
            pass
        return None