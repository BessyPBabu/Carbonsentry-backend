"""Keeps a validation run from writing over a file uploaded after it started."""
from contextlib import contextmanager

from django.apps import apps
from django.db import transaction


class StaleRun(Exception):
    """The document's file was replaced; this run's results no longer apply."""


@contextmanager
def current_run(document_id, file_name):
    """Lock the document for a write, provided it still holds the run's file."""
    Document = apps.get_model("vendors", "Document")
    with transaction.atomic():
        document = Document.objects.select_for_update().filter(pk=document_id).first()
        if document is None or (document.file.name or "") != file_name:
            raise StaleRun(str(document_id))
        yield document
