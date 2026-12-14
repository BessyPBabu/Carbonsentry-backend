import logging
from django.conf import settings
from django.db import transaction
from django.db.models import Q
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
from .permissions import IsAdmin, IsViewerReadOnly
from .throttling import RegisterRateThrottle, ResendVerificationRateThrottle
from .tasks import (
    enqueue,
    queue_invite,
    queue_temp_password,
    resend_verification_email_task,
)
from .utils.email_verification import hash_token, is_verification_token_valid
from audit_logs.services import log_action

logger = logging.getLogger("accounts.views")


class OrganizationRegisterView(APIView):
    permission_classes = [AllowAny]
    throttle_classes   = [RegisterRateThrottle]

    def post(self, request):
        serializer = OrganizationRegisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        organization = serializer.save()

        return Response(
            {
                "message": "Registration successful! Please check your email to verify your account.",
                "email": organization.primary_email,
                "next_step": "Check your email and click the verification link to complete registration.",
            },
            status=status.HTTP_201_CREATED,
        )

class ResendVerificationView(APIView):
    permission_classes = [AllowAny]
    throttle_classes   = [ResendVerificationRateThrottle]

    def post(self, request):
        serializer = ResendVerificationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        # The lookup happens in the task: identical work for every email
        enqueue(resend_verification_email_task, serializer.validated_data["email"])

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
            return [IsAuthenticated(), IsViewerReadOnly()]
        return [IsAuthenticated(), IsAdmin()]


class UserMeView(APIView):
    permission_classes = [IsAuthenticated, IsViewerReadOnly]

    def get(self, request):
        user = request.user

        return Response({
            "id": str(user.id),
            "email": user.email,
            "full_name": user.full_name,
            "role": user.role,
            "intended_role": user.intended_role,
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
        if role in (User.Role.OFFICER, User.Role.VIEWER):
            queryset = queryset.filter(
                Q(role=role) | Q(role=User.Role.PENDING, intended_role=role)
            )
        elif role:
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
        details = {
            "target_email": instance.email,
            "full_name": instance.full_name,
            "role": instance.role,
            "is_active": instance.is_active,
        }
        user_id = str(instance.id)
        with transaction.atomic():
            instance.delete()
            log_action(
                action="user_deleted",
                entity_type="User",
                entity_id=user_id,
                organization=self.request.user.organization,
                actor=self.request.user,
                request=self.request,
                details=details,
            )


class ResetUserPasswordView(APIView):
    permission_classes = [IsAuthenticated, IsAdmin]

    def post(self, request, user_id):
        try:
            user = User.objects.get(
                id=user_id,
                organization=request.user.organization,
            )

            if not user.is_active:
                return Response(
                    {"error": "This account is disabled. Enable it before resetting the password."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            queue_temp_password(user)
            user.refresh_from_db(fields=["email_status"])
            log_action(
                action="password_reset_by_admin",
                entity_type="User",
                entity_id=str(user.id),
                organization=user.organization,
                actor=request.user,
                request=request,
                details={"target_email": user.email, "email_status": user.email_status},
            )

            logger.info(
                "user.password_reset_by_admin | target_id=%s by_admin=%s email_status=%s",
                user.id,
                request.user.email,
                user.email_status,
            )

            if user.email_status == User.EmailStatus.FAILED:
                message = "The email could not be sent, so the password was not changed. Please try again."
            else:
                message = f"A temporary password is being emailed to {user.email}"

            return Response(
                {"message": message, "email_status": user.email_status},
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


class ResendInviteView(APIView):
    permission_classes = [IsAuthenticated, IsAdmin]

    def post(self, request, user_id):
        user = User.objects.filter(
            id=user_id, organization=request.user.organization
        ).first()
        if not user:
            return Response({"error": "User not found"}, status=status.HTTP_404_NOT_FOUND)
        if user.role != User.Role.PENDING or not user.is_active:
            return Response(
                {"error": "An invite can only be resent to an enabled user who has not set a password."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        queue_invite(user)
        user.refresh_from_db(fields=["email_status"])
        logger.info(
            "user.invite_resent | target_id=%s by_admin=%s email_status=%s",
            user.id, request.user.email, user.email_status,
        )

        if user.email_status == User.EmailStatus.FAILED:
            message = "The invite email could not be sent. Please try again."
        else:
            message = f"A new invite is being emailed to {user.email}"
        return Response({"message": message, "email_status": user.email_status})
