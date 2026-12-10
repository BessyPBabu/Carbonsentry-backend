"""Content-based file type detection for vendor documents."""
import filetype

MIME_EXTENSIONS = {
    "application/pdf": (".pdf",),
    "image/jpeg": (".jpg", ".jpeg"),
    "image/png": (".png",),
    "image/webp": (".webp",),
    "image/tiff": (".tif", ".tiff"),
}
ALLOWED_EXTENSIONS = tuple(e for exts in MIME_EXTENSIONS.values() for e in exts)


def sniff_mime(fileobj) -> str | None:
    """Return the allowed MIME type matching the magic bytes, else None."""
    fileobj.seek(0)
    header = fileobj.read(8192)
    fileobj.seek(0)
    kind = filetype.guess(header)
    return kind.mime if kind and kind.mime in MIME_EXTENSIONS else None
