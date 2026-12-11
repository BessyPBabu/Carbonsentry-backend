import logging
from django.conf import settings
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError
from rest_framework.views import APIView
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework import status
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework.exceptions import APIException, AuthenticationFailed

from .models import User
from .tasks import enqueue, send_forgot_password_task
from .utils.tokens import blacklist_user_tokens
from .auth_serializers import EmailTokenObtainPairSerializer, OrganizationNotVerified
from .serializers import (
    ForgotPasswordSerializer,
    ResetPasswordSerializer,
    ForceChangePasswordSerializer,
)

from .throttling import LoginRateThrottle, PasswordResetRateThrottle
from audit_logs.services import _get_ip, log_action

logger = logging.getLogger("accounts.auth")


class LoginView(TokenObtainPairView):
    permission_classes = [AllowAny]
    throttle_classes   = [LoginRateThrottle]
    serializer_class   = EmailTokenObtainPairSerializer

    def post(self, request, *args, **kwargs):
        # The serializer rejects bad payloads; this value is only for logging/auditing
        email = request.data.get("email") if isinstance(request.data, dict) else None
        email = email.lower().strip() if isinstance(email, str) else ""

        user = None
        try:
            user = User.objects.select_related("organization").filter(email=email).first()

            response = super().post(request, *args, **kwargs)

            if response.status_code == 200 and user:
                logger.info("login_success | email=%s", email)
                log_action(
                    action='user_login',
                    entity_type='User',
                    entity_id=str(user.id),
                    organization=user.organization,
                    actor=user,
                    request=request,
                    details={'email': email},
                )

            return response

        except (AuthenticationFailed, OrganizationNotVerified) as exc:
            if email:
                if isinstance(exc, OrganizationNotVerified):
                    reason = "organization_not_verified"
                elif user and not user.is_active:
                    reason = "account_disabled"
                else:
                    reason = "invalid_credentials"
                # Nobody is signed in, so there is no actor: only the target and IP
                log_action(
                    action='login_failed',
                    entity_type='User',
                    entity_id=str(user.id) if user else '',
                    organization=user.organization if user else None,
                    request=request,
                    details={'email': email[:254], 'reason': reason},
                )
            raise
        except APIException:
            raise
        except Exception as exc:
            logger.exception("login_error | email=%s error=%s", email, str(exc))
            return Response(
                {"error": "Login failed. Please try again."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class RefreshView(TokenRefreshView):
    def post(self, request, *args, **kwargs):
        try:
            return super().post(request, *args, **kwargs)
        except User.DoesNotExist:
            # simplejwt lets this surface as a 500 when the account was deleted
            raise InvalidToken("User no longer exists")


class LogoutView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        refresh_token = request.data.get("refresh")
        if not refresh_token:
            return Response({"error": "Refresh token is required"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            token = RefreshToken(refresh_token)
            token.blacklist()
            logger.info("logout | user=%s", request.user.id)
            log_action(
                action='user_logout',
                entity_type='User',
                entity_id=str(request.user.id),
                organization=request.user.organization,
                actor=request.user,
                request=request,
            )
            return Response({"message": "Logged out successfully"})
        except TokenError:
            return Response({"message": "Logged out"})
        except Exception:
            logger.exception("logout_error | user=%s", request.user.id)
            return Response({"error": "Logout failed"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class ForgotPasswordView(APIView):
    permission_classes = [AllowAny]
    throttle_classes   = [PasswordResetRateThrottle]

    def post(self, request):
        serializer = ForgotPasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        # The lookup and token happen in the task: identical work for every email
        enqueue(
            send_forgot_password_task,
            serializer.validated_data["email"],
            _get_ip(request),
        )

        # Same response in every case so accounts cannot be enumerated
        return Response({"message": "If an account exists with this email, you will receive a reset link"})


class ResetPasswordView(APIView):
    permission_classes = [AllowAny]
    throttle_classes   = [PasswordResetRateThrottle]

    def post(self, request):
        serializer = ResetPasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        logger.info("password_reset_completed | user_id=%s", serializer.user.id)
        log_action(
            action='password_reset_completed',
            entity_type='User',
            entity_id=str(serializer.user.id),
            organization=serializer.user.organization,
            actor=serializer.user,
            request=request,
            details={'target_email': serializer.user.email},
        )
        return Response({
            "message": "Password reset successful. You can now log in.",
            "login_url": f"{settings.FRONTEND_URL}/login",
        })


class ForceChangePasswordView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        serializer = ForceChangePasswordSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        serializer.save()

        user = request.user
        # end every other session, then give this one a fresh token pair
        blacklist_user_tokens(user)
        log_action(
            action='password_changed',
            entity_type='User',
            entity_id=str(user.id),
            organization=user.organization,
            actor=user,
            request=request,
            details={'target_email': user.email},
        )
        refresh = EmailTokenObtainPairSerializer.get_token(user)
        logger.info("password_change_success | user=%s role=%s", user.email, user.role)

        redirect_mapping = {
            User.Role.ADMIN:   "/admin/dashboard",
            User.Role.OFFICER: "/officer/dashboard",
            User.Role.VIEWER:  "/viewer/dashboard",
        }

        return Response({
            "message": "Password changed successfully",
            "access":  str(refresh.access_token),
            "refresh": str(refresh),
            "user": {
                "email":               user.email,
                "role":                user.role,
                "is_active":           user.is_active,
                "must_change_password": user.must_change_password,
            },
            "redirect_url": redirect_mapping.get(user.role, "/dashboard"),
        })