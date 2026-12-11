import logging
import secrets

from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce, Substr
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import NotFound
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.pagination import PageNumberPagination
from accounts.permissions import IsOfficer
from accounts.throttling import (
    OtpVerifyRateThrottle,
    TokenValidateRateThrottle,
    VendorHistoryRateThrottle,
)
from .models import ChatToken, Message
from .serializers import (
    ChatTokenSerializer,
    ChatVendorListSerializer,
    MessageSerializer,
    SendChatInviteSerializer,
    VendorHistoryMessageSerializer,
    VerifyOtpSerializer,
    WsTicketSerializer,
)
from .services import (
    WS_TICKET_TTL_SECONDS,
    issue_session_secret,
    issue_ws_ticket,
    send_chat_invitation,
    verify_session_secret,
)

from audit_logs.context import SYSTEM
from audit_logs.services import log_action

logger = logging.getLogger(__name__)


class MessagePagination(PageNumberPagination):
    page_size = 50
    page_size_query_param = "page_size"
    max_page_size = 200


class ChatVendorListView(APIView):
    permission_classes = [IsAuthenticated, IsOfficer]

    def get(self, request):
        try:
            from vendors.models import Vendor

            messages = Message.objects.filter(vendor=OuterRef("pk"))
            latest = messages.order_by("-created_at", "-id")
            tokens = ChatToken.objects.filter(vendor=OuterRef("pk"))
            unread = (
                messages.filter(is_read=False, sender_type="vendor")
                .order_by().values("vendor")
                .annotate(total=Count("id")).values("total")
            )

            # Vendors with a message or an invite; the others have no sort_at
            vendors = (
                Vendor.objects
                .filter(organization=request.user.organization)
                .annotate(
                    last_message_at=Subquery(latest.values("created_at")[:1]),
                    invited_at=Subquery(
                        tokens.order_by("-created_at").values("created_at")[:1]
                    ),
                )
                .annotate(sort_at=Coalesce("last_message_at", "invited_at"))
                .filter(sort_at__isnull=False)
            )

            paginator = MessagePagination()
            page_size = paginator.page_size
            try:
                page = max(1, int(request.query_params.get("page", 1)))
            except (ValueError, TypeError):
                page = 1

            count = vendors.count()
            # Clamped so a huge page number cannot overflow the SQL offset
            start = min((page - 1) * page_size, count)

            rows = (
                vendors
                .annotate(
                    last_message=Subquery(
                        latest.values(preview=Substr("content", 1, 80))[:1]
                    ),
                    unread_count=Coalesce(Subquery(unread), 0),
                    has_active_token=Exists(tokens.filter(
                        is_revoked=False, expires_at__gt=timezone.now(),
                    )),
                )
                .order_by("-sort_at", "id")
                .values(
                    "id", "name", "last_message", "last_message_at",
                    "unread_count", "has_active_token",
                )[start:start + page_size]
            )

            page_data = [
                {**row, "vendor_id": row["id"], "vendor_name": row["name"]}
                for row in rows
            ]

            return Response({
                "count":       count,
                "total_pages": max(1, -(-count // page_size)),
                "current_page": page,
                "results":     ChatVendorListSerializer(page_data, many=True).data,
            })

        except Exception as exc:
            logger.exception("ChatVendorListView.get | error=%s", exc)
            return Response(
                {"error": "Failed to load chats"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class VendorMessagesView(APIView):
    permission_classes = [IsAuthenticated, IsOfficer]

    def get(self, request, vendor_id):
        try:
            from vendors.models import Vendor

            vendor = Vendor.objects.filter(
                id=vendor_id, organization=request.user.organization
            ).first()

            if not vendor:
                return Response(
                    {"error": "Vendor not found"}, status=status.HTTP_404_NOT_FOUND
                )

            messages = (
                vendor.messages
                .select_related("sender")
                .order_by("-created_at", "-id")
            )

            if request.query_params.get("mark_read") != "0":
                Message.objects.filter(
                    vendor=vendor, sender_type="vendor", is_read=False
                ).update(is_read=True)

            paginator = MessagePagination()
            page = paginator.paginate_queryset(messages, request)
            serializer = MessageSerializer(page, many=True)
            return paginator.get_paginated_response(serializer.data)

        except NotFound:
            raise
        except Exception as exc:
            logger.exception(
                "VendorMessagesView.get | vendor=%s error=%s", vendor_id, exc
            )
            return Response(
                {"error": "Failed to load messages"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class SendChatInviteView(APIView):
    permission_classes = [IsAuthenticated, IsOfficer]

    def post(self, request):
        serializer = SendChatInviteSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        data = serializer.validated_data

        try:
            from vendors.models import Vendor

            vendor = Vendor.objects.filter(
                id=data["vendor_id"], organization=request.user.organization
            ).first()

            if not vendor:
                return Response(
                    {"error": "Vendor not found"}, status=status.HTTP_404_NOT_FOUND
                )

            target_email = data.get("email") or vendor.contact_email
            if not target_email:
                return Response(
                    {"error": "No email address available for this vendor."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            chat_token = ChatToken.objects.create(
                vendor=vendor,
                created_by=request.user,
                sent_to_email=target_email,
            )

            sent = send_chat_invitation(chat_token)
            if not sent:
                logger.error(
                    "SendChatInviteView: email failed | vendor=%s", vendor.id
                )

            logger.info(
                "chat_invite.created | officer=%s vendor=%s",
                request.user.id, vendor.id,
            )

            return Response(
                {
                    "message":    (
                        f"Chat invitation sent to {target_email}" if sent else
                        f"Chat link created, but the email could not be sent to {target_email}"
                    ),
                    "token":      ChatTokenSerializer(chat_token).data,
                    "email_sent": sent,
                },
                status=status.HTTP_201_CREATED,
            )

        except Exception as exc:
            logger.exception("SendChatInviteView.post | error=%s", exc)
            return Response(
                {"error": "Failed to send invitation"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class RevokeChatTokenView(APIView):
    permission_classes = [IsAuthenticated, IsOfficer]

    def post(self, request, token_id):
        try:
            token = ChatToken.objects.get(
                id=token_id,
                vendor__organization=request.user.organization,
            )
            token.is_revoked = True
            token.save(update_fields=["is_revoked"])

            logger.info(
                "chat_token.revoked | token=%s by=%s", token_id, request.user.id
            )
            return Response({"message": "Token revoked successfully"})

        except ChatToken.DoesNotExist:
            return Response(
                {"error": "Token not found"}, status=status.HTTP_404_NOT_FOUND
            )
        except Exception as exc:
            logger.exception("RevokeChatTokenView.post | error=%s", exc)
            return Response(
                {"error": "Failed to revoke token"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class VendorChatTokenValidateView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [TokenValidateRateThrottle]

    def get(self, request, token):
        try:
            chat_token = ChatToken.objects.select_related("vendor").get(token=token)

            if not chat_token.is_valid:
                reason = "revoked" if chat_token.is_revoked else "expired"
                return Response({"valid": False, "reason": reason})

            return Response({
                "valid":        True,
                "otp_required": True,
                "vendor_id":    str(chat_token.vendor.id),
                "vendor_name":  chat_token.vendor.name,
                "expires_at":   chat_token.expires_at.isoformat(),
            })

        except ChatToken.DoesNotExist:
            return Response({"valid": False, "reason": "not_found"})
        except Exception as exc:
            logger.exception("VendorChatTokenValidateView | error=%s", exc)
            return Response(
                {"valid": False, "reason": "error"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

class VerifyOtpView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [OtpVerifyRateThrottle]

    MAX_OTP_ATTEMPTS = 5

    def post(self, request):
        serializer = VerifyOtpSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        token_value = serializer.validated_data["token"]
        otp_code    = serializer.validated_data["otp_code"].strip()

        try:
            # The row lock makes parallel guesses count one at a time
            with transaction.atomic():
                return self._verify(token_value, otp_code)

        except ChatToken.DoesNotExist:
            return Response(
                {"success": False, "reason": "Invalid chat link."},
                status=status.HTTP_404_NOT_FOUND,
            )
        except Exception as exc:
            logger.exception("VerifyOtpView | error=%s", exc)
            return Response(
                {"success": False, "reason": "Verification failed. Please try again."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

    def _verify(self, token_value, otp_code):
        chat_token = ChatToken.objects.select_for_update().get(
            token=token_value
        )

        if chat_token.otp_attempts >= self.MAX_OTP_ATTEMPTS:
            return Response(
                {"success": False, "reason": "Too many incorrect attempts. This chat link has been locked."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not chat_token.is_valid:
            reason = (
                "This chat link has been locked due to too many incorrect attempts."
                if chat_token.is_revoked and chat_token.otp_attempts >= self.MAX_OTP_ATTEMPTS
                else "This chat link has expired or been revoked."
            )
            return Response(
                {"success": False, "reason": reason},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not secrets.compare_digest(
            chat_token.otp_code.encode(), otp_code.encode()
        ):
            chat_token.otp_attempts += 1
            update_fields = ["otp_attempts"]

            if chat_token.otp_attempts >= self.MAX_OTP_ATTEMPTS:
                chat_token.is_revoked = True
                update_fields.append("is_revoked")
                logger.warning(
                    "VerifyOtpView: token locked after max attempts | token=%s",
                    str(token_value)[:8],
                )

            chat_token.save(update_fields=update_fields)

            logger.warning(
                "VerifyOtpView: wrong OTP | token=%s attempts=%d",
                str(token_value)[:8], chat_token.otp_attempts,
            )
            return Response(
                {"success": False, "reason": "Incorrect verification code. Please check your email."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        first_verification = not chat_token.otp_verified
        chat_token.otp_verified = True
        chat_token.otp_attempts = 0
        chat_token.save(update_fields=["otp_verified", "otp_attempts"])
        if first_verification:
            logger.info("otp.verified | vendor=%s", chat_token.vendor_id)
            # The vendor is not a user; only their IP is taken from the request
            log_action(
                action="chat_started",
                entity_type="ChatToken",
                entity_id=str(chat_token.id),
                organization=chat_token.vendor.organization,
                actor=SYSTEM,
                request=self.request,
                details={
                    "vendor": chat_token.vendor.name,
                    "vendor_id": str(chat_token.vendor_id),
                    "started_by": "vendor",
                },
            )

        session_secret, session_expires_at = issue_session_secret(chat_token)
        return Response({
            "success":     True,
            "vendor_id":   str(chat_token.vendor.id),
            "vendor_name": chat_token.vendor.name,
            "session_secret":     session_secret,
            "session_expires_at": session_expires_at.isoformat(),
        })


class WsTicketView(APIView):
    permission_classes = [IsAuthenticated, IsOfficer]

    def post(self, request):
        serializer = WsTicketSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        from vendors.models import Vendor

        vendor = Vendor.objects.filter(
            id=serializer.validated_data["vendor_id"],
            organization=request.user.organization,
        ).first()
        if not vendor:
            return Response(
                {"error": "Vendor not found"}, status=status.HTTP_404_NOT_FOUND
            )

        return Response({
            "ticket":     issue_ws_ticket(request.user, vendor),
            "expires_in": WS_TICKET_TTL_SECONDS,
        })


class VendorHistoryPagination(PageNumberPagination):
    page_size = 50


class VendorHistoryView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [VendorHistoryRateThrottle]

    def get(self, request, token):
        chat_token = ChatToken.objects.select_related("vendor").filter(token=token).first()
        if not (
            chat_token
            and chat_token.is_valid
            and verify_session_secret(request.headers.get("X-Chat-Session"), chat_token)
        ):
            return Response(
                {"error": "Invalid or expired chat session."},
                status=status.HTTP_403_FORBIDDEN,
            )

        messages = (
            chat_token.vendor.messages
            .exclude(message_type="internal_note")
            .order_by("-created_at", "-id")
        )
        paginator = VendorHistoryPagination()
        page = paginator.paginate_queryset(messages, request, view=self)
        return paginator.get_paginated_response(
            VendorHistoryMessageSerializer(page, many=True).data
        )
