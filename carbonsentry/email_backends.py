"""
Sends Django email through Brevo's HTTPS API instead of SMTP.

Render's free web services block the SMTP ports (25, 465, 587), so on Render set
EMAIL_BACKEND=carbonsentry.email_backends.BrevoEmailBackend and BREVO_API_KEY.
Everything that calls send_mail() keeps working unchanged.
"""
import base64
import logging
from email.utils import parseaddr

import httpx
from django.conf import settings
from django.core.mail.backends.base import BaseEmailBackend

logger = logging.getLogger("carbonsentry.email")

BREVO_SEND_URL = "https://api.brevo.com/v3/smtp/email"


def _address(value):
    name, email = parseaddr(value)
    entry = {"email": email}
    if name:
        entry["name"] = name[:70]
    return entry


class BrevoEmailBackend(BaseEmailBackend):
    def __init__(self, fail_silently=False, **kwargs):
        super().__init__(fail_silently=fail_silently, **kwargs)
        self.api_key = getattr(settings, "BREVO_API_KEY", "")
        self.timeout = getattr(settings, "EMAIL_TIMEOUT", None) or 10

    def send_messages(self, email_messages):
        if not email_messages:
            return 0
        if not self.api_key:
            if self.fail_silently:
                return 0
            raise ValueError("BREVO_API_KEY is not set")

        sent = 0
        with httpx.Client(timeout=self.timeout) as client:
            for message in email_messages:
                try:
                    response = client.post(
                        BREVO_SEND_URL,
                        headers={"api-key": self.api_key, "accept": "application/json"},
                        json=self._payload(message),
                    )
                    response.raise_for_status()
                    sent += 1
                except httpx.HTTPError as exc:
                    # Never log the message body: it can hold links with tokens
                    reason = (exc.response.status_code if isinstance(exc, httpx.HTTPStatusError)
                              else type(exc).__name__)
                    logger.error("Brevo send failed: %s", reason)
                    if not self.fail_silently:
                        raise
        return sent

    def _payload(self, message):
        payload = {
            "sender": _address(message.from_email or settings.DEFAULT_FROM_EMAIL),
            "to": [_address(a) for a in message.to],
            "subject": message.subject,
        }
        if message.cc:
            payload["cc"] = [_address(a) for a in message.cc]
        if message.bcc:
            payload["bcc"] = [_address(a) for a in message.bcc]
        if message.reply_to:
            payload["replyTo"] = _address(message.reply_to[0])

        html = None
        if message.content_subtype == "html":
            html = message.body
        else:
            payload["textContent"] = message.body
        for content, mimetype in getattr(message, "alternatives", []) or []:
            if mimetype == "text/html":
                html = content
        if html:
            payload["htmlContent"] = html

        attachments = []
        for attachment in message.attachments:
            if isinstance(attachment, tuple) or hasattr(attachment, "filename"):
                filename, content, _mimetype = attachment
                if isinstance(content, str):
                    content = content.encode()
                attachments.append({
                    "name": filename,
                    "content": base64.b64encode(content).decode(),
                })
        if attachments:
            payload["attachment"] = attachments
        return payload
