from django.contrib import admin

from .models import AuditLog


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    """The trail is append-only: it can be read here, never changed."""

    list_display = ("created_at", "organization", "actor", "action", "entity_type", "ip_address")
    list_filter = ("action", "organization")
    list_select_related = ("actor", "organization")
    search_fields = ("entity_id", "actor__email")
    actions = None

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
