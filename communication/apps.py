import logging
import re

from django.apps import AppConfig

# Keeps the first 8 characters of a chat link token in a request path
_LINK_TOKEN = re.compile(
    r"(/communication/(?:validate|vendor-history)/[^/\s'\"?]{8})[^/\s'\"?]+"
)


def _redact(value):
    return _LINK_TOKEN.sub(r"\1", value) if isinstance(value, str) else value


class RedactChatLinkTokens(logging.Filter):
    def filter(self, record):
        record.msg = _redact(record.msg)
        if isinstance(record.args, dict):
            record.args = {k: _redact(v) for k, v in record.args.items()}
        elif record.args:
            record.args = tuple(_redact(a) for a in record.args)
        request = getattr(record, "request", None)
        if request is not None:
            # Swap in redacted text; the live request object is left alone
            text = repr(request)
            if _LINK_TOKEN.search(text):
                record.request = _redact(text)
        return True


class CommunicationConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'communication'

    def ready(self):
        import communication.signals

        # django.channels.server is the access log of Daphne's runserver
        for name in ("django.request", "django.server", "django.channels.server"):
            logging.getLogger(name).addFilter(RedactChatLinkTokens())  