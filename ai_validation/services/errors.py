class AIServiceError(Exception):
    """A server-side fault stopped the analysis; the document was not judged."""

    def __init__(self, detail, reason="AI service unavailable, validation did not finish"):
        super().__init__(detail)
        self.reason = reason
