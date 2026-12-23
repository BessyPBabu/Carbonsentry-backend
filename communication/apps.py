import logging
import re

from django.apps import AppConfig

# Keeps the first 8 characters of a chat or upload link token in a request path
_LINK_TOKEN = re.compile(
    r"(/(?:communication/(?:validate|vendor-history)|vendors/upload)/[^/\s'\"?]{8})[^/\s'\"?]+"
)
# WebSocket tickets and chat tokens passed as query parameters
_QUERY_TOKEN = re.compile(r"([?&](?:ticket|chat_token)=)[^&\s'\"]*")


def _redact(value):
    if not isinstance(value, str):
        return value
    return _QUERY_TOKEN.sub(r"\1REDACTED", _LINK_TOKEN.sub(r"\1", value))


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
            if _LINK_TOKEN.search(text) or _QUERY_TOKEN.search(text):
                record.request = _redact(text)
        return True


class CommunicationConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'communication'

    def ready(self):
        import communication.signals

        # django.channels.server is the access log of Daphne's runserver.
        # Hosted, there is no nginx to redact URLs, so these filters are the
        # only thing keeping link tokens out of the logs.
        for name in ("django.request", "django.server", "django.channels.server", "daphne"):
            logging.getLogger(name).addFilter(RedactChatLinkTokens())  