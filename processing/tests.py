import dataclasses
import json
import tempfile
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.utils import timezone

from config.samples import make_invoice, sample_config
from extraction.models import ExtractionRun, Invoice, InvoiceLine
from matching.models import MatchResult
from matching.services import approve, evaluate, override, save_match
from processing.models import TmsWrite
from processing.services import (
    ProcessAborted, WriteBudget, WritesPaused, budget_for_run, process_match, set_paused, write_key, written_for,
)
from tms.base import WritesNotAllowed
from tms.factory import get_tms_client
from tms.fake_turvo import FakeTurvo
from tms.guard import GuardedSession
from tms.tests import sandbox_config
from tms.turvo import TurvoClient


class FakeTty:
    def isatty(self):
        return True


def matched(config, tms, **values):
    invoice = make_invoice(**values)
    return save_match(invoice, evaluate(invoice, tms, config))


def fixture_copy(config, shipment_id, **simulation):
    """A temporary fixture folder with one shipment whose simulation block is changed."""
    folder = Path(tempfile.mkdtemp())
    source = json.loads((config.tms_fixture_dirs[0] / f"{shipment_id}.json").read_text())
    source["simulation"] = simulation
    (folder / f"{shipment_id}.json").write_text(json.dumps(source))
    return dataclasses.replace(config, tms_fixture_dirs=(folder,))


class ProcessServiceTests(TestCase):
    def setUp(self):
        self.config = sample_config()
        self.tms = get_tms_client(self.config)

    def process(self, match, dry_run=False, limit=50, config=None):
        config = config or self.config
        return process_match(match, get_tms_client(config), WriteBudget(limit), config, dry_run=dry_run)

    def test_ready_invoice_is_written_once_and_read_back(self):
        match = matched(self.config, self.tms)
        result = self.process(match)
        self.assertEqual(result.status, "processed", result.messages)
        write = TmsWrite.objects.get()
        self.assertEqual((write.operation, write.status, write.sent, write.readback_ok), ("attach_document", "success", True, True))
        self.assertEqual(write.request_summary["invoice_number"], match.invoice.invoice_number)
        self.assertIsNotNone(written_for(match, "mock"))

    def test_rerun_writes_nothing_new(self):
        match = matched(self.config, self.tms)
        self.process(match)
        self.assertEqual(self.process(match).status, "already_done")
        self.assertEqual(TmsWrite.objects.count(), 1)

    def test_extracting_the_same_file_again_cannot_write_it_twice(self):
        first = matched(self.config, self.tms)
        self.process(first)
        old = first.invoice
        run = ExtractionRun.objects.create(document=old.document, model="test", prompt_version="v9", status="success")
        again = Invoice.objects.create(
            document=old.document, extraction_run=run, shipment_id=old.shipment_id, carrier_name=old.carrier_name,
            invoice_number=old.invoice_number, invoice_date=old.invoice_date, currency=old.currency,
            total_amount=old.total_amount, overall_confidence=0.95, field_details=old.field_details,
        )
        for line in old.lines.all():
            InvoiceLine.objects.create(invoice=again, position=line.position, charge_type=line.charge_type, amount=line.amount, confidence=0.9)
        self.assertEqual(write_key(again, "31000-00001"), write_key(old, "31000-00001"))
        second = save_match(again, evaluate(again, self.tms, self.config))
        self.assertEqual(self.process(second).status, "already_done")
        self.assertEqual(TmsWrite.objects.filter(sent=True).count(), 1)

    def test_dry_run_writes_nothing(self):
        match = matched(self.config, self.tms)
        self.assertEqual(self.process(match, dry_run=True).status, "dry_run")
        self.assertEqual(TmsWrite.objects.count(), 0)

    def test_rejected_write_is_recorded(self):
        match = matched(self.config, self.tms, shipment_id="31000-00003", carrier_name="Sunrise Cargo Movers",
                        total_amount=Decimal("900.00"), lines=[("Drayage", "800.00"), ("Chassis fee", "100.00")])
        self.assertEqual(self.process(match).status, "failed")
        write = TmsWrite.objects.get()
        self.assertEqual((write.status, write.http_status), ("failed", 422))
        self.assertIn("simulated rejection", write.error)

    def test_write_cap_stops_before_sending(self):
        match = matched(self.config, self.tms)
        self.assertEqual(self.process(match, limit=0).status, "stopped")
        self.assertEqual(TmsWrite.objects.count(), 0)

    def test_daily_cap_counts_earlier_writes_today(self):
        config = sample_config(tms_max_writes_per_day=1)
        self.assertEqual(budget_for_run(config, "mock").remaining, 1)
        self.process(matched(self.config, self.tms))
        self.assertEqual(budget_for_run(config, "mock").remaining, 0)
        TmsWrite.objects.update(created_at=timezone.now() - timedelta(days=2))
        self.assertEqual(budget_for_run(config, "mock").remaining, 1)

    def test_auth_error_aborts_the_run(self):
        config = fixture_copy(self.config, "31000-00001", auth_error=True)
        match = matched(config, get_tms_client(config))
        with self.assertRaises(ProcessAborted):
            self.process(match, config=config)
        self.assertEqual(TmsWrite.objects.get().status, "failed")

    def test_kill_switch_stops_before_anything_is_sent(self):
        match = matched(self.config, self.tms)
        set_paused(True, "tester", "checking a problem")
        with self.assertRaises(WritesPaused) as caught:
            self.process(match)
        self.assertIn("checking a problem", str(caught.exception))
        self.assertEqual(TmsWrite.objects.count(), 0)
        set_paused(False, "tester", "fixed")
        self.assertEqual(self.process(match).status, "processed")

    def test_writes_are_refused_below_the_attach_phases(self):
        config = sample_config(pipeline_phase="compare")
        match = matched(config, get_tms_client(config))
        with self.assertRaises(WritesNotAllowed):
            self.process(match, config=config)
        self.assertEqual(TmsWrite.objects.count(), 0)

    def test_invoice_that_changed_since_matching_is_not_sent(self):
        match = matched(self.config, self.tms)
        Invoice.objects.filter(pk=match.invoice_id).update(total_amount=Decimal("2500.00"))
        match.refresh_from_db()
        result = self.process(match)
        self.assertEqual(result.status, "changed")
        self.assertIn("no longer ready", result.messages[0])
        match.refresh_from_db()
        self.assertEqual(match.outcome, "needs_review")
        self.assertEqual(TmsWrite.objects.count(), 0)

    def test_override_covers_only_the_flags_the_person_saw(self):
        match = matched(self.config, self.tms, currency="CAD")
        override(match, "Carrier confirmed the currency", by="tester")
        self.assertEqual(match.overridden_flags, ["currency_mismatch"])
        Invoice.objects.filter(pk=match.invoice_id).update(total_amount=Decimal("2500.00"))
        match.refresh_from_db()
        result = self.process(match)
        self.assertEqual(result.status, "changed")
        self.assertIn("did not cover", result.messages[0])

    def test_override_is_sent_when_nothing_new_was_raised(self):
        match = matched(self.config, self.tms, currency="CAD")
        override(match, "Carrier confirmed the currency", by="tester")
        self.assertEqual(self.process(match).status, "processed")

    def test_supervised_phase_needs_an_approval_for_the_current_comparison(self):
        config = sample_config(pipeline_phase="attach", attach_require_approval=True)
        match = matched(config, get_tms_client(config))
        self.assertEqual(self.process(match, config=config).status, "needs_approval")
        approve(match, "reviewer@example.test")
        self.assertTrue(match.is_approved)
        self.assertEqual(self.process(match, config=config).status, "processed")
        self.assertEqual(TmsWrite.objects.get().approved_by, "reviewer@example.test")

    def test_approval_lapses_when_the_comparison_changes(self):
        config = sample_config(pipeline_phase="attach", attach_require_approval=True)
        match = matched(config, get_tms_client(config))
        approve(match, "reviewer@example.test")
        Invoice.objects.filter(pk=match.invoice_id).update(total_amount=Decimal("1588.50"))  # within tolerance, rows change
        InvoiceLine.objects.filter(invoice_id=match.invoice_id, charge_type="Detention").update(amount=Decimal("151.00"))
        match.refresh_from_db()
        result = self.process(match, config=config)
        self.assertEqual(result.status, "changed")
        match.refresh_from_db()
        self.assertFalse(match.is_approved)
        self.assertEqual(TmsWrite.objects.count(), 0)

    def test_invoice_details_not_kept_by_the_tms_is_a_discrepancy(self):
        config = fixture_copy(self.config, "31000-00001", drop_invoice_fields=True)
        match = matched(config, get_tms_client(config))
        result = self.process(match, config=config)
        self.assertEqual(result.status, "discrepancy")
        self.assertIn("did not keep the invoice number", " ".join(result.messages))
        self.assertFalse(TmsWrite.objects.get().readback_ok)

    def test_missing_original_file_fails_without_sending(self):
        match = matched(self.config, self.tms)
        Path(match.invoice.document.path).unlink()
        self.assertEqual(self.process(match).status, "failed")
        self.assertFalse(TmsWrite.objects.get().sent)

    def test_processed_invoice_is_seen_as_duplicate_by_later_matching(self):
        first = matched(self.config, self.tms, invoice_number="SAME-1")
        self.process(first)
        second = make_invoice(invoice_number="SAME-1")
        self.assertIn("duplicate_invoice", {f.code for f in evaluate(second, self.tms, self.config).flags})


class TurvoFlowTests(TestCase):
    """The same processing code against the offline fake Turvo."""

    def setUp(self):
        self.fake = FakeTurvo()
        self.fake.add_shipment(custom_id="31000-00001")
        self.config = dataclasses.replace(sandbox_config(), pipeline_phase="attach", attach_require_approval=False)

    def turvo(self):
        session = GuardedSession(self.config.turvo, transport=self.fake, sleep=lambda s: None, allow_writes=True)
        return TurvoClient(self.config.turvo, session)

    def send(self, match):
        return process_match(match, self.turvo(), WriteBudget(10), self.config)

    def test_document_is_attached_once_and_confirmed(self):
        match = matched(self.config, self.turvo())
        result = self.send(match)
        self.assertEqual(result.status, "processed", result.messages)
        self.assertEqual(sum(len(v) for v in self.fake.documents.values()), 1)
        self.assertTrue(TmsWrite.objects.get(mode="sandbox").readback_ok)
        self.assertNotIn(("POST", "/invoice"), self.fake.calls)

    def test_document_already_in_turvo_is_not_uploaded_again(self):
        match = matched(self.config, self.turvo())
        self.send(match)
        TmsWrite.objects.all().delete()  # as if the earlier record were lost
        result = self.send(match)
        self.assertEqual(result.status, "already_done")
        self.assertEqual(sum(len(v) for v in self.fake.documents.values()), 1)
        write = TmsWrite.objects.get()
        self.assertEqual((write.sent, write.readback_ok), (False, True))

    def test_turvo_not_keeping_the_invoice_details_is_a_discrepancy(self):
        self.fake.drop_invoice_fields = True
        match = matched(self.config, self.turvo())
        self.assertEqual(self.send(match).status, "discrepancy")


@override_settings(APP=sample_config())
class ProcessCommandTests(TestCase):
    def setUp(self):
        self.config = sample_config()
        self.tms = get_tms_client(self.config)

    def run_process(self, answers=(), **options):
        out = StringIO()
        with mock.patch("config.ui.sys.stdin", FakeTty()), mock.patch("builtins.input", side_effect=list(answers)):
            call_command("process", stdout=out, **options)
        return out.getvalue()

    def test_interactive_yes_sends_the_invoice(self):
        matched(self.config, self.tms)
        self.assertIn("1 invoice(s) processed", self.run_process(["y"]))
        self.assertEqual(TmsWrite.objects.filter(status="success").count(), 1)

    def test_interactive_no_sends_nothing(self):
        matched(self.config, self.tms)
        self.assertIn("1 declined by you", self.run_process(["n"]))
        self.assertEqual(TmsWrite.objects.count(), 0)

    def test_held_invoice_needs_a_note_to_override(self):
        match = matched(self.config, self.tms, currency="CAD")
        output = self.run_process(["y", "o", "Confirmed with the carrier"])
        match.refresh_from_db()
        self.assertEqual((match.outcome, match.override_note), ("overridden", "Confirmed with the carrier"))
        self.assertIn("approved despite flags", output)
        self.assertEqual(TmsWrite.objects.filter(status="success").count(), 1)

    def test_held_invoice_is_not_sent_when_skipped(self):
        matched(self.config, self.tms, currency="CAD")
        self.run_process(["y", "s"])
        self.assertEqual(TmsWrite.objects.count(), 0)

    def test_yes_never_sends_held_invoices(self):
        matched(self.config, self.tms)
        matched(self.config, self.tms, currency="CAD")
        output = self.run_process(yes=True, no_input=True)
        self.assertEqual(TmsWrite.objects.filter(status="success").count(), 1)
        self.assertIn("1 held for review", output)

    def test_non_interactive_without_yes_is_refused(self):
        matched(self.config, self.tms)
        with self.assertRaises(CommandError):
            call_command("process", no_input=True, stdout=StringIO())

    def test_dry_run_changes_nothing(self):
        matched(self.config, self.tms)
        self.assertIn("Dry run. 1 invoice(s) would be written", self.run_process(dry_run=True))
        self.assertEqual(TmsWrite.objects.count(), 0)

    def test_compare_phase_allows_only_a_dry_run(self):
        config = sample_config(pipeline_phase="compare")
        matched(config, get_tms_client(config))
        with override_settings(APP=config):
            with self.assertRaises(CommandError):
                self.run_process(yes=True, no_input=True)
            self.assertIn("would be written", self.run_process(dry_run=True))
        self.assertEqual(TmsWrite.objects.count(), 0)

    def test_supervised_phase_refuses_yes_and_sends_only_approved_invoices(self):
        config = sample_config(pipeline_phase="attach", attach_require_approval=True)
        match = matched(config, get_tms_client(config))
        with override_settings(APP=config):
            with self.assertRaises(CommandError):
                self.run_process(yes=True)
            self.assertIn("1 waiting for approval", self.run_process(no_input=True))
            self.assertEqual(TmsWrite.objects.count(), 0)
            approve(match, "reviewer@example.test")
            self.run_process(no_input=True)
        write = TmsWrite.objects.get()
        self.assertEqual((write.invoice_id, write.approved_by), (match.invoice_id, "reviewer@example.test"))

    def test_supervised_prompt_records_who_approved(self):
        config = sample_config(pipeline_phase="attach", attach_require_approval=True)
        matched(config, get_tms_client(config))
        with override_settings(APP=config):
            self.run_process(["y"])
        self.assertTrue(TmsWrite.objects.get().approved_by.startswith("cli:"))

    def test_kill_switch_sends_nothing(self):
        matched(self.config, self.tms)
        call_command("pause_writes", on=True, reason="audit", stdout=StringIO())
        output = self.run_process(yes=True, no_input=True)
        self.assertIn("Nothing was sent", output)
        self.assertEqual(TmsWrite.objects.count(), 0)
        with self.assertRaises(CommandError):
            call_command("pause_writes", off=True, stdout=StringIO())  # a reason is required to resume
        call_command("pause_writes", off=True, reason="audit done", stdout=StringIO())
        self.run_process(yes=True, no_input=True)
        self.assertEqual(TmsWrite.objects.count(), 1)
