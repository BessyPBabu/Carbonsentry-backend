import re


def error_category(error, default="read_error") -> str:
    """The error's short code; free text (file paths, provider messages) is dropped."""
    head, _, tail = str(error or "").partition(":")
    if head == "rejected_by_gate":
        return f"rejected_by_gate:{error_category(tail, default)}"
    return head if re.fullmatch(r"[a-z0-9_]+", head) else default


class AIServiceError(Exception):
    """A server-side fault stopped the analysis; the document was not judged."""

    def __init__(self, detail, reason="AI service unavailable, validation did not finish"):
        super().__init__(detail)
        self.reason = reason
