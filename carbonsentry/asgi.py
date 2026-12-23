import os

from channels.auth import AuthMiddlewareStack
from channels.routing import ProtocolTypeRouter, URLRouter
from channels.security.websocket import OriginValidator
from django.conf import settings
from django.core.asgi import get_asgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'carbonsentry.settings')


django_asgi_app = get_asgi_application()

from communication.routing import websocket_urlpatterns

application = ProtocolTypeRouter({
    'http': django_asgi_app,
    # The frontend runs on its own domain when hosted (Vercel), so the
    # browser Origin is checked against the CORS origins as well as the hosts.
    'websocket': OriginValidator(
        AuthMiddlewareStack(
            URLRouter(websocket_urlpatterns)
        ),
        settings.WEBSOCKET_ALLOWED_ORIGINS,
    ),
})