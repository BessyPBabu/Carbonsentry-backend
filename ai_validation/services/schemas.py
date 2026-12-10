import math
import re
from typing import Optional

from pydantic import BaseModel, Field, field_validator

from .units import normalize_co2_unit

# 1,250 / 1,250,000.5 / 1,23,456 — any other use of a comma is ambiguous
_GROUPED_NUMBER = re.compile(r"^-?\d{1,3}(,\d{2,3})*,\d{3}(\.\d+)?$")
_NULL_WORDS = frozenset({"", "null", "none", "n/a"})


def _text(value) -> str:
    text = "" if value is None else str(value).strip()
    return "" if text.lower() in _NULL_WORDS else text


def _confidence(value) -> float:
    try:
        number = float(str(value).strip().rstrip("%"))
    except ValueError:
        return 0.0
    return 0.0 if math.isnan(number) else max(0.0, min(100.0, number))


def _items(value) -> list:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    return [str(item) for item in value if item is not None]


class RelevanceOutput(BaseModel):
    is_relevant: bool = Field(description="True if document relates to carbon, emissions, or sustainability")
    document_type: str = Field(description="Closest matching type from the valid list")
    confidence: float
    indicators: list[str] = Field(default_factory=list)

    @field_validator("document_type", mode="before")
    @classmethod
    def strip_none(cls, v):
        return _text(v)

    @field_validator("confidence", mode="before")
    @classmethod
    def clamp(cls, v):
        return _confidence(v)

    @field_validator("indicators", mode="before")
    @classmethod
    def limit(cls, v):
        return _items(v)[:5]


class AuthenticityOutput(BaseModel):
    score: float = Field(description="50 to 100; 50 minimum — digital PDFs are legitimate")
    indicators: list[str] = Field(default_factory=list)
    red_flags: list[str] = Field(default_factory=list)

    @field_validator("score")
    @classmethod
    def clamp(cls, v):
        if math.isnan(v):
            raise ValueError("score is not a number")
        return max(50.0, min(100.0, float(v)))

    @field_validator("indicators", "red_flags", mode="before")
    @classmethod
    def limit(cls, v):
        return _items(v)[:10]


class MetadataOutput(BaseModel):
    co2_value: Optional[float] = Field(None)
    co2_unit: str = Field(default="")
    co2_confidence: float = Field(default=0)

    issue_date: Optional[str] = Field(None)
    issue_date_confidence: float = Field(default=0)

    expiry_date: Optional[str] = Field(None)
    expiry_date_confidence: float = Field(default=0)

    issuing_authority: str = Field(default="")
    issuing_authority_confidence: float = Field(default=0)

    certificate_number: str = Field(default="")
    verification_standard: str = Field(default="")

    vendor_name: str = Field(default="")
    reporting_period: str = Field(default="")

    @field_validator("co2_value", mode="before")
    @classmethod
    def parse_number(cls, v):
        if v is None:
            return None
        if not isinstance(v, str):
            return v
        text = _text(v)
        if not text:
            return None
        if _GROUPED_NUMBER.match(text):
            text = text.replace(",", "")
        try:
            return float(text)
        except ValueError:
            # Kept as NaN so the validator rejects this value alone and flags it
            return math.nan

    @field_validator("issue_date", "expiry_date", mode="before")
    @classmethod
    def optional_text(cls, v):
        return _text(v) or None

    @field_validator("co2_confidence", "issue_date_confidence", "expiry_date_confidence",
                     "issuing_authority_confidence", mode="before")
    @classmethod
    def clamp(cls, v):
        return _confidence(v)

    @field_validator("co2_unit", mode="before")
    @classmethod
    def normalise_unit(cls, v):
        return normalize_co2_unit(v)

    @field_validator("issuing_authority", "certificate_number", "verification_standard",
                     "vendor_name", "reporting_period", mode="before")
    @classmethod
    def strip_none(cls, v):
        return _text(v)
