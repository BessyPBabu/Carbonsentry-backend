"""Who is behind the current request, for audit entries written without one."""
from contextlib import contextmanager
from contextvars import ContextVar


class _Automatic:
    """Actor marker for work no user performed; never replaced by the request user."""

    def __init__(self, label):
        self.label = label

    def __repr__(self):
        return self.label


SYSTEM = _Automatic("system")
AI = _Automatic("AI")

# (request, ip): HTTP requests set the first, WebSocket handlers the second
_client = ContextVar("audit_client", default=(None, None))


def is_automatic(actor):
    return isinstance(actor, _Automatic)


def current_request():
    return _client.get()[0]


def current_ip():
    return _client.get()[1]


@contextmanager
def client_context(request=None, ip=None):
    token = _client.set((request, ip))
    try:
        yield
    finally:
        _client.reset(token)


class AuditContextMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        with client_context(request=request):
            return self.get_response(request)
