from rest_framework import serializers

from accounts.models import User
from .models import AuditLog


def visible_details(log, request):
    """details as the requester may see it: review comments are for officers only."""
    role = getattr(getattr(request, "user", None), "role", None)
    if log.action != "review_resolved" or role == User.Role.OFFICER:
        return log.details
    return {key: value for key, value in (log.details or {}).items() if key != "comment"}


AI_ACTIONS = ("validation_completed", "validation_failed")


def actor_email(log):
    if log.actor:
        return log.actor.email
    stored = (log.details or {}).get("actor_email")
    if stored:
        return stored
    return "AI" if log.action in AI_ACTIONS else "system"


def actor_name(log):
    if log.actor:
        return log.actor.full_name or log.actor.email
    details = log.details or {}
    stored = details.get("actor_name") or details.get("actor_email")
    if stored:
        return stored
    return "AI" if log.action in AI_ACTIONS else "System"


class AuditLogSerializer(serializers.ModelSerializer):
    actor_email = serializers.SerializerMethodField()
    actor_name  = serializers.SerializerMethodField()
    details     = serializers.SerializerMethodField()

    class Meta:
        model = AuditLog
        fields = [
            "id", "action", "entity_type", "entity_id",
            "details", "ip_address", "created_at",
            "actor", "actor_email", "actor_name",
        ]
        read_only_fields = fields

    def get_details(self, obj):
        return visible_details(obj, self.context.get("request"))

    def get_actor_email(self, obj):
        return actor_email(obj)

    def get_actor_name(self, obj):
        return actor_name(obj)