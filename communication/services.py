import hashlib
import logging
import secrets
from datetime import timedelta

from django.conf import settings
from django.core import signing
from django.core.cache import cache
from django.core.mail import send_mail
from django.utils import timezone

logger = logging.getLogger(__name__)

WS_TICKET_TTL_SECONDS = 30
CHAT_SESSION_LIFETIME = timedelta(hours=8)
_SESSION_SALT = "communication.chat-session"


def _ticket_key(ticket):
    return "chat_ws_ticket:" + hashlib.sha256(ticket.encode()).hexdigest()


def issue_ws_ticket(user, vendor):
    ticket = secrets.token_urlsafe(32)
    cache.set(
        _ticket_key(ticket),
        {"user_id": str(user.pk), "vendor_id": str(vendor.pk)},
        WS_TICKET_TTL_SECONDS,
    )
    return ticket


def redeem_ws_ticket(ticket):
    """Return the ticket's binding once; None if unknown, expired or already used."""
    key = _ticket_key(ticket)
    data = cache.get(key)
    # delete() is True for only one of two concurrent redemptions
    if data is None or not cache.delete(key):
        return None
    return data


def issue_session_secret(chat_token):
    """Return (secret, expires_at). '~' replaces ':' to be a legal subprotocol."""
    secret = signing.dumps(str(chat_token.pk), salt=_SESSION_SALT).replace(":", "~")
    expires_at = min(timezone.now() + CHAT_SESSION_LIFETIME, chat_token.expires_at)
    return secret, expires_at


def verify_session_secret(secret, chat_token):
    """Check signature, age and binding. Link validity is checked by the caller."""
    if not secret:
        return False
    try:
        value = signing.loads(
            secret.replace("~", ":"), salt=_SESSION_SALT,
            max_age=CHAT_SESSION_LIFETIME,
        )
    except signing.BadSignature:
        return False
    return value == str(chat_token.pk)


def send_chat_invitation(chat_token):
    frontend_base = getattr(settings, 'FRONTEND_URL', 'http://localhost:5173')
    chat_url = f"{frontend_base}/vendor-chat/{chat_token.token}"

    subject = f"Secure Chat Invitation — {chat_token.vendor.name}"
    body = f"""Hello,

You have been invited to a secure chat session regarding compliance documentation for {chat_token.vendor.name}.

STEP 1 — Click your chat link:
{chat_url}

STEP 2 — Enter this verification code when prompted:

    ┌──────────────────┐
    │   Code: {chat_token.otp_code}     │
    └──────────────────┘

This code is valid for the lifetime of the chat link (72 hours).

Do not share this link or code with anyone. This is a private, encrypted channel.

Regards,
CarbonSentry Compliance Team
""".strip()

    try:
        send_mail(
            subject=subject,
            message=body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[chat_token.sent_to_email],
            fail_silently=False,
        )
        logger.info(
            "Chat invitation sent | vendor=%s token=%s",
            chat_token.vendor.id, str(chat_token.token)[:8],
        )
        return True
    except Exception as exc:
        # SMTP error text and tracebacks can carry the recipient address
        logger.error(
            "Chat invitation failed | vendor=%s error=%s",
            chat_token.vendor.id, type(exc).__name__,
        )
        return False