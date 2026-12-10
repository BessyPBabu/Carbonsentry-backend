import logging
from django.db import transaction
from django.utils import timezone
from django.contrib.auth.hashers import make_password
from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.utils.http import urlsafe_base64_decode
from django.utils.encoding import force_str
from rest_framework import serializers

from .models import Organization, User
from .utils.passwords import validate_strong_password, check_password_policy
from .utils.tokens import blacklist_user_tokens
from .utils.validators import (
    validate_organization_name,
    validate_full_name,
    validate_industry,
    validate_country,
)
from .utils.email_verification import (
    generate_verification_token,
    hash_token,
    send_organization_verification_email,
    send_user_welcome_email,
    send_account_exists_email,
)

logger = logging.getLogger("accounts.serializers")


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

        # An existing account must not be revealed: create nothing, notify its owner.
        if User.objects.filter(email=admin_email).exists():
            make_password(password)  # keep response time close to a real registration
            organization = Organization(primary_email=admin_email, **validated_data)
            organization.is_existing_account = True
            organization.email_sent = send_account_exists_email(admin_email)
            return organization

        try:
            with transaction.atomic():
                token        = generate_verification_token()
                hashed_token = hash_token(token)
                organization = Organization.objects.create(
                    primary_email=admin_email,
                    is_verified=False,
                    email_verification_token=hashed_token,
                    email_verification_sent_at=timezone.now(),
                    **validated_data,
                )
                User.objects.create_user(
                    email=admin_email,
                    password=password,
                    role=User.Role.ADMIN,
                    organization=organization,
                    is_active=False,
                )
        except Exception as exc:
            logger.exception("organization_registration_failed | admin_email=%s reason=%s", admin_email, str(exc))
            raise serializers.ValidationError("Organization registration failed")

        organization.is_existing_account = False
        organization.email_sent = send_organization_verification_email(organization, token)
        logger.info(
            "organization_registered | org_id=%s admin_email=%s email_sent=%s",
            organization.id, admin_email, organization.email_sent,
        )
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
        fields = ["id", "full_name", "email", "role", "status", "created_at", "last_login"]

    def get_status(self, obj):
        return "active" if obj.is_active else "inactive"


class AddUserSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, required=False)

    class Meta:
        model  = User
        fields = ["full_name", "email", "role", "password"]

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

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # Present only when an invite email was attempted
        if hasattr(instance, "invite_email_sent"):
            data["email_sent"] = instance.invite_email_sent
        return data

    def create(self, validated_data):
        from django.utils.http import urlsafe_base64_encode
        from django.utils.encoding import force_bytes
        from audit_logs.services import log_action

        request      = self.context["request"]
        organization = request.user.organization
        password     = validated_data.pop("password", None)
        email_sent   = False

        try:
            user = User.objects.create_user(
                organization=organization,
                password=password,
                must_change_password=not bool(password),
                email=validated_data.pop("email"),
                full_name=validated_data.get("full_name", ""),
                role=validated_data.get("role"),
                is_active=bool(password),
            )

            if not password:
                tg    = PasswordResetTokenGenerator()
                token = tg.make_token(user)
                uid   = urlsafe_base64_encode(force_bytes(user.id))
                email_sent = send_user_welcome_email(user, token, uid)
                user.invite_email_sent = email_sent

            # FIXED: 5 placeholders now match 5 arguments (email_sent was missing before)
            logger.info(
                "user_created | user_id=%s role=%s org_id=%s by=%s email_sent=%s",
                user.id, user.role, organization.id, request.user.email, email_sent,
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
                    'new_user_role':  user.role,
                    'email_sent':     email_sent,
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
        fields       = ["full_name", "email", "role", "is_active", "password"]
        read_only_fields = ["email"]

    def validate_full_name(self, value):
        return validate_full_name(value)

    def _is_own_account(self):
        request = self.context.get("request")
        return bool(self.instance and request and self.instance.pk == request.user.pk)

    def validate_role(self, value):
        if self._is_own_account():
            # Resending the current role is fine (the edit form always sends it)
            if value != self.instance.role:
                raise serializers.ValidationError("You cannot change your own role")
            return value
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
        changed_fields = list(validated_data.keys())

        try:
            if password:
                instance.set_password(password)
                instance.must_change_password = False
                changed_fields.append("password")

            if 'is_active' in validated_data:
                instance.is_active = validated_data.pop('is_active')

            for attr, val in validated_data.items():
                setattr(instance, attr, val)

            instance.save()

            if password:
                blacklist_user_tokens(instance)

            logger.info(
                "user_updated | user_id=%s updated_by=%s fields=%s",
                instance.id, self.context["request"].user.email, changed_fields,
            )

            log_action(
                action='user_updated',
                entity_type='User',
                entity_id=str(instance.id),
                organization=instance.organization,
                actor=self.context["request"].user,
                request=self.context.get("request"),
                details={'updated_fields': changed_fields},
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
        if not PasswordResetTokenGenerator().check_token(self.user, data["token"]):
            logger.warning("password_reset.invalid_token | user_id=%s", self.user.id)
            raise serializers.ValidationError("Invalid or expired token")
        check_password_policy(data["password"], self.user, "password")
        return data

    def save(self):
        # Only a pending invitee is activated; a deactivated user stays deactivated
        pending_invitee = not self.user.has_usable_password()
        self.user.set_password(self.validated_data["password"])
        self.user.must_change_password = False
        update_fields = ["password", "must_change_password", "updated_at"]
        if pending_invitee:
            self.user.is_active = True
            update_fields.append("is_active")
        self.user.save(update_fields=update_fields)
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
        user.save()
        logger.info("password_changed | user_id=%s", user.id)