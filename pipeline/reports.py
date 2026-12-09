"""The two reports saved for every hosted run.

- All invoices log. One row for every invoice (or file) the run worked on.
- Needs manual review log. Every file still in Uploads that a person has to deal with, and why.

Neither report contains tokens, keys or the text of an invoice. Only extracted business fields are listed.
"""
import csv
import io
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from extraction.models import ExtractionRun
from extraction.services import current_invoices
from intake.models import Document
from matching.models import MatchResult
from processing.models import TmsWrite
from processing.services import written_for

ALL_COLUMNS = [
    "File", "Invoice number", "Carrier", "Shipment", "Currency", "Total", "Extraction confidence",
    "Match result", "Flags", "TMS result", "TMS reference", "Moved to Processed", "Notes",
]
MANUAL_COLUMNS = ["File", "Invoice number", "Carrier", "Shipment", "Total", "Problem", "What to do", "Link to file"]


@dataclass
class ReportFiles:
    all_invoices: tuple[str, bytes]
    manual_review: tuple[str, bytes]
    summary: tuple[str, bytes] | None = None


def _cell(value) -> str:
    """Stops spreadsheet programs from running text that starts like a formula."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@") else text


def _csv(columns, rows) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(columns)
    for row in rows:
        writer.writerow([_cell(value) for value in row])
    return buffer.getvalue().encode("utf-8-sig")


def tms_result(invoice, mode: str, match=None) -> tuple[str, str]:
    write = written_for(match, mode)
    if write is not None:
        if not write.sent:
            label = "already in the TMS" if write.readback_ok else "already in the TMS, read back did not confirm the invoice details"
            return label, write.reference
        return ("attached" if write.readback_ok else "written, read back did not confirm"), write.reference
    failed = TmsWrite.objects.filter(invoice=invoice, mode=mode, status=TmsWrite.Status.FAILED).order_by("id").last()
    if failed:
        return f"failed: {failed.error[:200]}", ""
    if match is not None and match.can_process and match.approved_at is None and match.outcome == MatchResult.Outcome.READY:
        return "not sent, waiting for approval or a later phase", ""
    return "not sent", ""


def flag_text(match) -> str:
    if match is None:
        return ""
    return "; ".join(f"{flag.flag_type.name}" for flag in match.flags.select_related("flag_type"))


def touched_documents(started_at):
    ids = set(Document.objects.filter(created_at__gte=started_at).values_list("id", flat=True))
    ids |= set(ExtractionRun.objects.filter(created_at__gte=started_at).values_list("document_id", flat=True))
    ids |= set(TmsWrite.objects.filter(created_at__gte=started_at).values_list("invoice__document_id", flat=True))
    ids |= set(Document.objects.filter(moved_at__gte=started_at).values_list("id", flat=True))
    return Document.objects.filter(id__in=ids).order_by("id")


def all_invoices_rows(started_at, mode: str) -> list[list]:
    rows = []
    for document in touched_documents(started_at):
        invoices = list(current_invoices().filter(document=document).order_by("position"))
        moved = "yes" if document.moved_at else "no"
        if not invoices:
            rows.append([document.file_name, "", "", "", "", "", "", "", "", "", "", moved, document.get_status_display()])
            continue
        for invoice in invoices:
            match = MatchResult.objects.filter(invoice=invoice).select_related("shipment").first()
            result, reference = tms_result(invoice, mode, match)
            rows.append([
                document.file_name, invoice.invoice_number, invoice.carrier_name, invoice.shipment_id, invoice.currency,
                invoice.total_amount, f"{invoice.overall_confidence:.2f}", match.get_outcome_display() if match else "not matched",
                flag_text(match), result, reference, moved, "",
            ])
    return rows


def manual_review_rows(mode: str, fetch_skipped=(), move_failures=()) -> list[list]:
    rows = []
    config = settings.APP
    for document in Document.objects.filter(moved_at__isnull=True).exclude(sp_item_id="").order_by("id"):
        link = document.sp_web_url
        base = [document.file_name]
        if document.status == Document.Status.UNSUPPORTED:
            rows.append(base + ["", "", "", "", "Unsupported file type", "Remove it from Uploads or upload a PDF or image version.", link])
        elif document.status == Document.Status.NEEDS_REVIEW:
            last = document.extraction_runs.order_by("id").last()
            reason = (last.error if last and last.error else "Extraction failed")[:200]
            rows.append(base + ["", "", "", "", f"Could not be read ({reason})", "Enter this invoice by hand in the TMS, then remove the file from Uploads.", link])
        elif document.status == Document.Status.NON_INVOICE:
            rows.append(base + ["", "", "", "", "Not an invoice", "Remove it from Uploads or file it somewhere else.", link])
        elif document.status == Document.Status.INGESTED and document.source == Document.Source.REAL and not config.allow_real_invoices_to_llm:
            rows.append(base + ["", "", "", "", "Blocked by the real invoice setting (ALLOW_REAL_INVOICES_TO_LLM is false)", "Ask the project team to enable it, or enter the invoice by hand.", link])
        elif document.status == Document.Status.EXTRACTED:
            for invoice in current_invoices().filter(document=document).order_by("position"):
                match = MatchResult.objects.filter(invoice=invoice).select_related("shipment").first()
                result, _reference = tms_result(invoice, mode, match)
                if result in ("attached", "already in the TMS") or match is None:
                    continue
                identity = [invoice.invoice_number, invoice.carrier_name, invoice.shipment_id, invoice.total_amount]
                if match.outcome == MatchResult.Outcome.NEEDS_REVIEW:
                    flags = flag_text(match) or "no matching shipment"
                    since = f"held since {match.created_at:%Y-%m-%d}"
                    if match.created_at < timezone.now() - timedelta(days=config.held_recheck_days):
                        since += ", no longer re-checked automatically"
                    rows.append(base[:1] + identity + [f"Held for review ({flags}; {since})", "Check the flags. Enter it by hand, or approve it with an override note.", link])
                elif result.startswith(("failed", "written", "already in the TMS,")):
                    rows.append(base[:1] + identity + [f"TMS write problem ({result})", "Check the shipment in the TMS, then run again.", link])
    for item in fetch_skipped:
        rows.append([item.name, "", "", "", "", f"Skipped ({item.reason})", "Fix the file in Uploads.", item.web_url])
    for name, error in move_failures:
        rows.append([name, "", "", "", "", f"Attached in the TMS but could not be moved ({error[:150]})", "Move the file to Processed by hand.", ""])
    return rows


def build_reports(run, fetch_skipped=(), move_failures=()) -> ReportFiles:
    stamp = run.started_at.strftime("%Y%m%d-%H%M%S")
    prefix = f"run-{stamp}-{run.trigger}"
    return ReportFiles(
        all_invoices=(f"{prefix}-all-invoices.csv", _csv(ALL_COLUMNS, all_invoices_rows(run.started_at, run.tms_mode))),
        manual_review=(f"{prefix}-needs-manual-review.csv", _csv(MANUAL_COLUMNS, manual_review_rows(run.tms_mode, fetch_skipped, move_failures))),
        summary=(f"{prefix}-summary-today.csv", today_summary(run.tms_mode)),
    )


def today_summary(mode: str) -> bytes:
    """Efficiency figures for files registered today (Eastern), saved next to the two run reports."""
    from processing.services import start_of_today
    from reporting.services import efficiency_snapshot, summary_csv

    return summary_csv(efficiency_snapshot(mode, since=start_of_today()), settings.APP.manual_minutes_per_invoice)
