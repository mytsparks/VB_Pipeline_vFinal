import hashlib
import mimetypes
import re
from dataclasses import dataclass
from pathlib import Path

from django.conf import settings

from intake.models import Document

MEDIA_TYPES = {
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}


@dataclass
class IngestSummary:
    added: int = 0
    duplicates: int = 0
    unsupported: int = 0


def classify_source(path: Path) -> str:
    """Only files under data/synthetic count as synthetic. Everything else is treated as real."""
    synthetic_dir = (Path(settings.BASE_DIR) / "data" / "synthetic").resolve()
    return Document.Source.SYNTHETIC if synthetic_dir in path.resolve().parents else Document.Source.REAL


def _stored_path(path: Path) -> str:
    try:
        return path.resolve().relative_to(Path(settings.BASE_DIR).resolve()).as_posix()
    except ValueError:
        return str(path.resolve())


def estimate_pages(data: bytes, media_type: str) -> int:
    """Rough PDF page count from the file structure. Only used for cost estimates."""
    if media_type != "application/pdf":
        return 1
    count = len(re.findall(rb"/Type\s*/Page(?![a-zA-Z])", data))
    return max(count, 1)


def register_file(path: Path, write=lambda message: None, **extra) -> str:
    """Register one file. Returns added, duplicate or unsupported. Extra values are saved on the Document."""
    media_type = MEDIA_TYPES.get(path.suffix.lower())
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if Document.objects.filter(content_hash=digest).exists():
        write(f"  duplicate, skipped: {path.name}")
        return "duplicate"
    if media_type is None:
        status, outcome = Document.Status.UNSUPPORTED, "unsupported"
        write(f"  unsupported type, recorded: {path.name}")
    else:
        status, outcome = Document.Status.INGESTED, "added"
        write(f"  added: {path.name}")
    values = {"file_name": path.name, **extra}
    Document.objects.create(
        path=_stored_path(path),
        content_hash=digest,
        size_bytes=len(data),
        media_type=media_type or (mimetypes.guess_type(path.name)[0] or ""),
        page_count=estimate_pages(data, media_type or ""),
        source=classify_source(path),
        status=status,
        **values,
    )
    return outcome


def ingest_folder(folder: Path, out=None) -> IngestSummary:
    """Register files from a folder. Originals are only read, never changed or moved."""
    summary = IngestSummary()
    write = out or (lambda message: None)
    for path in sorted(p for p in folder.rglob("*") if p.is_file() and "shipments" not in p.relative_to(folder).parts):
        outcome = register_file(path, write)
        if outcome == "added":
            summary.added += 1
        elif outcome == "duplicate":
            summary.duplicates += 1
        else:
            summary.unsupported += 1
    return summary


def resolve_local_path(document: Document, sharepoint_client=None) -> Path:
    """Where the file is on disk. A SharePoint file missing from disk is downloaded again, because the
    hosted container loses its files after every run. Returns the path even when the file is still missing."""
    path = Path(document.path)
    path = path if path.is_absolute() else Path(settings.BASE_DIR) / path
    if path.exists() or not document.sp_item_id:
        return path
    from sharepoint.factory import get_sharepoint_client

    client = sharepoint_client or get_sharepoint_client(settings.APP)
    if client is None:
        return path
    try:
        data = client.download(client.get_item(document.sp_item_id))
    except Exception:
        return path
    if hashlib.sha256(data).hexdigest() != document.content_hash:
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path
