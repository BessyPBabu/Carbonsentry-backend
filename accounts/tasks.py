"""
All account email goes through Celery. Tokens and temporary passwords are
generated here so they never travel through the broker.
"""
import logging

from celery import shared_task
from django.db import transaction
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from audit_logs.context import SYSTEM
from audit_logs.services import log_action

from .models import Organization, User
from .utils.email_verification import (
    generate_verification_token,
    hash_token,
    send_account_exists_email,
    send_forgot_password_email,
    send_organization_verification_email,
    send_password_reset_email,
    send_user_welcome_email,
)
from .utils.passwords import generate_temp_password
from .utils.tokens import account_token_generator, blacklist_user_tokens

logger = logging.getLogger("accounts.tasks")


def enqueue(task, *args):
    """Queue a task; a broker outage is logged instead of failing the request."""
    try:
        task.delay(*args)
        return True
    except Exception:
        logger.exception("email_enqueue_failed | task=%s", task.name)
        return False


def set_email_status(user_id, value):
    User.objects.filter(pk=user_id).update(email_status=value)


def _start_invite(user):
    """A new invite_sent_at invalidates every earlier set-password link."""
    user.invite_sent_at = timezone.now()
    user.email_status = User.EmailStatus.QUEUED
    user.save(update_fields=["invite_sent_at", "email_status", "updated_at"])


def _uid(user):
    return urlsafe_base64_encode(force_bytes(user.id))


def _log_email(email_type, recipient, organization, entity):
    """Record a sent account email; never the link or password it carried."""
    log_action(
        action="email_sent",
        entity_type=type(entity).__name__,
        entity_id=str(entity.pk),
        organization=organization,
        actor=SYSTEM,
        details={"email_type": email_type, "recipient": recipient},
    )


def _deliver_invite(user):
    sent = send_user_welcome_email(user, account_token_generator.make_token(user), _uid(user))
    set_email_status(user.pk, User.EmailStatus.SENT if sent else User.EmailStatus.FAILED)
    if sent:
        _log_email("invite", user.email, user.organization, user)


def queue_invite(user):
    _start_invite(user)
    if not enqueue(send_invite_email_task, str(user.pk)):
        set_email_status(user.pk, User.EmailStatus.FAILED)


def queue_temp_password(user):
    set_email_status(user.pk, User.EmailStatus.QUEUED)
    if not enqueue(send_temp_password_task, str(user.pk)):
        set_email_status(user.pk, User.EmailStatus.FAILED)


@shared_task(ignore_result=True)
def send_invite_email_task(user_id):
    user = User.objects.filter(pk=user_id, role=User.Role.PENDING, is_active=True).first()
    if user:
        _deliver_invite(user)


@shared_task(ignore_result=True)
def send_temp_password_task(user_id):
    user = User.objects.filter(pk=user_id).first()
    if not user:
        return
    if not user.is_active:
        set_email_status(user.pk, User.EmailStatus.FAILED)
        return

    temp_password = generate_temp_password()
    # Save only after a successful send, so a failure keeps the old password
    if not send_password_reset_email(user, temp_password):
        set_email_status(user.pk, User.EmailStatus.FAILED)
        return

    user.set_password(temp_password)
    user.must_change_password = True
    user.email_status = User.EmailStatus.SENT
    with transaction.atomic():
        user.save(update_fields=["password", "must_change_password", "email_status", "updated_at"])
        blacklist_user_tokens(user)
    _log_email("temporary_password", user.email, user.organization, user)


@shared_task(ignore_result=True)
def send_forgot_password_task(email, client_ip=None):
    user = User.objects.filter(email=email, is_active=True).first()
    if not user:
        return
    log_action(
        action="password_reset_requested",
        entity_type="User",
        entity_id=str(user.pk),
        organization=user.organization,
        actor=SYSTEM,
        ip=client_ip,
        details={"target_email": user.email},
    )
    if user.role == User.Role.PENDING:
        _start_invite(user)
        _deliver_invite(user)
        return
    if send_forgot_password_email(user, account_token_generator.make_token(user), _uid(user)):
        _log_email("password_reset", user.email, user.organization, user)


def _send_verification(organization):
    token = generate_verification_token()
    organization.email_verification_token = hash_token(token)
    organization.email_verification_sent_at = timezone.now()
    organization.save(update_fields=["email_verification_token", "email_verification_sent_at"])
    sent = send_organization_verification_email(organization, token)
    if sent:
        _log_email("verification", organization.primary_email, organization, organization)
    logger.info("org.verification_email | org_id=%s email_sent=%s", organization.id, sent)


@shared_task(ignore_result=True)
def send_verification_email_task(organization_id):
    organization = Organization.objects.filter(pk=organization_id, is_verified=False).first()
    if organization:
        _send_verification(organization)


@shared_task(ignore_result=True)
def resend_verification_email_task(email):
    admin = User.objects.select_related("organization").filter(
        email=email,
        role=User.Role.ADMIN,
        organization__is_verified=False,
    ).first()
    if admin:
        _send_verification(admin.organization)


@shared_task(ignore_result=True)
def send_account_exists_email_task(email):
    if send_account_exists_email(email):
        user = User.objects.select_related("organization").filter(email=email).first()
        if user:
            _log_email("account_exists", email, user.organization, user)
