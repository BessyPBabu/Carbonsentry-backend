import os

from django.db import migrations


def backfill(apps, schema_editor):
    Document = apps.get_model("vendors", "Document")
    DocumentVersion = apps.get_model("vendors", "DocumentVersion")
    documents = (
        Document.objects.exclude(file="").exclude(file__isnull=True)
        .filter(versions__isnull=True)
    )
    for document in documents.iterator():
        name = os.path.basename(document.file.name)[:255]
        try:
            size = document.file.size
        except OSError:
            size = None  # the file is no longer on disk
        Document.objects.filter(pk=document.pk).update(file_name=name, file_size=size)
        DocumentVersion.objects.create(
            document=document,
            file=document.file.name,
            file_name=name,
            file_size=size,
            uploaded_at=document.uploaded_at,
            expiry_date=document.expiry_date,
            version_number=1,
        )


class Migration(migrations.Migration):
    dependencies = [("vendors", "0010_document_file_name_document_file_size_and_more")]

    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
