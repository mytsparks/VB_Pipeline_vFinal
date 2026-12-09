"""Run lock and the step that moves finished files from Uploads to Processed."""
from dataclasses import dataclass, field
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.utils import timezone

from extraction.services import current_invoices
from intake.models import Document
from pipeline.models import PipelineRun, RunRequest
from processing.services import written_for
from sharepoint.guard import SharePointAuthError, SharePointError

STALE_AFTER = timedelta(hours=2)


class AlreadyRunning(Exception):
    pass


def start_run(trigger: str, triggered_by: str, tms_mode: str, dry_run: bool, phase: str = "") -> PipelineRun:
    """Create the running row. Raises AlreadyRunning when another run holds the lock."""
    PipelineRun.objects.filter(status=PipelineRun.Status.RUNNING, started_at__lt=timezone.now() - STALE_AFTER).update(
        status=PipelineRun.Status.CRASHED, finished_at=timezone.now()
    )
    try:
        with transaction.atomic():
            return PipelineRun.objects.create(trigger=trigger, triggered_by=triggered_by, tms_mode=tms_mode, dry_run=dry_run, phase=phase)
    except IntegrityError as exc:
        raise AlreadyRunning("Another pipeline run is still in progress.") from exc


def pending_requests():
    return RunRequest.objects.filter(consumed_at__isnull=True).order_by("id")


def claim_requests(run: PipelineRun) -> None:
    """A run that has started takes every waiting Run now request, so one click gives exactly one run."""
    waiting = list(pending_requests())
    if not waiting:
        return
    RunRequest.objects.filter(pk__in=[r.pk for r in waiting]).update(consumed_at=timezone.now())
    run.trigger = PipelineRun.Trigger.MANUAL
    run.triggered_by = waiting[0].requested_by
    run.save(update_fields=["trigger", "triggered_by"])


def last_scheduled_start():
    run = PipelineRun.objects.filter(trigger=PipelineRun.Trigger.SCHEDULED).order_by("-started_at").first()
    return run.started_at if run else None


def finish_run(run: PipelineRun, status: str, counts: dict, errors: list[str]) -> None:
    run.status = status
    run.finished_at = timezone.now()
    run.counts = counts
    run.errors = errors[:50]
    run.save()


def is_attached_in_tms(document: Document, mode: str) -> tuple[bool, str]:
    """True only when every invoice in the file was written to the TMS and confirmed on read back."""
    invoices = list(current_invoices().filter(document=document).select_related("document", "match_result__shipment"))
    if not invoices:
        return False, "no invoice was extracted from this file"
    for invoice in invoices:
        label = invoice.invoice_number or f"invoice {invoice.position}"
        write = written_for(getattr(invoice, "match_result", None), mode)
        if write is None:
            return False, f"{label} has not been sent to the TMS"
        if not write.readback_ok:
            return False, f"{label} was written but the read back did not confirm it"
    return True, ""


@dataclass
class MoveSummary:
    moved: int = 0
    waiting: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)
    stopped_reason: str = ""


def move_finished(client, config, tms_mode: str, dry_run: bool = False, write=lambda message: None) -> MoveSummary:
    """Move each SharePoint file whose invoices are all attached in the TMS from Uploads to Processed."""
    sp = config.sharepoint
    summary = MoveSummary()
    candidates = Document.objects.filter(moved_at__isnull=True).exclude(sp_item_id="").order_by("id")
    cap = config.max_pipeline_docs_per_run
    for document in candidates:
        done, _reason = is_attached_in_tms(document, tms_mode)
        if not done:
            summary.waiting += 1
            continue
        if not sp.move_processed or dry_run:
            write(f"  would move to {sp.processed_folder}: {document.file_name}")
            summary.waiting += 1
            continue
        if summary.moved >= cap:
            summary.stopped_reason = f"Reached the per-run cap of {cap} moves. The rest will move next run."
            break
        stamp = timezone.now().strftime("%Y%m%d-%H%M%S")
        try:
            remote = client.move(document.sp_item_id, sp.processed_folder, f"{stamp}_{document.file_name}")
        except SharePointAuthError:
            raise
        except SharePointError as exc:
            # A failed move is a warning. The outcome is already saved, so the next run only retries the move.
            summary.failed.append((document.file_name, str(exc)))
            write(f"  could not move {document.file_name}: {exc}")
            continue
        document.moved_at = timezone.now()
        document.sp_web_url = remote.web_url or document.sp_web_url
        document.save(update_fields=["moved_at", "sp_web_url"])
        summary.moved += 1
        write(f"  moved to {sp.processed_folder}: {document.file_name}")
    return summary
