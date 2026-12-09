import csv
import tempfile
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from pathlib import Path

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.utils import timezone

from config.samples import make_invoice, sample_config
from matching.services import evaluate as compare, save_match
from processing.models import TmsWrite
from processing.services import WriteBudget, process_match
from reporting.evaluation import CORRECT, INVENTED, MISSED, WRONG, compare_lines, evaluate
from reporting.ground_truth import INVOICE_COLUMNS, LINE_COLUMNS, check
from reporting.models import GroundTruthInvoice
from reporting.services import efficiency_snapshot, summary_csv
from tms.factory import get_tms_client


def matched(config, **values):
    invoice = make_invoice(**values)
    return save_match(invoice, compare(invoice, get_tms_client(config), config))


def write_csv(path: Path, columns, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        for row in rows:
            writer.writerow({name: row.get(name, "") for name in columns})


class EfficiencyTests(TestCase):
    def setUp(self):
        self.config = sample_config()
        self.ready = matched(self.config)
        process_match(self.ready, get_tms_client(self.config), WriteBudget(5), self.config)
        self.held = matched(self.config, currency="CAD", invoice_number="HELD-1")

    def test_counts_one_confirmed_upload_and_one_held_invoice(self):
        s = efficiency_snapshot("mock")
        self.assertEqual((s.total, s.clean_matches, s.needs_review, s.automated), (2, 1, 1, 1))
        self.assertEqual((s.uploads_attempted, s.uploads_confirmed, s.uploads_unconfirmed), (1, 1, 0))
        self.assertEqual(s.review_reasons["Currency mismatch"], 1)
        self.assertEqual(len(s.hours_to_upload), 1)

    def test_uploads_are_counted_only_for_the_requested_mode(self):
        s = efficiency_snapshot("production")
        self.assertEqual((s.total, s.uploads_attempted, s.automated), (2, 0, 0))

    def test_unconfirmed_upload_is_not_counted_as_automated(self):
        TmsWrite.objects.update(readback_ok=False)
        s = efficiency_snapshot("mock")
        self.assertEqual((s.uploads_confirmed, s.uploads_unconfirmed, s.automated), (0, 1, 0))

    def test_date_window_limits_the_invoices_measured(self):
        tomorrow = timezone.now() + timedelta(days=1)
        self.assertEqual(efficiency_snapshot("mock", since=tomorrow).total, 0)
        self.assertEqual(efficiency_snapshot("mock", until=tomorrow).total, 2)

    def test_summary_csv_has_no_invented_figures_or_em_dashes(self):
        text = summary_csv(efficiency_snapshot("mock"), Decimal("5")).decode("utf-8-sig")
        self.assertIn("Uploaded and confirmed without a person stepping in,1,50.0%", text)
        self.assertIn("Assumes 5 minutes per invoice", text)
        self.assertNotIn(chr(0x2014), text)

    def test_command_prints_and_saves_the_figures(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "summary.csv"
            out = StringIO()
            with override_settings(APP=self.config):
                call_command("efficiency_report", days=1, csv=str(target), stdout=out)
            self.assertTrue(target.exists())
        self.assertIn("Invoices measured", out.getvalue())
        with self.assertRaises(CommandError):
            call_command("efficiency_report", days=1, since="2026-12-01", stdout=StringIO())
        with self.assertRaises(CommandError):
            call_command("efficiency_report", since="12-01-2026", stdout=StringIO())


class GroundTruthTests(TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())

    def test_template_lists_registered_files_and_never_overwrites(self):
        invoice = make_invoice()
        call_command("load_ground_truth", folder=str(self.folder), template=True, stdout=StringIO())
        with (self.folder / "invoices.csv").open(encoding="utf-8-sig") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual([row["file_name"] for row in rows], [invoice.document.file_name])
        self.assertEqual(list(rows[0]), INVOICE_COLUMNS)
        with self.assertRaises(CommandError):
            call_command("load_ground_truth", folder=str(self.folder), template=True, stdout=StringIO())

    def test_blank_templates_match_the_loader(self):
        templates = Path(__file__).resolve().parent / "label_templates"
        for name, columns in (("invoices.csv", INVOICE_COLUMNS), ("lines.csv", LINE_COLUMNS)):
            with (templates / name).open(encoding="utf-8-sig") as handle:
                self.assertEqual(next(csv.reader(handle)), columns)

    def test_every_problem_is_reported_and_nothing_is_loaded(self):
        write_csv(self.folder / "invoices.csv", INVOICE_COLUMNS, [
            {"file_name": "a.pdf", "invoice_date": "14 Aug 2026"},
            {"file_name": "b.pdf", "shipment_id": "12345"},
            {"file_name": "c.pdf", "expected_reasons": "currency_mismatch"},
            {"file_name": "d.pdf", "expected_outcome": "hold", "expected_reasons": "not a reason"},
            {"file_name": "e.pdf", "total_amount": "abc"},
            {"file_name": "e.pdf"},
        ])
        write_csv(self.folder / "lines.csv", LINE_COLUMNS, [{"file_name": "zzz.pdf", "line": "1", "amount": "10"}])
        result = check(self.folder)
        text = " ".join(result.errors)
        for expected in ("invoice_date", "31xxx-xxxxx", "must be hold", "unknown reason", "not a number", "listed twice", "not in invoices.csv"):
            self.assertIn(expected, text)
        with self.assertRaises(CommandError):
            call_command("load_ground_truth", folder=str(self.folder), stdout=StringIO())
        self.assertFalse(GroundTruthInvoice.objects.exists())

    def test_loading_accepts_common_spreadsheet_formats_and_replaces_old_labels(self):
        write_csv(self.folder / "invoices.csv", INVOICE_COLUMNS, [{
            "file_name": "a.pdf", "invoice_date": "08/14/2026", "total_amount": "$1,587.50", "currency": "usd",
            "expected_outcome": "Hold", "expected_reasons": "Currency mismatch; amount_over_tolerance",
        }])
        write_csv(self.folder / "lines.csv", LINE_COLUMNS, [{"file_name": "a.pdf", "invoice_in_file": "1", "line": "1", "charge_type": "Linehaul", "amount": "1,250.00"}])
        call_command("load_ground_truth", folder=str(self.folder), stdout=StringIO())
        call_command("load_ground_truth", folder=str(self.folder), stdout=StringIO())
        label = GroundTruthInvoice.objects.get()
        self.assertEqual((str(label.invoice_date), label.total_amount, label.currency), ("2026-08-14", Decimal("1587.50"), "USD"))
        self.assertEqual(label.expected_reasons, ["currency_mismatch", "amount_over_tolerance"])
        self.assertEqual(label.lines.get().amount, Decimal("1250.00"))


class EvaluationTests(TestCase):
    def setUp(self):
        self.config = sample_config()

    def label(self, invoice, **values):
        defaults = {
            "file_name": invoice.document.file_name, "shipment_id": "31000-00001", "carrier_name": "Northwind Freight Lines Inc.",
            "invoice_number": invoice.invoice_number.lower(), "invoice_date": invoice.invoice_date, "currency": "USD",
            "total_amount": Decimal("1587.50"),
        }
        label = GroundTruthInvoice.objects.create(**{**defaults, **values})
        for position, (charge, amount) in enumerate((("Freight", "1250.00"), ("FSC", "187.50"), ("Detention", "150.00")), start=1):
            label.lines.create(position=position, charge_type=charge, amount=Decimal(amount))
        return label

    def test_fields_are_scored_correct_wrong_missed_and_invented(self):
        invoice = make_invoice(factoring_company="")
        self.label(invoice, total_amount=Decimal("1600.00"))
        other = make_invoice(currency="")
        self.label(other, carrier_name="", currency="USD")
        results = {r.label.file_name: r for r in evaluate().results}
        first, second = results[invoice.document.file_name], results[other.document.file_name]
        self.assertEqual(first.fields["invoice_number"][2], CORRECT)  # case and punctuation are ignored
        self.assertEqual(first.fields["carrier_name"][2], CORRECT)  # legal suffixes are ignored
        self.assertEqual(first.fields["total_amount"][2], WRONG)
        self.assertEqual(second.fields["currency"][2], MISSED)
        self.assertEqual(second.fields["carrier_name"][2], INVENTED)
        self.assertEqual((first.lines_labeled, first.lines_found, first.lines_extra), (3, 3, 0))

    def test_lines_are_matched_on_charge_and_amount(self):
        self.assertEqual(compare_lines([("Fuel", Decimal("10")), ("Detention", Decimal("5"))], [("Fuel surcharge", Decimal("10.00")), ("Lumper", Decimal("5"))]), (1, 1))

    def test_false_pass_is_reported(self):
        match = matched(self.config)
        self.label(match.invoice, expected_outcome="hold", expected_reasons=["amount_over_tolerance"])
        held = matched(self.config, currency="CAD", invoice_number="H-2")
        self.label(held.invoice, invoice_number="H-2", currency="CAD", expected_outcome="hold", expected_reasons=["currency_mismatch"])
        evaluation = evaluate()
        self.assertEqual([r.label.file_name for r in evaluation.decisions("false pass")], [match.invoice.document.file_name])
        self.assertEqual(len(evaluation.decisions("agree")), 1)
        with tempfile.TemporaryDirectory() as folder:
            out = StringIO()
            call_command("evaluate", output_dir=folder, stdout=out)
            saved = list(Path(folder).glob("evaluation-*.csv"))
            self.assertEqual(len(saved), 1)
        self.assertIn("False pass", out.getvalue())
        self.assertIn("false pass 1", out.getvalue())

    def test_unextracted_label_is_listed_not_scored(self):
        GroundTruthInvoice.objects.create(file_name="never-seen.pdf")
        evaluation = evaluate()
        self.assertEqual(evaluation.evaluated, [])
        self.assertIn("not registered", evaluation.results[0].status)

    def test_evaluate_needs_labels(self):
        with self.assertRaises(CommandError):
            call_command("evaluate", stdout=StringIO())
