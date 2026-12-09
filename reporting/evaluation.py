"""Compare the pipeline with the hand-labeled answer key. Read only.

Two things are measured. Extraction accuracy compares what Claude read with what the person recorded from the
document, field by field and line by line. Decision accuracy compares the pipeline's pass or hold with the decision
AP made, for labels that record one. A false pass (AP held it, the pipeline passed it) is the result that matters most.
"""
import csv
import io
import re
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal

from extraction.normalize import normalize_shipment_id
from extraction.services import current_invoices
from matching.models import MatchResult
from matching.names import charge_key, name_variants
from reporting.models import GroundTruthInvoice

FIELDS = ("shipment_id", "carrier_name", "invoice_number", "invoice_date", "currency", "total_amount")
CORRECT, WRONG, MISSED, INVENTED = "correct", "wrong", "missed", "invented"
CENT = Decimal("0.01")


def _number(value) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def _same(name: str, expected, found) -> bool:
    if name == "shipment_id":
        return normalize_shipment_id(str(expected)) == normalize_shipment_id(str(found))
    if name == "carrier_name":
        return bool(set(name_variants(str(expected))) & set(name_variants(str(found))))
    if name == "invoice_number":
        return _number(expected) == _number(found)
    if name == "currency":
        return str(expected).upper() == str(found).upper()
    if name == "total_amount":
        return Decimal(expected).quantize(CENT) == Decimal(found).quantize(CENT)
    return expected == found


def compare_field(name: str, expected, found) -> str:
    """A value the person left blank should also be blank in the extraction, otherwise Claude invented it."""
    has_expected, has_found = expected not in (None, ""), found not in (None, "")
    if not has_expected:
        return INVENTED if has_found else CORRECT
    if not has_found:
        return MISSED
    return CORRECT if _same(name, expected, found) else WRONG


def compare_lines(expected: list[tuple[str, Decimal]], found: list[tuple[str, Decimal]]) -> tuple[int, int]:
    """Return (labeled lines found, extracted lines that match no labeled line). Matched on charge type and amount."""
    remaining = Counter((charge_key(charge), Decimal(amount).quantize(CENT)) for charge, amount in found if amount is not None)
    hits = 0
    for charge, amount in expected:
        key = (charge_key(charge), Decimal(amount).quantize(CENT))
        if remaining[key]:
            remaining[key] -= 1
            hits += 1
    return hits, sum(remaining.values())


def pipeline_decision(match) -> str:
    """pass, hold or not compared. An override still counts as held, since the pipeline itself held it."""
    if match is None or match.outcome == MatchResult.Outcome.PENDING:
        return "not compared"
    return "pass" if match.outcome == MatchResult.Outcome.READY else "hold"


@dataclass
class InvoiceResult:
    label: GroundTruthInvoice
    status: str = "evaluated"  # or not registered, not extracted
    fields: dict = field(default_factory=dict)  # name -> (expected, found, result)
    lines_labeled: int = 0
    lines_found: int = 0
    lines_extra: int = 0
    decision: str = ""
    decision_result: str = ""  # agree, false pass, false hold, or blank when not compared
    reasons_missing: list[str] = field(default_factory=list)


@dataclass
class Evaluation:
    results: list[InvoiceResult] = field(default_factory=list)

    @property
    def evaluated(self) -> list[InvoiceResult]:
        return [r for r in self.results if r.status == "evaluated"]

    def field_counts(self, name: str) -> Counter:
        return Counter(r.fields[name][2] for r in self.evaluated)

    def field_accuracy(self, name: str) -> float:
        counts = self.field_counts(name)
        total = sum(counts.values())
        return counts[CORRECT] * 100 / total if total else 0.0

    @property
    def overall_accuracy(self) -> float:
        counts = Counter(result for r in self.evaluated for _, _, result in r.fields.values())
        total = sum(counts.values())
        return counts[CORRECT] * 100 / total if total else 0.0

    @property
    def line_totals(self) -> tuple[int, int, int]:
        evaluated = [r for r in self.evaluated if r.lines_labeled]
        return sum(r.lines_labeled for r in evaluated), sum(r.lines_found for r in evaluated), sum(r.lines_extra for r in evaluated)

    def decisions(self, kind: str) -> list[InvoiceResult]:
        return [r for r in self.evaluated if r.decision_result == kind]

    @property
    def decisions_compared(self) -> int:
        return sum(1 for r in self.evaluated if r.decision_result)


def evaluate() -> Evaluation:
    evaluation = Evaluation()
    invoices = current_invoices().select_related("document", "match_result").prefetch_related("lines", "match_result__flags__flag_type")
    by_file: dict[str, dict] = {}
    for invoice in invoices.order_by("document_id", "position"):
        # The latest registration of a file name wins, in case the same file was uploaded twice.
        by_file.setdefault(invoice.document.file_name, {}).setdefault(invoice.document_id, []).append(invoice)
    for label in GroundTruthInvoice.objects.prefetch_related("lines"):
        result = InvoiceResult(label=label)
        evaluation.results.append(result)
        documents = by_file.get(label.file_name)
        if not documents:
            result.status = "not registered or not extracted"
            continue
        extracted = documents[max(documents)]
        if label.invoice_in_file > len(extracted):
            result.status = f"only {len(extracted)} invoice(s) read from this file"
            continue
        invoice = extracted[label.invoice_in_file - 1]
        for name in FIELDS:
            expected, found = getattr(label, name), getattr(invoice, name)
            result.fields[name] = (expected, found, compare_field(name, expected, found))
        labeled_lines = [(line.charge_type, line.amount) for line in label.lines.all()]
        if labeled_lines:
            result.lines_labeled = len(labeled_lines)
            result.lines_found, result.lines_extra = compare_lines(labeled_lines, [(line.charge_type, line.amount) for line in invoice.lines.all()])
        match = getattr(invoice, "match_result", None)
        result.decision = pipeline_decision(match)
        if label.expected_outcome and result.decision != "not compared":
            if label.expected_outcome == result.decision:
                result.decision_result = "agree"
            else:
                result.decision_result = "false pass" if result.decision == "pass" else "false hold"
            raised = {flag.flag_type.code for flag in match.flags.all()}
            result.reasons_missing = [code for code in label.expected_reasons if code not in raised]
    return evaluation


COLUMNS = (
    ["File", "Invoice in file", "Status"]
    + [f"{name} {part}" for name in FIELDS for part in ("labeled", "extracted", "result")]
    + ["Lines labeled", "Lines found", "Extra lines extracted", "Expected outcome", "Pipeline decision", "Decision result",
       "Expected reasons not raised", "Labeled by", "Notes"]
)


def evaluation_csv(evaluation: Evaluation) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(COLUMNS)
    for r in evaluation.results:
        row = [r.label.file_name, r.label.invoice_in_file, r.status]
        for name in FIELDS:
            expected, found, outcome = r.fields.get(name, ("", "", ""))
            row += ["" if expected is None else expected, "" if found is None else found, outcome]
        row += [
            r.lines_labeled or "", r.lines_found if r.lines_labeled else "", r.lines_extra if r.lines_labeled else "",
            r.label.expected_outcome, r.decision, r.decision_result, "; ".join(r.reasons_missing), r.label.labeled_by, r.label.notes,
        ]
        writer.writerow(row)
    return buffer.getvalue().encode("utf-8-sig")
