from django.db import migrations
from django.db.models import F

INVITABLE = ("officer", "viewer")


def to_pending(apps, schema_editor):
    User = apps.get_model("accounts", "User")
    User.objects.filter(
        is_active=False,
        password__startswith="!",  # unusable password: never set one
        role__in=INVITABLE,
        last_login__isnull=True,
    ).update(intended_role=F("role"), role="user", is_active=True)


def from_pending(apps, schema_editor):
    User = apps.get_model("accounts", "User")
    pending = User.objects.filter(role="user", intended_role__in=INVITABLE)
    # The old code expects an invitee without a password to be inactive
    pending.filter(password__startswith="!").update(role=F("intended_role"), is_active=False)
    pending.update(role=F("intended_role"))


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0004_pending_role_and_disable"),
    ]

    operations = [
        migrations.RunPython(to_pending, from_pending),
    ]
