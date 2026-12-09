"""Reading and checking the hand-labeled answer key in data/ground_truth.

invoices.csv has one row per invoice, as printed on the document, plus the decision AP made if known.
lines.csv has one row per charge line. Both are described in docs/labeling-guide.md. Blank templates are in
reporting/label_templates, and load_ground_truth --template writes a copy listing the registered files.
"""
import csv
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from django.db import transaction

from matching.models import FlagType
from reporting.models import GroundTruthInvoice, GroundTruthLine

TEMPLATES = Path(__file__).resolve().parent / "label_templates"
INVOICE_COLUMNS = [
    "file_name", "invoice_in_file", "shipment_id", "carrier_name", "invoice_number", "invoice_date", "currency",
    "total_amount", "expected_outcome", "expected_reasons", "labeled_by", "notes",
]
LINE_COLUMNS = ["file_name", "invoice_in_file", "line", "charge_type", "amount"]
SHIPMENT_ID = re.compile(r"^31\d{3}-\d{5}$")
DATE_FORMATS = ("%Y-%m-%d", "%m/%d/%Y")


@dataclass
class LoadResult:
    invoices: list[dict] = field(default_factory=list)
    lines: list[dict] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def read_rows(path: Path, columns: list[str], result: LoadResult) -> list[tuple[int, dict]]:
    """Rows as (spreadsheet row number, values). Fully blank rows are skipped."""
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        missing = [name for name in columns if name not in (reader.fieldnames or [])]
        if missing:
            result.errors.append(f"{path.name} is missing the column(s) {', '.join(missing)}. Start from the template.")
            return []
        rows = []
        for number, row in enumerate(reader, start=2):
            values = {name: (row.get(name) or "").strip() for name in columns}
            if any(values.values()):
                rows.append((number, values))
        return rows


def parse_date(text: str) -> date | None:
    for pattern in DATE_FORMATS:
        try:
            return datetime.strptime(text, pattern).date()
        except ValueError:
            continue
    raise ValueError


def parse_money(text: str) -> Decimal | None:
    cleaned = text.replace("$", "").replace(",", "").strip()
    if cleaned.startswith("(") and cleaned.endswith(")"):
        cleaned = "-" + cleaned[1:-1]
    return Decimal(cleaned)


def flag_codes() -> dict[str, str]:
    """Accepted spellings (code or name, any case) mapped to the flag code."""
    accepted = {}
    for code, name in FlagType.objects.values_list("code", "name"):
        accepted[code.lower()] = code
        accepted[name.lower()] = code
    return accepted


def check(folder: Path, known_files: set[str] | None = None) -> LoadResult:
    """Read and check both files. Nothing is saved. Any error means the whole set is refused."""
    result = LoadResult()
    invoices_path, lines_path = folder / "invoices.csv", folder / "lines.csv"
    if not invoices_path.exists():
        result.errors.append(f"{invoices_path} does not exist. Run load_ground_truth --template to create it.")
        return result
    accepted_flags = flag_codes()
    keys = set()
    for number, row in read_rows(invoices_path, INVOICE_COLUMNS, result):
        where = f"invoices.csv row {number}"
        problems = []
        if not row["file_name"]:
            problems.append("file_name is empty")
        try:
            position = int(row["invoice_in_file"] or "1")
            if position < 1:
                raise ValueError
        except ValueError:
            problems.append("invoice_in_file must be 1 or more")
            position = 1
        key = (row["file_name"], position)
        if key in keys:
            problems.append(f"{row['file_name']} invoice {position} is listed twice")
        keys.add(key)
        if row["shipment_id"] and not SHIPMENT_ID.match(row["shipment_id"]):
            problems.append(f"shipment_id {row['shipment_id']} is not in the form 31xxx-xxxxx")
        invoice_date = None
        if row["invoice_date"]:
            try:
                invoice_date = parse_date(row["invoice_date"])
            except ValueError:
                problems.append(f"invoice_date {row['invoice_date']} must be YYYY-MM-DD or MM/DD/YYYY")
        currency = row["currency"].upper()
        if currency and not re.fullmatch(r"[A-Z]{3}", currency):
            problems.append(f"currency {row['currency']} must be a three letter code such as USD or CAD")
        total = None
        if row["total_amount"]:
            try:
                total = parse_money(row["total_amount"])
            except InvalidOperation:
                problems.append(f"total_amount {row['total_amount']} is not a number")
        outcome = row["expected_outcome"].lower()
        if outcome not in ("", "pass", "hold"):
            problems.append(f"expected_outcome must be pass, hold or blank, not {row['expected_outcome']}")
        reasons = []
        for part in filter(None, (piece.strip() for piece in row["expected_reasons"].split(";"))):
            code = accepted_flags.get(part.lower())
            if code is None:
                problems.append(f"expected_reasons has an unknown reason '{part}' (see docs/labeling-guide.md)")
            else:
                reasons.append(code)
        if reasons and outcome != "hold":
            problems.append("expected_reasons is filled in, so expected_outcome must be hold")
        if problems:
            result.errors += [f"{where}: {problem}." for problem in problems]
            continue
        if known_files is not None and row["file_name"] not in known_files:
            result.warnings.append(f"{where}: {row['file_name']} has not been registered by the pipeline yet, so it cannot be evaluated.")
        result.invoices.append({
            "file_name": row["file_name"], "invoice_in_file": position, "shipment_id": row["shipment_id"],
            "carrier_name": row["carrier_name"], "invoice_number": row["invoice_number"], "invoice_date": invoice_date,
            "currency": currency, "total_amount": total, "expected_outcome": outcome, "expected_reasons": reasons,
            "labeled_by": row["labeled_by"], "notes": row["notes"],
        })

    if lines_path.exists():
        seen = set()
        for number, row in read_rows(lines_path, LINE_COLUMNS, result):
            where = f"lines.csv row {number}"
            problems = []
            try:
                key = (row["file_name"], int(row["invoice_in_file"] or "1"))
            except ValueError:
                problems.append("invoice_in_file must be a whole number")
                key = (row["file_name"], 0)
            if key not in keys:
                problems.append(f"{row['file_name']} invoice {key[1]} is not in invoices.csv")
            try:
                position = int(row["line"])
            except ValueError:
                problems.append("line must be a whole number such as 1, 2 or 3")
                position = 0
            if (key, position) in seen:
                problems.append(f"line {position} is listed twice for {row['file_name']} invoice {key[1]}")
            seen.add((key, position))
            amount = None
            if row["amount"]:
                try:
                    amount = parse_money(row["amount"])
                except InvalidOperation:
                    problems.append(f"amount {row['amount']} is not a number")
            else:
                problems.append("amount is empty")
            if problems:
                result.errors += [f"{where}: {problem}." for problem in problems]
                continue
            result.lines.append({"key": key, "position": position, "charge_type": row["charge_type"], "amount": amount})
    return result


@transaction.atomic
def replace_labels(result: LoadResult) -> None:
    """Replace every stored label with the checked set. The CSV files are the master copy."""
    GroundTruthInvoice.objects.all().delete()
    saved = {}
    for values in result.invoices:
        label = GroundTruthInvoice.objects.create(**values)
        saved[(label.file_name, label.invoice_in_file)] = label
    GroundTruthLine.objects.bulk_create(
        GroundTruthLine(invoice=saved[line["key"]], position=line["position"], charge_type=line["charge_type"], amount=line["amount"])
        for line in result.lines
    )


def write_templates(folder: Path, file_names: list[str]) -> list[Path]:
    """Write invoices.csv (one row per registered file, file_name filled in) and an empty lines.csv."""
    folder.mkdir(parents=True, exist_ok=True)
    invoices_path, lines_path = folder / "invoices.csv", folder / "lines.csv"
    with invoices_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(INVOICE_COLUMNS)
        for name in file_names:
            writer.writerow([name, "1"] + [""] * (len(INVOICE_COLUMNS) - 2))
    with lines_path.open("w", encoding="utf-8-sig", newline="") as handle:
        csv.writer(handle).writerow(LINE_COLUMNS)
    return [invoices_path, lines_path]
