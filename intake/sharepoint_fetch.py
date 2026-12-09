"""Downloads new files from the SharePoint Uploads folder and registers them.

Nothing is moved or deleted here. The files stay in Uploads until they have been sent to the TMS.
"""
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from django.conf import settings

from intake.models import Document
from intake.services import MEDIA_TYPES, register_file

TEMP_NAME = re.compile(r"^(~\$|\.~|\._)|\.(tmp|part|crdownload)$", re.IGNORECASE)


@dataclass
class Skipped:
    name: str
    reason: str
    web_url: str = ""


@dataclass
class FetchSummary:
    added: int = 0
    already_known: int = 0
    duplicates: int = 0
    stopped_reason: str = ""
    skipped: list[Skipped] = field(default_factory=list)


def safe_local_name(item_id: str, name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._ -]", "_", name).strip(" .") or "file"
    return f"{re.sub(r'[^A-Za-z0-9]', '', item_id)[:16]}_{cleaned}"


def fetch_uploads(client, config, dry_run=False, now=None, write=lambda message: None) -> FetchSummary:
    sp = config.sharepoint
    now = now or datetime.now(timezone.utc)
    summary = FetchSummary()
    target = Path(settings.BASE_DIR) / "data" / "sharepoint"
    cap = config.max_pipeline_docs_per_run

    for remote in client.list_files(sp.uploads_folder):
        if not remote.is_file:
            continue
        if TEMP_NAME.search(remote.name):
            summary.skipped.append(Skipped(remote.name, "temporary file, ignored", remote.web_url))
            continue
        if Document.objects.filter(sp_item_id=remote.item_id).exists():
            summary.already_known += 1
            continue
        if Path(remote.name).suffix.lower() not in MEDIA_TYPES:
            summary.skipped.append(Skipped(remote.name, "unsupported file type, only PDF and image files are read", remote.web_url))
            write(f"  skipped, unsupported type: {remote.name}")
            continue
        if remote.size > sp.max_file_bytes:
            summary.skipped.append(Skipped(remote.name, "larger than 20 MB", remote.web_url))
            write(f"  skipped, too large: {remote.name}")
            continue
        if remote.modified and (now - remote.modified).total_seconds() < sp.min_age_seconds:
            write(f"  waiting, still being uploaded: {remote.name}")
            continue
        if summary.added + summary.duplicates >= cap:
            summary.stopped_reason = f"Reached the per-run cap of {cap} new files. The rest will be fetched next run."
            break
        if dry_run:
            summary.added += 1
            write(f"  would fetch: {remote.name}")
            continue

        local = target / safe_local_name(remote.item_id, remote.name)
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_bytes(client.download(remote))
        outcome = register_file(
            local, write, file_name=remote.name, sp_item_id=remote.item_id, sp_etag=remote.etag, sp_web_url=remote.web_url,
        )
        if outcome == "duplicate":
            summary.duplicates += 1
            summary.skipped.append(Skipped(remote.name, "exact copy of a file already registered, remove it from Uploads", remote.web_url))
            local.unlink(missing_ok=True)
        elif outcome == "unsupported":
            summary.skipped.append(Skipped(remote.name, "unsupported file type", remote.web_url))
        else:
            summary.added += 1
    return summary
