from rest_framework import serializers

from accounts.models import User
from .models import AuditLog


def visible_details(log, request):
    """details as the requester may see it: review comments are for officers only."""
    role = getattr(getattr(request, "user", None), "role", None)
    if log.action != "review_resolved" or role == User.Role.OFFICER:
        return log.details
    return {key: value for key, value in (log.details or {}).items() if key != "comment"}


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
        return obj.actor.email if obj.actor else "system"

    def get_actor_name(self, obj):
        if not obj.actor:
            return "System"
        return obj.actor.full_name or obj.actor.email