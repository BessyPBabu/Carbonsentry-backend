import logging
from django.db import transaction
from django.utils import timezone
from django.utils.http import urlsafe_base64_decode
from django.utils.encoding import force_str
from rest_framework import serializers

from .models import Organization, User
from .utils.passwords import validate_strong_password, check_password_policy
from .utils.tokens import account_token_generator, blacklist_user_tokens, placeholder_password_hash
from .utils.validators import (
    validate_organization_name,
    validate_full_name,
    validate_industry,
    validate_country,
)
from .tasks import (
    enqueue,
    queue_invite,
    send_account_exists_email_task,
    send_verification_email_task,
)

logger = logging.getLogger("accounts.serializers")


def _confirm_role(user):
    """confirm_role() that records the change once the caller has saved it."""
    previous = user.role
    user.confirm_role()

    def record():
        from audit_logs.services import log_action

        if user.role == previous:
            return
        log_action(
            action="user_role_confirmed",
            entity_type="User",
            entity_id=str(user.id),
            organization=user.organization,
            actor=user,
            details={
                "target_email": user.email,
                "changes": {"role": {"before": previous, "after": user.role}},
            },
        )

    return record


class OrganizationRegisterSerializer(serializers.ModelSerializer):
    admin_email = serializers.EmailField(write_only=True)
    password    = serializers.CharField(write_only=True)

    class Meta:
        model  = Organization
        fields = ["name", "industry", "country", "admin_email", "password"]

    def validate_name(self, value):
        value = validate_organization_name(value)
        if Organization.objects.filter(name__iexact=value).exists():
            raise serializers.ValidationError("Organization name already exists")
        return value

    def validate_industry(self, value):
        return validate_industry(value)

    def validate_country(self, value):
        return validate_country(value)

    def validate_admin_email(self, value):
        return value.lower().strip()

    def validate_password(self, value):
        validate_strong_password(value)
        return value

    def validate(self, data):
        check_password_policy(data["password"], User(email=data["admin_email"]), "password")
        return data

    def create(self, validated_data):
        admin_email = validated_data.pop("admin_email")
        password    = validated_data.pop("password")

        existing = User.objects.filter(email=admin_email).exists()

        try:
            with transaction.atomic():
                # An existing account must not be revealed: the name is reserved
                # either way, by a placeholder organization with no users.
                organization = Organization.objects.create(
                    primary_email=admin_email,
                    is_verified=False,
                    reserved_password=placeholder_password_hash(admin_email, password) if existing else "",
                    **validated_data,
                )
                if not existing:
                    admin = User.objects.create_user(
                        email=admin_email,
                        password=password,
                        role=User.Role.ADMIN,
                        organization=organization,
                        is_active=False,
                    )
        except Exception as exc:
            logger.exception("organization_registration_failed | reason=%s", str(exc))
            raise serializers.ValidationError("Organization registration failed")

        if existing:
            enqueue(send_account_exists_email_task, admin_email)
        else:
            from audit_logs.services import log_action

            log_action(
                action="user_created",
                entity_type="User",
                entity_id=str(admin.id),
                organization=organization,
                actor=admin,
                details={"new_user_email": admin.email, "new_user_role": admin.role},
            )
            enqueue(send_verification_email_task, str(organization.id))
        logger.info("organization_registered | org_id=%s", organization.id)
        return organization


class OrganizationUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model        = Organization
        fields       = ["name", "industry", "country", "primary_email"]
        read_only_fields = ["primary_email"]

    def validate_name(self, value):
        value = validate_organization_name(value)
        qs = Organization.objects.filter(name__iexact=value)
        if self.instance:
            qs = qs.exclude(id=self.instance.id)
        if qs.exists():
            raise serializers.ValidationError("Organization name already exists")
        return value

    def validate_industry(self, value):
        return validate_industry(value)

    def validate_country(self, value):
        return validate_country(value)


class UserListSerializer(serializers.ModelSerializer):
    status = serializers.SerializerMethodField()

    class Meta:
        model  = User
        fields = [
            "id", "full_name", "email", "role", "intended_role", "email_status",
            "status", "created_at", "last_login",
        ]

    def get_status(self, obj):
        return "active" if obj.is_active else "inactive"


class AddUserSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, required=False)

    class Meta:
        model  = User
        fields = ["full_name", "email", "role", "password", "intended_role", "email_status"]
        read_only_fields = ["intended_role", "email_status"]

    def validate_full_name(self, value):
        return validate_full_name(value)

    def validate_role(self, value):
        if value not in [User.Role.OFFICER, User.Role.VIEWER]:
            raise serializers.ValidationError("Only 'officer' or 'viewer' roles can be assigned here")
        return value

    def validate_email(self, value):
        value = value.lower().strip()
        if User.objects.filter(email=value).exists():
            raise serializers.ValidationError("Email already exists")
        return value

    def validate(self, data):
        if data.get("password"):
            candidate = User(email=data.get("email", ""), full_name=data.get("full_name", ""))
            check_password_policy(data["password"], candidate, "password")
        return data

    def create(self, validated_data):
        from audit_logs.services import log_action

        request      = self.context["request"]
        organization = request.user.organization
        password     = validated_data.pop("password", None)

        try:
            user = User.objects.create_user(
                organization=organization,
                password=password,
                must_change_password=True,
                email=validated_data.pop("email"),
                full_name=validated_data.get("full_name", ""),
                role=User.Role.PENDING,
                intended_role=validated_data.get("role"),
                is_active=True,
            )

            queue_invite(user)
            user.refresh_from_db(fields=["email_status"])

            logger.info(
                "user_created | user_id=%s intended_role=%s org_id=%s by=%s email_status=%s",
                user.id, user.intended_role, organization.id, request.user.email, user.email_status,
            )

            # Audit trail entry
            log_action(
                action='user_created',
                entity_type='User',
                entity_id=str(user.id),
                organization=organization,
                actor=request.user,
                request=request,
                details={
                    'new_user_email': user.email,
                    'new_user_role':  user.intended_role,
                    'email_status':   user.email_status,
                    'created_by':     request.user.email,
                },
            )

            return user

        except Exception as exc:
            logger.exception(
                "user_create_failed | email=%s org_id=%s reason=%s",
                validated_data.get("email", "unknown"), organization.id, str(exc),
            )
            raise serializers.ValidationError("User creation failed. Please try again.")


class EditUserSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, required=False)

    class Meta:
        model        = User
        fields       = [
            "full_name", "email", "role", "is_active", "password",
            "intended_role", "email_status",
        ]
        read_only_fields = ["email", "intended_role", "email_status"]

    def validate_full_name(self, value):
        return validate_full_name(value)

    def _is_own_account(self):
        request = self.context.get("request")
        return bool(self.instance and request and self.instance.pk == request.user.pk)

    def validate_role(self, value):
        # Resending the current role is fine (the edit form always sends it)
        if self.instance and value == self.instance.role:
            return value
        if self._is_own_account():
            raise serializers.ValidationError("You cannot change your own role")
        if value not in [User.Role.OFFICER, User.Role.VIEWER]:
            raise serializers.ValidationError(
                "Only 'officer' or 'viewer' roles can be assigned here"
            )
        return value

    def validate_is_active(self, value):
        if not value and self._is_own_account():
            raise serializers.ValidationError("You cannot deactivate your own account")
        return value

    def validate(self, data):
        if data.get("password"):
            candidate = User(
                email=self.instance.email,
                full_name=data.get("full_name", self.instance.full_name),
            )
            check_password_policy(data["password"], candidate, "password")
        return data

    def update(self, instance, validated_data):
        from audit_logs.services import log_action

        password       = validated_data.pop("password", None)
        tracked        = ("full_name", "role", "intended_role", "is_active")
        before         = {field: getattr(instance, field) for field in tracked}

        try:
            update_fields = {"updated_at"}
            pending = instance.role == User.Role.PENDING

            # A pending user's role changes only through confirm_role()
            if pending and "role" in validated_data:
                role = validated_data.pop("role")
                if role != User.Role.PENDING:
                    instance.intended_role = role
                    update_fields.add("intended_role")

            if password:
                instance.set_password(password)
                instance.must_change_password = pending
                update_fields.update({"password", "must_change_password"})

            disabling = instance.is_active and validated_data.get("is_active") is False
            if disabling:
                instance.disabled_at = timezone.now()
                update_fields.add("disabled_at")

            for attr, val in validated_data.items():
                setattr(instance, attr, val)
                update_fields.add(attr)

            with transaction.atomic():
                instance.save(update_fields=list(update_fields))
                if password or disabling:
                    blacklist_user_tokens(instance)

            changes = {
                field: {"before": before[field], "after": getattr(instance, field)}
                for field in tracked
                if before[field] != getattr(instance, field)
            }
            changed_fields = [*changes, *(["password"] if password else [])]

            logger.info(
                "user_updated | user_id=%s updated_by=%s fields=%s",
                instance.id, self.context["request"].user.email, changed_fields,
            )

            # Enabling and disabling get their own entry, never repeated in user_updated
            activation = changes.pop("is_active", None)
            entries = []
            if activation:
                action = "user_enabled" if activation["after"] else "user_disabled"
                entries.append((action, {"changes": {"is_active": activation}}))
            other_fields = [f for f in changed_fields if f != "is_active"]
            if other_fields:
                entries.append(("user_updated", {"updated_fields": other_fields, "changes": changes}))

            for action, details in entries:
                log_action(
                    action=action,
                    entity_type='User',
                    entity_id=str(instance.id),
                    organization=instance.organization,
                    actor=self.context["request"].user,
                    request=self.context.get("request"),
                    details={'target_email': instance.email, **details},
                )

            return instance

        except Exception as exc:
            logger.exception("user_update_failed | user_id=%s reason=%s", instance.id, str(exc))
            raise serializers.ValidationError("User update failed")


class ResendVerificationSerializer(serializers.Serializer):
    email = serializers.EmailField()

    def validate_email(self, value):
        return value.lower().strip()


class ForgotPasswordSerializer(serializers.Serializer):
    email = serializers.EmailField()

    def validate_email(self, value):
        return value.lower().strip()


class ResetPasswordSerializer(serializers.Serializer):
    uid      = serializers.CharField()
    token    = serializers.CharField()
    password = serializers.CharField(write_only=True)

    def validate_password(self, value):
        validate_strong_password(value)
        return value

    def validate(self, data):
        try:
            user_id   = force_str(urlsafe_base64_decode(data["uid"]))
            self.user = User.objects.get(id=user_id)
        except Exception as exc:
            logger.warning(
                "password_reset.invalid_link | uid=%s error=%s",
                str(data.get("uid", ""))[:20], str(exc),
            )
            raise serializers.ValidationError("Invalid reset link")
        if not self.user.is_active or not account_token_generator.check_token(self.user, data["token"]):
            logger.warning("password_reset.invalid_token | user_id=%s", self.user.id)
            raise serializers.ValidationError("Invalid or expired token")
        check_password_policy(data["password"], self.user, "password")
        return data

    def save(self):
        self.user.set_password(self.validated_data["password"])
        self.user.must_change_password = False
        record_role = _confirm_role(self.user)
        self.user.save(update_fields=["password", "must_change_password", "role", "updated_at"])
        record_role()
        blacklist_user_tokens(self.user)
        logger.info("password_reset | user_id=%s", self.user.id)


class ForceChangePasswordSerializer(serializers.Serializer):
    current_password = serializers.CharField(write_only=True)
    new_password     = serializers.CharField(write_only=True)

    def validate_new_password(self, value):
        validate_strong_password(value)
        return value

    def validate(self, data):
        user = self.context["request"].user
        if not user.check_password(data["current_password"]):
            raise serializers.ValidationError({"current_password": "Current password is incorrect"})
        if data["current_password"] == data["new_password"]:
            raise serializers.ValidationError({"new_password": "New password must be different"})
        check_password_policy(data["new_password"], user, "new_password")
        return data

    def save(self):
        user = self.context["request"].user
        user.set_password(self.validated_data["new_password"])
        user.must_change_password = False
        user.is_active = True
        record_role = _confirm_role(user)
        user.save(update_fields=["password", "must_change_password", "is_active", "role", "updated_at"])
        record_role()
        logger.info("password_changed | user_id=%s", user.id)