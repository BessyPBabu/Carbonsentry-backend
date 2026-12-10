import logging
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework.views import APIView
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework import generics, status, filters
from rest_framework.exceptions import ValidationError
from .models import User, Organization
from .serializers import (
    OrganizationRegisterSerializer,
    OrganizationUpdateSerializer,
    UserListSerializer,
    AddUserSerializer,
    EditUserSerializer,
    ResendVerificationSerializer,
)
from .permissions import IsAdmin
from .throttling import RegisterRateThrottle, ResendVerificationRateThrottle
from .utils.passwords import generate_temp_password
from .utils.tokens import blacklist_user_tokens
from .utils.email_verification import (
    generate_verification_token,
    hash_token,
    is_verification_token_valid,
    send_organization_verification_email,
    send_password_reset_email,
)

logger = logging.getLogger("accounts.views")


class OrganizationRegisterView(APIView):
    permission_classes = [AllowAny]
    throttle_classes   = [RegisterRateThrottle]

    def post(self, request):
        serializer = OrganizationRegisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        organization = serializer.save()

        if organization.is_existing_account:
            logger.info("org.register_existing_email | email_sent=%s", organization.email_sent)
        else:
            logger.info(
                "org.registered | org_id=%s admin_email=%s",
                organization.id,
                organization.primary_email,
            )

        if organization.email_sent:
            message = "Registration successful! Please check your email to verify your account."
            next_step = "Check your email and click the verification link to complete registration."
        else:
            message = "Registration successful, but we could not send the verification email."
            next_step = "Request a new verification link to complete registration."

        return Response(
            {
                "message": message,
                "email": organization.primary_email,
                "next_step": next_step,
                "email_sent": organization.email_sent,
            },
            status=status.HTTP_201_CREATED,
        )
    
class ResendVerificationView(APIView):
    permission_classes = [AllowAny]
    throttle_classes   = [ResendVerificationRateThrottle]

    def post(self, request):
        serializer = ResendVerificationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        admin = User.objects.select_related("organization").filter(
            email=serializer.validated_data["email"],
            role=User.Role.ADMIN,
            organization__is_verified=False,
        ).first()

        if admin:
            organization = admin.organization
            token = generate_verification_token()
            organization.email_verification_token = hash_token(token)
            organization.email_verification_sent_at = timezone.now()
            organization.save(update_fields=["email_verification_token", "email_verification_sent_at"])
            email_sent = send_organization_verification_email(organization, token)
            logger.info(
                "org.verification_resent | org_id=%s email_sent=%s",
                organization.id, email_sent,
            )

        return Response({
            "message": "If an unverified account exists with this email, a new verification link has been sent.",
        })


class VerifyOrganizationEmailView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, token):
        try:
            hashed_token = hash_token(token)
            
            organization = Organization.objects.filter(
                email_verification_token=hashed_token
            ).first()

            if not organization:
                return Response(
                    {
                        "error": "Invalid or expired verification link",
                        "message": "This verification link is invalid or has already been used."
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            
            if organization.is_verified:
                logger.info(
                    "org.email_already_verified | org_id=%s email=%s",
                    organization.id,
                    organization.primary_email,
                )
                return Response(
                    {
                        "message": "Email already verified!",
                        "organization_name": organization.name,
                        "login_url": f"{settings.FRONTEND_URL}/login",
                        "next_step": "Your organization is already verified. You can log in now.",
                        "already_verified": True,  
                    },
                    status=status.HTTP_200_OK,  
                )

            if not is_verification_token_valid(organization, token):
                return Response(
                    {
                        "error": "Verification link expired",
                        "message": "This verification link has expired. Please request a new verification link."
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            organization.is_verified = True
            organization.email_verified_at = timezone.now()
            organization.save()

            admin_user = User.objects.filter(
                organization=organization,
                role=User.Role.ADMIN
            ).first()
            
            if admin_user:
                admin_user.is_active = True
                admin_user.save()

            logger.info(
                "org.email_verified | org_id=%s email=%s",
                organization.id,
                organization.primary_email,
            )

            return Response(
                {
                    "message": "Email verified successfully!",
                    "organization_name": organization.name,
                    "login_url": f"{settings.FRONTEND_URL}/login",
                    "next_step": "You can now log in with your email and password.",
                },
                status=status.HTTP_200_OK,
            )

        except Exception as exc:
            logger.exception("org.email_verification_failed | error=%s", str(exc))
            return Response(
                {
                    "error": "Verification failed",
                    "message": "An error occurred during verification. Please try again."
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class OrganizationMeView(APIView):
    permission_classes = [IsAuthenticated, IsAdmin]

    def get(self, request):
        serializer = OrganizationUpdateSerializer(request.user.organization)
        return Response(serializer.data)

    def put(self, request):
        serializer = OrganizationUpdateSerializer(
            request.user.organization,
            data=request.data,
            partial=True,
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()

        logger.info(
            "org.updated | org_id=%s by=%s",
            request.user.organization_id,
            request.user.email,
        )

        return Response(serializer.data)

    def get_permissions(self):
        if self.request.method == "GET":
            return [IsAuthenticated()]
        return [IsAuthenticated(), IsAdmin()]


class UserMeView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user

        return Response({
            "id": str(user.id),
            "email": user.email,
            "full_name": user.full_name,
            "role": user.role,
            "is_active": user.is_active,
            "must_change_password": user.must_change_password,
            "organization": {
                "id": str(user.organization_id),
                "name": user.organization.name,
                "is_verified": user.organization.is_verified,
            },
        })


class UserListView(generics.ListAPIView):
    serializer_class = UserListSerializer
    permission_classes = [IsAuthenticated, IsAdmin]
    filter_backends = [filters.SearchFilter]
    search_fields = ["email", "full_name"]

    ORDERING_FIELDS = ("full_name", "email", "role")

    def get_queryset(self):
        queryset = User.objects.filter(
            organization=self.request.user.organization
        )
        params = self.request.query_params

        role = params.get("role")
        if role:
            queryset = queryset.filter(role=role)

        account_status = params.get("status")
        if account_status in ("active", "inactive"):
            queryset = queryset.filter(is_active=account_status == "active")

        ordering = params.get("ordering")
        if ordering in self.ORDERING_FIELDS:
            queryset = queryset.order_by(ordering, "id")

        return queryset


class AddUserView(generics.CreateAPIView):
    serializer_class = AddUserSerializer
    permission_classes = [IsAuthenticated, IsAdmin]

    def get_serializer_context(self):
        return {"request": self.request}


class EditUserView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class = EditUserSerializer
    permission_classes = [IsAuthenticated, IsAdmin]
    lookup_field = "id"

    def get_queryset(self):
        return User.objects.filter(
            organization=self.request.user.organization
        )

    def perform_destroy(self, instance):
        if instance.pk == self.request.user.pk:
            raise ValidationError({"error": "You cannot delete your own account"})
        instance.delete()


class ResetUserPasswordView(APIView):
    permission_classes = [IsAuthenticated, IsAdmin]

    def post(self, request, user_id):
        try:
            user = User.objects.get(
                id=user_id,
                organization=request.user.organization,
            )

            temp_password = generate_temp_password()

            # Send before saving: a failed send leaves the old password in place,
            # without holding a transaction open across SMTP.
            if not send_password_reset_email(user, temp_password):
                logger.error("user.password_reset_failed | user_id=%s reason=email_not_sent", user.id)
                return Response(
                    {
                        "error": "The email could not be sent, so the password was not changed. Please try again.",
                        "email_sent": False,
                    },
                    status=status.HTTP_502_BAD_GATEWAY,
                )

            # Only a pending invitee is activated; otherwise is_active is left alone
            pending_invitee = not user.has_usable_password()
            user.set_password(temp_password)
            user.must_change_password = True
            update_fields = ["password", "must_change_password", "updated_at"]
            if pending_invitee:
                user.is_active = True
                update_fields.append("is_active")

            with transaction.atomic():
                user.save(update_fields=update_fields)
                blacklist_user_tokens(user)

            logger.info(
                "user.password_reset_by_admin | target=%s by_admin=%s",
                user.email,
                request.user.email,
            )

            return Response(
                {
                    "message": f"Password reset successful. A temporary password has been sent to {user.email}",
                    "email_sent": True,
                },
                status=status.HTTP_200_OK,
            )

        except User.DoesNotExist:
            logger.warning(
                "user.password_reset_failed | user_id=%s reason=not_found",
                user_id,
            )
            return Response(
                {"error": "User not found"},
                status=status.HTTP_404_NOT_FOUND,
            )
        except Exception as exc:
            logger.exception(
                "user.password_reset_failed | user_id=%s error=%s",
                user_id,
                str(exc),
            )
            return Response(
                {"error": "Password reset failed. Please try again."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
