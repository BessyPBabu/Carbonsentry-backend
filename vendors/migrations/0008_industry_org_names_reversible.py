from django.db import migrations
from django.db.models import Count


def rename_duplicate_industries(apps, schema_editor):
    """Make names globally unique again so 0007 can restore unique=True."""
    Industry = apps.get_model("vendors", "Industry")
    db = schema_editor.connection.alias
    duplicated = (
        Industry.objects.using(db).values("name")
        .annotate(total=Count("id")).filter(total__gt=1)
        .values_list("name", flat=True)
    )
    for name in list(duplicated):
        rows = list(Industry.objects.using(db).filter(name=name).order_by("id"))
        # The global row, if there is one, keeps its name.
        rows.sort(key=lambda row: row.organization_id is not None)
        for row in rows[1:]:
            suffix = f" ({row.id.hex})"
            row.name = row.name[: 255 - len(suffix)] + suffix
            row.save(update_fields=["name"])


class Migration(migrations.Migration):

    dependencies = [
        ("vendors", "0007_industry_documenttype_organization"),
    ]

    operations = [
        migrations.RunPython(migrations.RunPython.noop, rename_duplicate_industries),
    ]
