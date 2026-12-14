import json
import logging
from datetime import datetime

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer

from audit_logs.context import client_context
from audit_logs.services import scope_ip

from .services import redeem_ws_ticket, verify_session_secret

logger = logging.getLogger(__name__)

CHAT_SUBPROTOCOL = "carbonsentry.chat"


class ChatConsumer(AsyncWebsocketConsumer):

    async def connect(self):
        self.vendor_id = self.scope['url_route']['kwargs']['vendor_id']
        self.group_name = f"chat_vendor_{self.vendor_id}"
        self.authenticated_user = None
        self.vendor_sender_name = None
        self.sender_type = None
        self.revoked = False

        from urllib.parse import parse_qs
        query_string = self.scope.get('query_string', b'').decode()
        params_raw = parse_qs(query_string)
        params = {k: v[0] for k, v in params_raw.items()}

        ticket = params.get('ticket')
        chat_token = params.get('chat_token')
        subprotocol = None

        if ticket:
            
            user = await self._get_user_from_ticket(ticket, self.vendor_id)
            if not user:
                logger.warning("ChatConsumer: invalid ticket on connect | vendor=%s", self.vendor_id)
                await self.close(code=4001)
                return

            if not await self._is_active_officer(user):
                logger.warning("ChatConsumer: non-officer refused | user=%s", user.id)
                await self.close(code=4003)
                return

            vendor_ok = await self._vendor_belongs_to_org(self.vendor_id, user)
            if not vendor_ok:
                logger.warning(
                    "ChatConsumer: officer org mismatch | user=%s vendor=%s",
                    user.id, self.vendor_id
                )
                await self.close(code=4003)
                return

            self.authenticated_user = user
            self.sender_type = 'officer'
            logger.info("ChatConsumer: officer connected | user=%s vendor=%s", user.id, self.vendor_id)

        elif chat_token:
            
            offered = self.scope.get('subprotocols') or []
            token_obj = await self._get_valid_chat_token(chat_token, self.vendor_id)
            self.session_secret = next(
                (
                    p for p in offered
                    if token_obj and verify_session_secret(p, token_obj)
                ),
                None,
            )
            if CHAT_SUBPROTOCOL not in offered or not self.session_secret:
                logger.warning(
                    "ChatConsumer: invalid chat link or session | vendor=%s token=%s",
                    self.vendor_id, chat_token[:8]
                )
                await self.close(code=4002)
                return
            subprotocol = CHAT_SUBPROTOCOL

            self.chat_token_id = token_obj.pk
            self.vendor_sender_name = await self._get_vendor_name(self.vendor_id)
            self.sender_type = 'vendor'
            logger.info("ChatConsumer: vendor connected | vendor=%s", self.vendor_id)

        else:
            logger.warning("ChatConsumer: no auth provided | vendor=%s", self.vendor_id)
            await self.close(code=4000)
            return

        
        await self.channel_layer.group_add(self.group_name, self.channel_name)
        await self.accept(subprotocol=subprotocol)

        
        await self.send(text_data=json.dumps({
            'type': 'connection_established',
            'sender_type': self.sender_type,
            'vendor_id': self.vendor_id,
        }))

    async def disconnect(self, close_code):
        if hasattr(self, 'group_name'):
            await self.channel_layer.group_discard(self.group_name, self.channel_name)
        logger.info(
            "ChatConsumer: disconnected | vendor=%s code=%s sender_type=%s",
            self.vendor_id, close_code, self.sender_type
        )

    async def receive(self, text_data):
        if await self._close_if_disabled():
            return

        try:
            data = json.loads(text_data)
        except json.JSONDecodeError:
            logger.warning("ChatConsumer: invalid JSON received | vendor=%s", self.vendor_id)
            return

        content = data.get('content', '').strip()
        message_type = data.get('message_type', 'vendor_message')

        if not content:
            return

        
        if message_type == 'internal_note' and self.sender_type != 'officer':
            logger.warning("ChatConsumer: vendor tried to send internal note — blocked")
            return

        message = await self._save_message(
            vendor_id=self.vendor_id,
            content=content,
            message_type=message_type,
            sender_type=self.sender_type,
            user=self.authenticated_user,
            vendor_sender_name=self.vendor_sender_name or '',
        )

        if not message:
            logger.error("ChatConsumer: failed to save message | vendor=%s", self.vendor_id)
            return

        payload = {
            'type': 'chat_message',
            'id': str(message['id']),
            'content': content,
            'message_type': message_type,
            'sender_type': self.sender_type,
            'sender_name': message['sender_name'],
            'created_at': message['created_at'],
            'vendor_id': self.vendor_id,
        }

    
        if message_type == 'internal_note':
            payload['internal'] = True

        await self.channel_layer.group_send(self.group_name, payload)

   
    async def chat_message(self, event):
       
        if event.get('internal') and self.sender_type == 'vendor':
            return

        if await self._close_if_disabled():
            return

        await self.send(text_data=json.dumps({
            'type': 'chat_message',
            'id': event['id'],
            'content': event['content'],
            'message_type': event['message_type'],
            'sender_type': event['sender_type'],
            # Vendors never learn which officer wrote, or their email
            'sender_name': (
                "Compliance Officer"
                if self.sender_type == 'vendor' and event['sender_type'] == 'officer'
                else event['sender_name']
            ),
            'created_at': event['created_at'],
        }))


    async def _close_if_disabled(self):
        """Credentials are only checked on connect, so re-check them on use."""
        if self.revoked:
            return True
        if self.sender_type == 'officer':
            still_allowed = (
                await self._is_active_officer(self.authenticated_user)
                and await self._vendor_belongs_to_org(self.vendor_id, self.authenticated_user)
            )
            code = 4001
        else:
            still_allowed, code = await self._is_chat_token_valid(), 4002
        if still_allowed:
            return False
        self.revoked = True
        await self.channel_layer.group_discard(self.group_name, self.channel_name)
        await self.close(code=code)
        return True

    @database_sync_to_async
    def _is_chat_token_valid(self):
        from communication.models import ChatToken
        token = ChatToken.objects.filter(pk=self.chat_token_id).first()
        return bool(
            token and token.is_valid
            and verify_session_secret(self.session_secret, token)
        )

    @database_sync_to_async
    def _is_active_officer(self, user):
        from django.contrib.auth import get_user_model
        User = get_user_model()
        current = User.objects.filter(
            pk=user.pk, is_active=True, role=User.Role.OFFICER
        ).first()
        return bool(current and not current.is_access_restricted)

    @database_sync_to_async
    def _get_user_from_ticket(self, ticket, vendor_id):
        from django.contrib.auth import get_user_model
        User = get_user_model()

        data = redeem_ws_ticket(ticket)
        if not data or data['vendor_id'] != vendor_id:
            return None
        user = User.objects.filter(pk=data['user_id'], is_active=True).first()
        return None if not user or user.is_access_restricted else user

    @database_sync_to_async
    def _vendor_belongs_to_org(self, vendor_id, user):
        try:
            from django.contrib.auth import get_user_model
            from vendors.models import Vendor
            # Read the organization from the database, not the connect-time object
            return Vendor.objects.filter(
                id=vendor_id,
                organization_id__in=get_user_model().objects.filter(
                    pk=user.pk
                ).values('organization_id'),
            ).exists()
        except Exception:
            return False

    @database_sync_to_async
    def _get_valid_chat_token(self, token_string, vendor_id):
        try:
            from communication.models import ChatToken
            token = ChatToken.objects.get(
                token=token_string,
                vendor__id=vendor_id,
            )
            if not token.is_valid:
                return None
            
            if not token.otp_verified:
                logger.warning(
                    "_get_valid_chat_token: OTP not verified yet | vendor=%s", vendor_id
                )
                return None
            
            return token
        
        except ChatToken.DoesNotExist:
            return None
        except Exception as exc:
            # The error text can contain the token itself
            logger.error("_get_valid_chat_token error: %s", type(exc).__name__)
            return None

    @database_sync_to_async
    def _get_vendor_name(self, vendor_id):
        try:
            from vendors.models import Vendor
            vendor = Vendor.objects.get(id=vendor_id)
            return vendor.name
        except Exception:
            return 'Vendor'

    @database_sync_to_async
    def _save_message(self, vendor_id, content, message_type, sender_type, user, vendor_sender_name):
        try:
            from communication.models import Message
            from vendors.models import Vendor

            vendor = Vendor.objects.get(id=vendor_id)

            # Gives the message's audit entry the socket's client IP
            with client_context(ip=scope_ip(self.scope)):
                msg = Message.objects.create(
                    vendor=vendor,
                    message_type=message_type,
                    sender_type=sender_type,
                    sender=user if sender_type == 'officer' else None,
                    vendor_sender_name=vendor_sender_name if sender_type == 'vendor' else '',
                    content=content,
                )

            sender_name = (
                (user.full_name or user.email) if sender_type == 'officer'
                else (vendor_sender_name or vendor.name)
            )

            return {
                'id': str(msg.id),
                'sender_name': sender_name,
                'created_at': msg.created_at.isoformat(),
            }
        except Exception as exc:
            logger.exception("_save_message error: %s", str(exc))
            return None