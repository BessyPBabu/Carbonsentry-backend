import logging
from django.conf import settings
from django.core.mail import send_mail
from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.utils.http import urlsafe_base64_encode
from django.utils.encoding import force_bytes
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError
from rest_framework.views import APIView
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework import status
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework.exceptions import APIException

from .models import User
from .utils.tokens import blacklist_user_tokens
from .auth_serializers import EmailTokenObtainPairSerializer
from .serializers import (
    ForgotPasswordSerializer,
    ResetPasswordSerializer,
    ForceChangePasswordSerializer,
)

from .throttling import LoginRateThrottle, PasswordResetRateThrottle

logger = logging.getLogger("accounts.auth")


class LoginView(TokenObtainPairView):
    permission_classes = [AllowAny]
    throttle_classes   = [LoginRateThrottle]
    serializer_class   = EmailTokenObtainPairSerializer

    def post(self, request, *args, **kwargs):
        from audit_logs.services import log_action

        # The serializer rejects bad payloads; this value is only for logging/auditing
        email = request.data.get("email") if isinstance(request.data, dict) else None
        email = email.lower().strip() if isinstance(email, str) else ""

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
        from audit_logs.services import log_action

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
        email = serializer.validated_data["email"]

        try:
            user = User.objects.get(email=email, is_active=True)

            token_generator = PasswordResetTokenGenerator()
            token           = token_generator.make_token(user)
            uid             = urlsafe_base64_encode(force_bytes(user.id))
            reset_link      = f"{settings.FRONTEND_URL}/reset-password/{uid}/{token}"

            send_mail(
                subject="CarbonSentry - Password Reset Request",
                message=f"Hello {user.full_name},\n\nReset your password here:\n{reset_link}\n\nExpires in 24 hours.",
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[user.email],
                fail_silently=False,
            )

            logger.info("password_reset_email_sent | email=%s", email)
        except User.DoesNotExist:
            pass
        except Exception as exc:
            logger.exception("password_reset_email_failed | email=%s error=%s", email, str(exc))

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