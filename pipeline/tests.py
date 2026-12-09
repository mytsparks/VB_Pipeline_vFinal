import csv
import dataclasses
import io
import tempfile
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.utils import timezone

from config.env import load_config
from config.samples import SYNTHETIC_SHIPMENTS, make_invoice
from extraction.models import ExtractionRun, Invoice
from extraction.tests import FakeExtractor, field, invoice_json
from intake.models import Document
from intake.sharepoint_fetch import Skipped
from matching.services import evaluate, save_match
from pipeline.models import PipelineRun
from pipeline.reports import build_reports
from pipeline.services import AlreadyRunning, finish_run, is_attached_in_tms, move_finished, start_run
from processing.models import TmsWrite
from processing.services import WriteBudget, process_match, write_key
from sharepoint.tests import BASE, ENV, SITE, make_client
from tms.factory import get_tms_client

FILE_LINES = [
    {"charge_type": "Linehaul", "description": None, "amount": "1250.00", "confidence": 0.9, "page": 1},
    {"charge_type": "Fuel Surcharge", "description": None, "amount": "187.50", "confidence": 0.9, "page": 1},
    {"charge_type": "Detention", "description": None, "amount": "150.00", "confidence": 0.9, "page": 1},
]


def hosted_config(**env):
    config = load_config(BASE, {**ENV, "ALLOW_REAL_INVOICES_TO_LLM": "true", "ANTHROPIC_API_KEY": "test-key-abcdefgh0123", **env})
    return dataclasses.replace(config, tms_fixture_dirs=(SYNTHETIC_SHIPMENTS,))


class RunLockTests(TestCase):
    def test_second_run_cannot_start_while_one_is_active(self):
        first = start_run("scheduled", "", "mock", False)
        with self.assertRaises(AlreadyRunning):
            start_run("manual", "someone", "mock", False)
        finish_run(first, PipelineRun.Status.SUCCESS, {}, [])
        self.assertEqual(start_run("manual", "someone", "mock", False).status, PipelineRun.Status.RUNNING)

    def test_a_run_that_never_finished_does_not_block_forever(self):
        stuck = start_run("scheduled", "", "mock", False)
        PipelineRun.objects.filter(pk=stuck.pk).update(started_at=timezone.now() - timedelta(hours=3))
        start_run("manual", "", "mock", False)
        stuck.refresh_from_db()
        self.assertEqual(stuck.status, PipelineRun.Status.CRASHED)


class MoveTests(TestCase):
    def setUp(self):
        self.config = hosted_config()
        self.tms = get_tms_client(self.config)
        self.client, self.fake, _ = make_client()
        self.run_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.run_dir.cleanup)

    def sharepoint_invoice(self, name="invoice.pdf", **values):
        invoice = make_invoice(directory=Path(self.run_dir.name), **values)
        item = self.fake.add_file(name, b"%PDF-1.4 " + name.encode())
        Document.objects.filter(pk=invoice.document_id).update(sp_item_id=item, file_name=name)
        invoice.document.refresh_from_db()
        return invoice

    def send(self, invoice):
        match = save_match(invoice, evaluate(invoice, self.tms, self.config))
        # The process command only sends invoices that can be processed, so this does the same.
        return match, (process_match(match, self.tms, WriteBudget(50), self.config) if match.can_process else None)

    def move(self, **kwargs):
        return move_finished(self.client, self.config, "mock", **kwargs)

    def test_file_moves_only_after_it_is_attached_in_the_tms(self):
        invoice = self.sharepoint_invoice()
        self.assertEqual(self.move().moved, 0)
        self.assertEqual(self.fake.names("Uploads"), ["invoice.pdf"])
        self.send(invoice)
        self.assertEqual(self.move().moved, 1)
        self.assertEqual(self.fake.names("Uploads"), [])
        self.assertRegex(self.fake.names("Processed")[0], r"^\d{8}-\d{6}_invoice\.pdf$")
        invoice.document.refresh_from_db()
        self.assertIsNotNone(invoice.document.moved_at)

    def test_held_invoice_stays_in_uploads(self):
        invoice = self.sharepoint_invoice(currency="CAD")
        match, _ = self.send(invoice)
        self.assertFalse(match.can_process)
        self.assertEqual(self.move().moved, 0)
        self.assertEqual(self.fake.names("Uploads"), ["invoice.pdf"])

    def test_failed_tms_write_keeps_the_file(self):
        invoice = self.sharepoint_invoice(shipment_id="31000-00003", carrier_name="Sunrise Cargo Movers",
                                          total_amount=Decimal("900.00"), lines=[("Drayage", "800.00"), ("Chassis fee", "100.00")])
        _match, result = self.send(invoice)
        self.assertEqual(result.status, "failed")
        self.assertEqual(self.move().moved, 0)
        self.assertEqual(self.fake.names("Uploads"), ["invoice.pdf"])

    def test_read_back_that_did_not_confirm_keeps_the_file(self):
        invoice = self.sharepoint_invoice()
        self.send(invoice)
        TmsWrite.objects.filter(invoice=invoice).update(readback_ok=False)
        done, reason = is_attached_in_tms(invoice.document, "mock")
        self.assertFalse(done)
        self.assertIn("read back", reason)
        self.assertEqual(self.move().moved, 0)

    def test_moving_can_be_switched_off(self):
        invoice = self.sharepoint_invoice()
        self.send(invoice)
        config = hosted_config(SHAREPOINT_MOVE_PROCESSED="false")
        self.assertEqual(move_finished(self.client, config, "mock").moved, 0)
        self.assertEqual(self.fake.names("Uploads"), ["invoice.pdf"])

    def test_dry_run_moves_nothing(self):
        self.send(self.sharepoint_invoice())
        self.assertEqual(self.move(dry_run=True).moved, 0)
        self.assertEqual(self.fake.names("Processed"), [])

    def test_a_failed_move_is_reported_and_retried_next_time(self):
        invoice = self.sharepoint_invoice()
        self.send(invoice)
        self.fake.reject_moves = True
        summary = self.move()
        self.assertEqual((summary.moved, len(summary.failed)), (0, 1))
        self.fake.reject_moves = False
        self.assertEqual(self.move().moved, 1)

    def test_two_invoices_in_one_file_move_once_both_are_attached(self):
        first = self.sharepoint_invoice("statement.pdf")
        second = Invoice.objects.get(pk=first.pk)
        second.pk, second.position, second.invoice_number = None, 2, "NW-SECOND"
        second.save()
        self.send(first)
        save_match(second, evaluate(second, self.tms, self.config))
        self.assertEqual(self.move().moved, 0)
        TmsWrite.objects.create(
            invoice=second, operation="attach_document", idempotency_key=write_key(second, "31000-00001"), mode="mock",
            shipment_id="31000-00001", status="success", readback_ok=True,
        )
        self.assertEqual(self.move().moved, 1)


class ReportTests(TestCase):
    def setUp(self):
        self.config = hosted_config()
        self.tms = get_tms_client(self.config)
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.run = start_run("manual", "tester", "mock", False)

    def rows(self, data):
        return list(csv.reader(io.StringIO(data.decode("utf-8-sig"))))

    def sharepoint_invoice(self, **values):
        invoice = make_invoice(directory=Path(self.dir.name), **values)
        Document.objects.filter(pk=invoice.document_id).update(sp_item_id=f"item-{invoice.pk}", sp_web_url="https://example.sharepoint.com/x")
        return invoice

    def test_two_reports_are_built_with_the_run_name(self):
        files = build_reports(self.run)
        self.assertRegex(files.all_invoices[0], r"^run-\d{8}-\d{6}-manual-all-invoices\.csv$")
        self.assertRegex(files.manual_review[0], r"^run-\d{8}-\d{6}-manual-needs-manual-review\.csv$")

    def test_all_invoices_log_lists_attached_and_held_invoices(self):
        good = self.sharepoint_invoice()
        held = self.sharepoint_invoice(currency="CAD")
        for invoice in (good, held):
            match = save_match(invoice, evaluate(invoice, self.tms, self.config))
            if match.can_process:
                process_match(match, self.tms, WriteBudget(50), self.config)
        rows = self.rows(build_reports(self.run).all_invoices[1])
        by_number = {row[1]: row for row in rows[1:]}
        self.assertEqual(by_number[good.invoice_number][9], "attached")
        self.assertEqual(by_number[held.invoice_number][9], "not sent")
        self.assertIn("Needs review", by_number[held.invoice_number][7])

    def test_manual_review_log_lists_only_what_needs_a_person(self):
        good = self.sharepoint_invoice()
        held = self.sharepoint_invoice(currency="CAD")
        for invoice in (good, held):
            match = save_match(invoice, evaluate(invoice, self.tms, self.config))
            if match.can_process:
                process_match(match, self.tms, WriteBudget(50), self.config)
        Document.objects.filter(pk=good.document_id).update(moved_at=timezone.now())
        files = build_reports(self.run, fetch_skipped=[Skipped("notes.txt", "unsupported file type", "https://example.sharepoint.com/n")],
                              move_failures=[("stuck.pdf", "Microsoft returned 409")])
        rows = self.rows(files.manual_review[1])
        problems = {row[0]: row[5] for row in rows[1:]}
        self.assertEqual(rows[0][0], "File")
        self.assertNotIn(good.document.file_name, problems)
        self.assertIn("Held for review", problems[held.document.file_name])
        self.assertIn("unsupported", problems["notes.txt"])
        self.assertIn("could not be moved", problems["stuck.pdf"])
        self.assertTrue(all(len(row) == 8 for row in rows))

    def test_failed_extraction_and_wrong_documents_are_listed(self):
        failed = self.sharepoint_invoice()
        Document.objects.filter(pk=failed.document_id).update(status="needs_review")
        other = self.sharepoint_invoice()
        Document.objects.filter(pk=other.document_id).update(status="non_invoice")
        rows = self.rows(build_reports(self.run).manual_review[1])
        text = " ".join(" ".join(row) for row in rows)
        self.assertIn("Could not be read", text)
        self.assertIn("Not an invoice", text)

    def test_cells_that_look_like_formulas_are_neutralised(self):
        invoice = self.sharepoint_invoice(carrier_name="=HYPERLINK(1)")
        rows = self.rows(build_reports(self.run).all_invoices[1])
        self.assertEqual({row[2] for row in rows[1:] if row[1] == invoice.invoice_number}, {"'=HYPERLINK(1)"})


class RunHostedBase(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for override in (override_settings(BASE_DIR=self.tmp.name),):
            override.enable()
            self.addCleanup(override.disable)
        self.config = hosted_config()
        self.client, self.fake, _ = make_client()
        self.fake.add_file("good.pdf", b"%PDF-1.4 /Type /Page good")
        self.fake.add_file("held.pdf", b"%PDF-1.4 /Type /Page held")
        self.fake.add_file("notes.txt", b"just some notes")
        self.good = invoice_json(line_items=FILE_LINES, invoice_number=field("NW-1001"))
        self.held = invoice_json(line_items=FILE_LINES, invoice_number=field("NW-1002"), currency=field("CAD"))

    def run_command(self, extractor=None, **options):
        out = io.StringIO()
        extractor = extractor or FakeExtractor(self.good, self.held)
        with override_settings(APP=self.config), \
                mock.patch("pipeline.management.commands.run_hosted.get_sharepoint_client", return_value=self.client), \
                mock.patch("extraction.management.commands.extract.ClaudeExtractor", return_value=extractor):
            call_command("run_hosted", stdout=out, **options)
        return out.getvalue(), extractor


class RunHostedTests(RunHostedBase):
    def test_full_run_moves_the_good_file_and_saves_three_reports(self):
        output, _ = self.run_command()
        self.assertEqual(len(self.fake.names("Processed")), 1)
        self.assertTrue(self.fake.names("Processed")[0].endswith("_good.pdf"))
        self.assertEqual(self.fake.names("Uploads"), ["held.pdf", "notes.txt"])
        reports = self.fake.names("Reports")
        self.assertEqual(len(reports), 3)
        self.assertTrue(any(name.endswith("-all-invoices.csv") for name in reports))
        summary = next(name for name in reports if name.endswith("-summary-today.csv"))
        summary_text = self.fake.content("Reports", summary).decode("utf-8-sig")
        self.assertIn("Uploads confirmed by read back,1,", summary_text)
        self.assertIn("Review reason: Currency mismatch,1,", summary_text)
        manual = next(name for name in reports if name.endswith("-needs-manual-review.csv"))
        text = self.fake.content("Reports", manual).decode("utf-8-sig")
        self.assertIn("held.pdf", text)
        self.assertIn("notes.txt", text)
        self.assertNotIn("good.pdf", text)
        run = PipelineRun.objects.get()
        self.assertEqual(run.status, "success")
        self.assertEqual((run.counts["fetched"], run.counts["moved"], run.counts["sent"]), (2, 1, 1))
        self.assertTrue(run.all_invoices_report_url and run.manual_review_report_url)
        self.assertIn("Run #", output)

    def test_second_run_does_no_new_work(self):
        self.run_command()
        _, extractor = self.run_command(extractor=FakeExtractor())
        self.assertEqual(extractor.calls, 0)
        self.assertEqual(TmsWrite.objects.filter(status="success").count(), 1)
        self.assertEqual(PipelineRun.objects.count(), 2)

    def test_only_ten_documents_go_to_claude_per_run(self):
        for index in range(12):
            self.fake.add_file(f"extra{index}.pdf", f"%PDF-1.4 extra {index}".encode())
        outputs = [invoice_json(line_items=FILE_LINES, invoice_number=field(f"X-{i}")) for i in range(30)]
        _, extractor = self.run_command(extractor=FakeExtractor(*outputs))
        self.assertEqual(extractor.calls, 10)

    def test_dry_run_changes_nothing_in_sharepoint_or_the_tms(self):
        self.run_command(extractor=FakeExtractor(), dry_run=True)
        self.assertEqual(len(self.fake.names("Uploads")), 3)
        self.assertEqual(self.fake.names("Processed"), [])
        self.assertEqual(TmsWrite.objects.count(), 0)
        self.assertEqual(len(self.fake.names("Reports")), 3)

    def test_overlapping_run_does_nothing(self):
        start_run("scheduled", "", "mock", False)
        output, extractor = self.run_command(extractor=FakeExtractor())
        self.assertIn("Another run is still in progress", output)
        self.assertEqual(self.fake.names("Reports"), [])

    def test_stage_failure_closes_the_run_as_failed_and_exits_non_zero(self):
        self.fake.deny_writes = True
        with self.assertRaises(CommandError):
            self.run_command()
        run = PipelineRun.objects.get()
        self.assertEqual(run.status, "failed")
        self.assertTrue(run.errors)

    def test_failed_extraction_is_retried_at_most_three_times(self):
        self.run_command(extractor=FakeExtractor(self.good, "not json", "not json"))
        document = Document.objects.get(file_name="held.pdf")
        self.assertEqual(document.status, Document.Status.NEEDS_REVIEW)
        _, extractor = self.run_command(extractor=FakeExtractor("not json", "not json"))
        self.assertEqual(extractor.calls, 2)
        ExtractionRun.objects.create(document=document, model="m", prompt_version="p", status="error")
        _, extractor = self.run_command(extractor=FakeExtractor())
        self.assertEqual(extractor.calls, 0)


def match_count():
    from matching.models import MatchResult

    return MatchResult.objects.count()


class RunHostedPhaseTests(RunHostedBase):
    """run_hosted in the phases before automatic attaching."""

    def phase(self, value, approval=False):
        self.config = dataclasses.replace(self.config, pipeline_phase=value, attach_require_approval=approval)

    def test_compare_phase_sends_nothing_and_moves_nothing(self):
        self.phase("compare")
        self.run_command()
        self.assertEqual(TmsWrite.objects.count(), 0)
        self.assertEqual(self.fake.names("Processed"), [])
        self.assertEqual(len(self.fake.names("Uploads")), 3)
        self.assertEqual(len(self.fake.names("Reports")), 3)

    def test_below_fetch_the_run_is_refused(self):
        self.phase("shipments")
        with self.assertRaises(CommandError):
            self.run_command(extractor=FakeExtractor())
        self.assertEqual(TmsWrite.objects.count(), 0)

    def test_fetch_step_only_downloads(self):
        self.phase("fetch")
        output, extractor = self.run_command()
        self.assertEqual(extractor.calls, 0)
        self.assertEqual(Document.objects.count(), 2)
        self.assertFalse(match_count())
        self.assertIn("stops after fetching", output)

    def test_extract_step_reads_invoices_but_never_contacts_turvo(self):
        self.phase("extract")
        with mock.patch("pipeline.management.commands.run_hosted.get_tms_client") as tms:
            output, extractor = self.run_command()
        tms.assert_not_called()
        self.assertEqual(extractor.calls, 2)
        self.assertFalse(match_count())
        self.assertIn("stops after extraction", output)

    def test_supervised_phase_sends_only_after_approval(self):
        from matching.models import MatchResult
        from matching.services import approve

        self.phase("attach", approval=True)
        self.run_command()
        self.assertEqual(TmsWrite.objects.count(), 0)
        self.assertEqual(self.fake.names("Processed"), [])
        match = MatchResult.objects.get(outcome="ready")
        approve(match, "reviewer@example.test")
        self.run_command(extractor=FakeExtractor())
        write = TmsWrite.objects.get()
        self.assertEqual((write.invoice_id, write.sent, write.readback_ok), (match.invoice_id, True, True))
        self.assertEqual(len(self.fake.names("Processed")), 1)

    def test_one_tms_client_is_built_per_run(self):
        from tms import factory

        with mock.patch("pipeline.management.commands.run_hosted.get_tms_client", wraps=factory.get_tms_client) as hosted, \
                mock.patch("matching.management.commands.match.get_tms_client", wraps=factory.get_tms_client) as matching, \
                mock.patch("processing.management.commands.process.get_tms_client", wraps=factory.get_tms_client) as processing:
            self.run_command()
        self.assertEqual((hosted.call_count, matching.call_count, processing.call_count), (1, 0, 0))
