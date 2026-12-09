"""Efficiency metrics for the pipeline, used by the efficiency_report command, the summary CSV saved by run_hosted
and the dashboard. Adapted from the teammate's metrics layer to the current pipeline (one upload per invoice,
confirmed by read back) with a TMS mode filter and a date window.

Which invoices are measured. The current extraction of each document whose file was registered inside the window.
Everything known about those invoices is counted, whenever it happened, so a figure does not change meaning
depending on when a run fell. Claude cost is the spend inside the window, failed attempts included.
"""
import csv
import io
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from statistics import median

from django.db.models import Sum

from extraction.models import ExtractionRun
from extraction.services import current_invoices
from matching.models import Flag, MatchResult
from processing.models import TmsWrite


@dataclass
class EfficiencySnapshot:
    mode: str
    since: datetime | None = None
    until: datetime | None = None
    total: int = 0
    clean_matches: int = 0
    needs_review: int = 0
    overridden: int = 0
    pending: int = 0
    automated: int = 0
    uploads_attempted: int = 0
    uploads_confirmed: int = 0
    uploads_unconfirmed: int = 0
    uploads_failed: int = 0
    already_in_tms: int = 0
    extraction_cost_usd: Decimal = Decimal("0")
    review_reasons: Counter = field(default_factory=Counter)
    hours_to_upload: list[float] = field(default_factory=list)

    @staticmethod
    def percent(part: int, whole: int) -> float:
        return part * 100 / whole if whole else 0.0

    @property
    def automation_rate(self) -> float:
        """Invoices that passed every check and were uploaded and confirmed without a person stepping in."""
        return self.percent(self.automated, self.total)

    @property
    def clean_match_rate(self) -> float:
        return self.percent(self.clean_matches, self.total)

    @property
    def review_rate(self) -> float:
        return self.percent(self.needs_review, self.total)

    @property
    def override_rate(self) -> float:
        return self.percent(self.overridden, self.total)

    @property
    def confirmation_rate(self) -> float:
        return self.percent(self.uploads_confirmed, self.uploads_attempted)

    @property
    def median_hours_to_upload(self) -> float | None:
        return round(median(self.hours_to_upload), 1) if self.hours_to_upload else None

    @property
    def longest_hours_to_upload(self) -> float | None:
        return round(max(self.hours_to_upload), 1) if self.hours_to_upload else None

    def estimated_hours_saved(self, manual_minutes: Decimal) -> Decimal:
        return (Decimal(self.automated) * manual_minutes / Decimal("60")).quantize(Decimal("0.1"))


def efficiency_snapshot(mode: str, since: datetime | None = None, until: datetime | None = None) -> EfficiencySnapshot:
    """One set of figures for TMS mode `mode`, for files registered from `since` up to (not including) `until`."""
    snapshot = EfficiencySnapshot(mode=mode, since=since, until=until)
    invoices = current_invoices()
    if since:
        invoices = invoices.filter(document__created_at__gte=since)
    if until:
        invoices = invoices.filter(document__created_at__lt=until)
    registered = dict(invoices.values_list("id", "document__created_at"))
    ids = set(registered)
    snapshot.total = len(ids)

    spend = ExtractionRun.objects.all()
    if since:
        spend = spend.filter(created_at__gte=since)
    if until:
        spend = spend.filter(created_at__lt=until)
    snapshot.extraction_cost_usd = spend.aggregate(total=Sum("estimated_cost_usd"))["total"] or Decimal("0")
    if not ids:
        return snapshot

    outcomes = dict(MatchResult.objects.filter(invoice_id__in=ids).values_list("invoice_id", "outcome"))
    counts = Counter(outcomes.values())
    snapshot.clean_matches = counts[MatchResult.Outcome.READY]
    snapshot.needs_review = counts[MatchResult.Outcome.NEEDS_REVIEW]
    snapshot.overridden = counts[MatchResult.Outcome.OVERRIDDEN]
    snapshot.pending = snapshot.total - snapshot.clean_matches - snapshot.needs_review - snapshot.overridden

    # Each held invoice counts once per reason, so a reason's share is the part of held invoices it affects.
    held = Flag.objects.filter(match_result__invoice_id__in=ids, match_result__outcome=MatchResult.Outcome.NEEDS_REVIEW)
    snapshot.review_reasons = Counter(
        name for name, _ in held.values_list("flag_type__name", "match_result__invoice_id").distinct()
    )

    writes = TmsWrite.objects.filter(invoice_id__in=ids, mode=mode).order_by("created_at")
    by_invoice: dict[int, list] = {}
    for invoice_id, status, sent, readback_ok, created in writes.values_list("invoice_id", "status", "sent", "readback_ok", "created_at"):
        by_invoice.setdefault(invoice_id, []).append((status, sent, readback_ok, created))
    for invoice_id, rows in by_invoice.items():
        successes = [row for row in rows if row[0] == TmsWrite.Status.SUCCESS]
        if not successes:
            snapshot.uploads_failed += 1
            snapshot.uploads_attempted += 1
            continue
        uploaded = [row for row in successes if row[1]]
        if not uploaded:
            snapshot.already_in_tms += 1  # found in Turvo already, nothing was sent
            continue
        snapshot.uploads_attempted += 1
        confirmed = [row for row in uploaded if row[2] is True]
        if not confirmed:
            snapshot.uploads_unconfirmed += 1
            continue
        snapshot.uploads_confirmed += 1
        if outcomes.get(invoice_id) == MatchResult.Outcome.READY:
            snapshot.automated += 1
        snapshot.hours_to_upload.append((confirmed[0][3] - registered[invoice_id]).total_seconds() / 3600)
    return snapshot


def summary_rows(snapshot: EfficiencySnapshot, manual_minutes: Decimal | None = None) -> list[tuple[str, str, str]]:
    """The snapshot as (measure, value, note) rows, shared by the command output and the CSV."""
    s = snapshot

    def pct(value: float) -> str:
        return f"{value:.1f}%"

    def window(value):
        return value.strftime("%Y-%m-%d %H:%M") if value else ""

    rows = [
        ("TMS mode", s.mode, ""),
        ("Files registered from", window(s.since) or "the start", ""),
        ("Files registered before", window(s.until) or "now", ""),
        ("Invoices measured", str(s.total), "Current extraction of each file registered in the window"),
        ("Passed every check", str(s.clean_matches), pct(s.clean_match_rate)),
        ("Held for review", str(s.needs_review), pct(s.review_rate)),
        ("Approved despite flags", str(s.overridden), pct(s.override_rate)),
        ("Not compared yet", str(s.pending), ""),
        ("Uploaded and confirmed without a person stepping in", str(s.automated), pct(s.automation_rate)),
        ("Uploads attempted", str(s.uploads_attempted), ""),
        ("Uploads confirmed by read back", str(s.uploads_confirmed), pct(s.confirmation_rate)),
        ("Uploads not confirmed (check in Turvo)", str(s.uploads_unconfirmed), ""),
        ("Uploads that failed", str(s.uploads_failed), ""),
        ("Already in Turvo, nothing sent", str(s.already_in_tms), ""),
        ("Median hours from file arriving to confirmed upload", "" if s.median_hours_to_upload is None else str(s.median_hours_to_upload), ""),
        ("Longest hours from file arriving to confirmed upload", "" if s.longest_hours_to_upload is None else str(s.longest_hours_to_upload), ""),
        ("Claude cost in the window (USD)", f"{s.extraction_cost_usd:.4f}", "Includes failed attempts"),
    ]
    if manual_minutes is not None:
        rows.append((
            "Estimated hours of manual entry saved", str(s.estimated_hours_saved(manual_minutes)),
            f"Assumes {manual_minutes} minutes per invoice, to be confirmed with Vineyard",
        ))
    for name, count in s.review_reasons.most_common():
        rows.append((f"Review reason: {name}", str(count), f"{pct(s.percent(count, s.needs_review))} of held invoices"))
    return rows


def summary_csv(snapshot: EfficiencySnapshot, manual_minutes: Decimal | None = None) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(["Measure", "Value", "Note"])
    writer.writerows(summary_rows(snapshot, manual_minutes))
    return buffer.getvalue().encode("utf-8-sig")
