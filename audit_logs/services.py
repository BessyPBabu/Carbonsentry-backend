import ipaddress
import logging

from django.conf import settings
from django.db import transaction

from .context import current_ip, current_request, is_automatic
from .models import AuditLog

logger = logging.getLogger(__name__)

# Whitelist of valid action values - must match AuditLog.ACTION_CHOICES keys exactly
_VALID_ACTIONS = {c[0] for c in AuditLog.ACTION_CHOICES}


def log_action(
    action: str,
    entity_type: str = '',
    entity_id: str = '',
    details: dict = None,
    actor=None,
    organization=None,
    request=None,
    ip: str = None,
):
    """
    Safe audit log writer. Never raises — logs a warning if it fails.

    actor: a user, or context.SYSTEM / context.AI for work no user performed.
    Without an actor, the user and IP come from request (or the current one).
    SYSTEM / AI entries carry an IP only if request or ip is passed explicitly.
    """
    try:
        automatic      = is_automatic(actor)
        resolved_actor = None if automatic else actor
        resolved_org   = organization

        if request is None and not automatic:
            request = current_request()

        if resolved_actor is None and not automatic and request is not None:
            user = getattr(request, 'user', None)
            # A signed-in user of another organization is not the actor
            if user is not None and user.is_authenticated and (
                organization is None or user.organization_id == organization.pk
            ):
                resolved_actor = user

        details = dict(details or {})
        if resolved_actor is not None:
            if resolved_org is None:
                resolved_org = getattr(resolved_actor, 'organization', None)
            # Keeps the identity readable after the account is deleted
            details.update(actor_identity(resolved_actor))

        if ip is None:
            if request is not None:
                ip = _get_ip(request)
            elif not automatic:
                ip = current_ip()

        # Warn but still save with a fallback action if action is invalid
        if action not in _VALID_ACTIONS:
            logger.warning(
                "log_action: unknown action '%s' — saving anyway. "
                "Add it to AuditLog.ACTION_CHOICES and run migrations.",
                action,
            )

        # Savepoint: a failed insert must not poison the caller's transaction
        with transaction.atomic():
            AuditLog.objects.create(
                organization=resolved_org,
                actor=resolved_actor,
                action=action,
                entity_type=entity_type,
                entity_id=str(entity_id),
                details=details,
                ip_address=ip,
            )

    except Exception:
        logger.exception(
            "log_action: FAILED — action=%s entity=%s:%s",
            action, entity_type, entity_id,
        )


def actor_identity(user) -> dict:
    return {'actor_email': user.email, 'actor_name': user.full_name or user.email}


def _parse_ip(value):
    try:
        address = ipaddress.ip_address(str(value or '').strip())
    except ValueError:
        return None
    return getattr(address, 'ipv4_mapped', None) or address


def _is_trusted_proxy(address) -> bool:
    for entry in getattr(settings, 'TRUSTED_PROXIES', []):
        try:
            if address in ipaddress.ip_network(entry, strict=False):
                return True
        except ValueError:
            logger.warning("TRUSTED_PROXIES: ignoring invalid entry %r", entry)
    return False


def client_ip(remote_addr, forwarded_for) -> str | None:
    """
    The peer address, unless the peer is a trusted proxy: then the rightmost
    X-Forwarded-For entry, which that proxy appended (one proxy hop).
    """
    remote = _parse_ip(remote_addr)
    if remote is None:
        return None
    if forwarded_for and _is_trusted_proxy(remote):
        forwarded = _parse_ip(forwarded_for.split(',')[-1])
        if forwarded is not None:
            return str(forwarded)
    return str(remote)


def _get_ip(request) -> str | None:
    try:
        return client_ip(
            request.META.get('REMOTE_ADDR'),
            request.META.get('HTTP_X_FORWARDED_FOR', ''),
        )
    except Exception:
        return None


def scope_ip(scope) -> str | None:
    """client_ip for a WebSocket connection scope."""
    peer = scope.get('client') or [None]
    forwarded = ','.join(
        value.decode('latin-1')
        for name, value in scope.get('headers') or []
        if name == b'x-forwarded-for'
    )
    return client_ip(peer[0], forwarded)
