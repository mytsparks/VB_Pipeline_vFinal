"""Sends invoices that passed matching (or were approved by a person) to the TMS.

Each invoice produces one write in Turvo document mode, the invoice file uploaded to the shipment with its invoice
number, dates and amount. Before that write, in order:

1. The kill switch is checked. While writes are paused nothing is sent.
2. If an earlier run already wrote this file for this invoice and shipment, nothing is sent. The idempotency key is
   built from the file hash, the shipment and the invoice number, so extracting the file again cannot write it twice.
3. The shipment is read again and the comparison is run again. If the invoice is no longer ready, or an overridden
   invoice now has a flag the person did not accept, nothing is sent and the new result is saved.
4. When ATTACH_REQUIRE_APPROVAL is true, the invoice must be approved by a person for the comparison stored now.
5. The shipment's documents are checked for this file and invoice. If it is already there, nothing is uploaded.

After the write, the document list and the document itself are read back to confirm Turvo kept the invoice number
and amount. Failures are recorded and the run carries on, except a rejected sign in, which stops the run.
"""
import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from django.utils import timezone

from config import phase
from intake.services import resolve_local_path
from matching.models import MatchResult
from matching.services import evaluate, fingerprint, save_match
from processing.models import TmsWrite, WriteControl
from tms.base import RequestCapReached, TmsAuthError, TmsClient, TmsError, WritesNotAllowed

OPERATION = TmsWrite.Operation.ATTACH_DOCUMENT
AMOUNT_TOLERANCE = Decimal("0.01")


class ProcessAborted(Exception):
    """The run must stop, for example because credentials were rejected."""


class WritesPaused(ProcessAborted):
    """The kill switch is on. The run stops without sending anything more."""


class WriteBudget:
    def __init__(self, limit: int):
        self.remaining = max(limit, 0)

    def use(self) -> None:
        self.remaining -= 1


@dataclass
class ProcessResult:
    # processed, discrepancy, already_done, failed, dry_run, stopped, changed, needs_approval
    status: str
    messages: list[str] = field(default_factory=list)


# Keys and ledger -----------------------------------------------------------------------------


def _normalize_number(value: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (value or "").upper())


def write_key(invoice, shipment_id: str) -> str:
    """Stable across extractions of the same file. One file, one shipment, one invoice number, one write."""
    return f"attach-{invoice.document.content_hash[:24]}-{shipment_id}-{_normalize_number(invoice.invoice_number)}"


def marker(invoice) -> str:
    """Written into the Turvo document description, so the document can be recognised later without our database."""
    return f"vbp:{invoice.document.content_hash[:16]}:{_normalize_number(invoice.invoice_number)}"


def successful_write(invoice, shipment_id: str, mode: str) -> TmsWrite | None:
    return TmsWrite.objects.filter(
        idempotency_key=write_key(invoice, shipment_id), mode=mode, status=TmsWrite.Status.SUCCESS,
    ).first()


def written_for(match, mode: str) -> TmsWrite | None:
    """The successful write for this match, or None. The one place that decides whether an invoice is done."""
    if match is None or match.shipment is None:
        return None
    return successful_write(match.invoice, match.shipment.shipment_id, mode)


# Controls ------------------------------------------------------------------------------------


def writes_paused() -> tuple[bool, str]:
    """The kill switch. When the setting cannot be read, writes count as paused."""
    try:
        control = WriteControl.load()
    except Exception:
        return True, "The kill switch could not be read, so writes are treated as paused."
    if control.paused:
        who = f" by {control.changed_by}" if control.changed_by else ""
        why = f" ({control.reason})" if control.reason else ""
        return True, f"Writes are paused{who}{why}."
    return False, ""


def set_paused(paused: bool, by: str, reason: str = "") -> WriteControl:
    control = WriteControl.load()
    control.paused, control.changed_by, control.reason, control.changed_at = paused, by, reason[:300], timezone.now()
    control.save()
    return control


def start_of_today() -> datetime:
    from pipeline.schedule import EASTERN

    return timezone.now().astimezone(EASTERN).replace(hour=0, minute=0, second=0, microsecond=0)


def writes_today(mode: str) -> int:
    """Uploads sent today (Eastern time), whether they succeeded or not."""
    return TmsWrite.objects.filter(mode=mode, sent=True, created_at__gte=start_of_today()).count()


def budget_for_run(config, mode: str) -> WriteBudget:
    """The smaller of the per-run cap and what is left of the daily cap."""
    return WriteBudget(min(config.tms_max_writes_per_run, config.tms_max_writes_per_day - writes_today(mode)))


# Processing ----------------------------------------------------------------------------------


def build_summary(match, order=None) -> dict:
    invoice, document = match.invoice, match.invoice.document
    return {
        "shipment_id": match.shipment.shipment_id,
        "order_id": order.order_id if order else match.order_id,
        "file_name": document.file_name,
        "media_type": document.media_type,
        "bytes": document.size_bytes,
        "invoice_number": invoice.invoice_number,
        "invoice_date": invoice.invoice_date.isoformat() if invoice.invoice_date else None,
        "amount": str(invoice.total_amount),
        "currency": invoice.currency or match.shipment.currency,
        "carrier": invoice.carrier_name,
        "description": f"Carrier invoice {invoice.invoice_number}, added by the AP invoice automation ({marker(invoice)})",
    }


def _record(match, run, mode, status, summary, **extra) -> TmsWrite:
    return TmsWrite.objects.create(
        invoice=match.invoice, processing_run=run, operation=OPERATION, idempotency_key=write_key(match.invoice, match.shipment.shipment_id),
        mode=mode, shipment_id=match.shipment.shipment_id, status=status, request_summary=summary, **extra,
    )


def recheck(match, tms, config) -> tuple[bool, object, str]:
    """Compare again against the shipment as it is now. Returns (still ok, evaluation, reason)."""
    override_id = match.shipment.shipment_id if match.shipment_confirmed_by_user else ""
    result = evaluate(match.invoice, tms, config, shipment_id_override=override_id)
    if result.shipment is None or result.shipment.shipment_id != match.shipment.shipment_id:
        return False, result, "The shipment could not be found again in the TMS."
    if match.outcome == MatchResult.Outcome.READY:
        if result.outcome != MatchResult.Outcome.READY:
            names = ", ".join(sorted({flag.code for flag in result.flags})) or "a change on the shipment"
            return False, result, f"The invoice is no longer ready ({names})."
        return True, result, ""
    accepted = set(match.overridden_flags or [])
    new = sorted({flag.code for flag in result.flags} - accepted)
    if new:
        return False, result, f"A flag the override did not cover was raised ({', '.join(new)})."
    return True, result, ""


def _confirm(tms, shipment, reference: str, invoice, invoice_marker: str) -> tuple[bool, bool]:
    """Read back. Returns (document visible, invoice number and amount kept by Turvo)."""
    documents = tms.list_documents(shipment)
    visible = any(d.document_id == reference or invoice_marker in d.description for d in documents)
    if not visible or not reference:
        return visible, False
    stored = tms.read_document(reference)
    number_ok = _normalize_number(stored.invoice_number) == _normalize_number(invoice.invoice_number)
    amount_ok = stored.amount is not None and invoice.total_amount is not None and abs(stored.amount - invoice.total_amount) <= AMOUNT_TOLERANCE
    if not (number_ok and amount_ok):
        # Turvo may record the invoice on the carrier order instead of the document. Accept that as confirmation.
        refreshed = tms.refresh(shipment.shipment_id)
        recorded = refreshed is not None and any(
            _normalize_number(existing.invoice_number) == _normalize_number(invoice.invoice_number)
            for order in refreshed.carrier_orders for existing in order.invoices
        )
        return visible, recorded
    return visible, True


def process_match(match, tms: TmsClient, budget: WriteBudget, config, dry_run: bool = False, processing_run=None) -> ProcessResult:
    invoice, mode = match.invoice, tms.mode
    if written_for(match, mode):
        return ProcessResult("already_done", ["Already written to the TMS in an earlier run. Nothing sent."])
    summary = build_summary(match)
    if dry_run:
        return ProcessResult("dry_run", [f"Would attach {summary['file_name']} as invoice {invoice.invoice_number} on {summary['shipment_id']}"])

    paused, why = writes_paused()
    if paused:
        raise WritesPaused(why)

    # The document may already be in the TMS, for example when an earlier write's record was lost. Then nothing is sent.
    fresh = tms.refresh(match.shipment.shipment_id)
    invoice_marker = marker(invoice)
    existing = next((d for d in fresh.documents if invoice_marker in d.description), None) if fresh else None
    if existing:
        write = _record(match, processing_run, mode, TmsWrite.Status.SUCCESS, summary, sent=False, reference=existing.document_id,
                        response={"note": "Already attached in the TMS, nothing uploaded."})
        visible, kept = _confirm(tms, fresh, existing.document_id, invoice, invoice_marker)
        write.readback_ok = visible and kept
        write.save(update_fields=["readback_ok"])
        return ProcessResult("already_done", [f"The document was already on the shipment in the TMS ({existing.document_id}). Nothing uploaded."])

    if phase.needs_approval(config) and not match.is_approved:
        return ProcessResult("needs_approval", ["Waiting for a person to approve it (ATTACH_REQUIRE_APPROVAL is true)."])

    ok, result, reason = recheck(match, tms, config)
    if not ok:
        save_match(invoice, result)
        return ProcessResult("changed", [f"Not sent. {reason} The new result was saved for review."])
    if phase.needs_approval(config) and fingerprint(result) != match.approved_fingerprint:
        save_match(invoice, result)
        return ProcessResult("changed", ["Not sent. The comparison changed after it was approved, so it needs approving again."])
    shipment, order = result.shipment, result.order
    summary = build_summary(match, order)
    approved_by = match.approved_by if match.is_approved else ""

    if budget.remaining <= 0:
        return ProcessResult("stopped", ["The write cap for this run or for today was reached. It will be sent in a later run."])
    path = resolve_local_path(invoice.document)
    if not path.exists():
        _record(match, processing_run, mode, TmsWrite.Status.FAILED, summary, sent=False,
                error=f"The original file {invoice.document.file_name} is missing from disk.")
        return ProcessResult("failed", [f"The original file {invoice.document.file_name} is missing from disk."])

    budget.use()
    try:
        write = tms.attach_document(shipment, order, invoice.document.file_name, invoice.document.media_type, path.read_bytes(), summary)
    except (RequestCapReached, WritesNotAllowed):
        budget.remaining += 1
        raise
    except TmsAuthError as exc:
        _record(match, processing_run, mode, TmsWrite.Status.FAILED, summary, error=str(exc), http_status=401, approved_by=approved_by)
        raise ProcessAborted(str(exc)) from exc
    except TmsError as exc:
        _record(match, processing_run, mode, TmsWrite.Status.FAILED, summary, error=str(exc),
                http_status=getattr(exc, "status_code", None), approved_by=approved_by)
        return ProcessResult("failed", [f"Attaching the invoice failed: {exc}"])
    record = _record(match, processing_run, mode, TmsWrite.Status.SUCCESS, summary, http_status=write.status_code,
                     reference=write.reference, response=write.response, approved_by=approved_by)
    messages = [f"Attached as document {write.reference or '(no ID returned)'}."]

    visible, kept = _confirm(tms, shipment, write.reference, invoice, invoice_marker)
    record.readback_ok = visible and kept
    record.save(update_fields=["readback_ok"])
    if not visible:
        messages.append("Read back from the TMS did not show the document. Check the shipment.")
        return ProcessResult("discrepancy", messages)
    if not kept:
        messages.append("The document is on the shipment, but Turvo did not keep the invoice number and amount. Check the shipment.")
        return ProcessResult("discrepancy", messages)
    messages.append("Read back confirmed the document and its invoice number and amount.")
    return ProcessResult("processed", messages)
