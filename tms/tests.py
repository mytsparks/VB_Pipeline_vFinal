import json
import os
import unittest
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase, TestCase

from config.env import load_config
from config.logging import RedactingFilter
from tms.base import RequestCapReached, TmsAuthError, TmsRejected, TmsUnavailable, WritesNotAllowed
from tms.factory import get_tms_client
from tms.fake_turvo import FakeTurvo
from tms.guard import GuardedSession, GuardError, validate_settings
from tms.turvo import TurvoClient, candidate_ids

BASE = Path(settings.BASE_DIR)
ENV = {
    "TMS_MODE": "sandbox",
    "TURVO_BASE_URL": "https://my-sandbox-publicapi.turvo.com/v1", "TURVO_SANDBOX_HOST": "my-sandbox-publicapi.turvo.com",
    "TURVO_API_KEY": "fake-api-key-for-tests-0001", "TURVO_CLIENT_ID": "fake-client-id-0001",
    "TURVO_CLIENT_SECRET": "fake-client-value-0001", "TURVO_USERNAME": "tester@example.test", "TURVO_PASSWORD": "fake-pass-0001", "TURVO_AUTH_MODE": "password",
}
PRODUCTION = {
    "TMS_MODE": "production", "TURVO_BASE_URL": "https://publicapi.turvo.com/v1", "TURVO_SANDBOX_HOST": "",
    "TURVO_DOC_TYPE_KEY": "4100", "TURVO_DOC_TYPE_NAME": "Carrier invoice", "TURVO_INVOICE_STATUS_KEY": "2800", "TURVO_INVOICE_STATUS_NAME": "Draft",
}


def sandbox_config(**env):
    return load_config(BASE, {**ENV, **env})


def make_client(fake=None, allow_writes=True, **env):
    fake = fake or FakeTurvo()
    config = sandbox_config(**env)
    session = GuardedSession(config.turvo, transport=fake, sleep=lambda seconds: None, allow_writes=allow_writes)
    return TurvoClient(config.turvo, session), fake, config


INVOICE = {"invoice_number": "A-1", "invoice_date": "2026-10-20", "amount": "1587.50", "description": "Carrier invoice A-1 (vbp:abc:A1)"}


class GuardTests(SimpleTestCase):
    def test_valid_settings_pass(self):
        self.assertEqual(validate_settings(sandbox_config().turvo), "my-sandbox-publicapi.turvo.com")

    def test_unsafe_sandbox_settings_are_refused(self):
        cases = {
            "production base url": {"TURVO_BASE_URL": "https://publicapi.turvo.com/v1", "TURVO_SANDBOX_HOST": "publicapi.turvo.com"},
            "host mismatch": {"TURVO_SANDBOX_HOST": "other-sandbox.turvo.com"},
            "plain http": {"TURVO_BASE_URL": "http://my-sandbox-publicapi.turvo.com/v1"},
            "host with path": {"TURVO_SANDBOX_HOST": "my-sandbox-publicapi.turvo.com/v1"},
            "missing key": {"TURVO_API_KEY": ""},
            "missing url": {"TURVO_BASE_URL": ""},
        }
        for name, env in cases.items():
            with self.assertRaises(GuardError, msg=name):
                validate_settings(sandbox_config(**env).turvo)

    def test_production_needs_a_turvo_production_host_and_lookup_values(self):
        self.assertEqual(validate_settings(sandbox_config(**PRODUCTION).turvo), "publicapi.turvo.com")
        cases = {
            "sandbox base url": {"TURVO_BASE_URL": "https://my-sandbox-publicapi.turvo.com/v1"},
            "not a turvo host": {"TURVO_BASE_URL": "https://publicapi.turvo.com.example.net/v1"},
            "plain http": {"TURVO_BASE_URL": "http://publicapi.turvo.com/v1"},
            "no document type": {"TURVO_DOC_TYPE_KEY": ""},
            "no status": {"TURVO_INVOICE_STATUS_KEY": ""},
        }
        for name, env in cases.items():
            with self.assertRaises(GuardError, msg=name):
                validate_settings(sandbox_config(**{**PRODUCTION, **env}).turvo)

    def test_production_lookup_values_have_no_sandbox_defaults(self):
        turvo = load_config(BASE, {"TMS_MODE": "production"}).turvo
        self.assertEqual((turvo.doc_type_key, turvo.invoice_status_key), ("", ""))
        self.assertEqual(sandbox_config().turvo.doc_type_key, "3006")

    def test_tms_mode_alone_picks_the_turvo_environment(self):
        self.assertEqual(sandbox_config(**PRODUCTION).turvo.env, "production")
        self.assertEqual(sandbox_config().turvo.env, "sandbox")
        self.assertEqual(get_tms_client(sandbox_config(**PRODUCTION)).mode, "production")
        with self.assertRaises(GuardError):
            get_tms_client(sandbox_config(TMS_MODE="production"))  # a sandbox URL with production mode is refused

    def test_writes_are_switched_on_only_in_step_six(self):
        for phase, expected in (("1", False), ("connect", False), ("shipments", False), ("fetch", False), ("extract", False),
                                ("5", False), ("compare", False), ("attach", True), ("6", True)):
            client = get_tms_client(sandbox_config(PIPELINE_PHASE=phase))
            self.assertEqual(client.session.allow_writes, expected, phase)
        self.assertFalse(get_tms_client(sandbox_config(PIPELINE_PHASE="nonsense")).session.allow_writes)

    def test_error_messages_do_not_contain_secrets(self):
        with self.assertRaises(GuardError) as caught:
            validate_settings(sandbox_config(TURVO_BASE_URL="http://my-sandbox-publicapi.turvo.com/v1").turvo)
        self.assertNotIn("fake-api-key", str(caught.exception))

    def test_only_expected_requests_are_allowed(self):
        client, fake, _ = make_client()
        for method, path in (("DELETE", "/shipments/1"), ("PUT", "/shipments/1"), ("PATCH", "/invoice/1"), ("POST", "/shipments"),
                             ("POST", "/invoice"), ("POST", "/shipments/status/1"), ("POST", "/documents/5"), ("DELETE", "/documents/5")):
            with self.assertRaises(GuardError, msg=f"{method} {path}"):
                client.session.request(method, path)
        self.assertEqual(fake.calls, [])  # nothing reached the network

    def test_document_upload_is_refused_when_writes_are_off(self):
        client, fake, _ = make_client(allow_writes=False)
        with self.assertRaises(WritesNotAllowed):
            client.session.request("POST", "/documents")
        self.assertEqual(fake.calls, [])
        client.session.request("GET", "/shipments/list")  # reads still work

    def test_request_cap_is_a_distinct_soft_stop(self):
        client, _, _ = make_client(TURVO_MAX_REQUESTS_PER_RUN="3")
        with self.assertRaises(RequestCapReached):
            for _ in range(5):
                client.session.request("GET", "/shipments/list")

    def test_bad_credentials_stop_the_run(self):
        client, fake, _ = make_client(FakeTurvo(fail_auth=True))
        with self.assertRaises(TmsAuthError):
            client.check()
        count = len(fake.calls)
        with self.assertRaises(TmsAuthError):
            client.session.request("GET", "/shipments/list")
        self.assertEqual(len(fake.calls), count)  # locked, no further requests

    def test_rate_limit_backs_off_then_succeeds(self):
        class Limited(FakeTurvo):
            hits = 0

            def list_shipments(self, query, body, headers):
                Limited.hits += 1
                if Limited.hits < 3:
                    return 429, {"Status": "ERROR", "details": {"errorMessage": "slow down"}}
                return super().list_shipments(query, body, headers)

        waits = []
        session = GuardedSession(sandbox_config().turvo, transport=Limited(), sleep=waits.append)
        session.request("GET", "/shipments/list")
        self.assertEqual(len(waits), 2)

    def test_server_error_is_retried_for_reads_but_not_writes(self):
        calls = []

        def transport(method, url, headers, body, timeout):
            calls.append(method)
            if "oauth" in url:
                return 200, {}, b'{"access_token": "tokentokentoken1"}'
            return 500, {}, b"{}"

        session = GuardedSession(sandbox_config().turvo, transport=transport, sleep=lambda s: None, allow_writes=True)
        with self.assertRaises(TmsUnavailable):
            session.request("GET", "/shipments/list")
        self.assertGreater(calls.count("GET"), 1)
        calls.clear()
        with self.assertRaises(TmsUnavailable):
            session.request("POST", "/documents", parts=[("attachment", "a.pdf", "application/pdf", b"%PDF")])
        self.assertEqual(calls.count("POST"), 1)

    def test_token_is_redacted_from_logs(self):
        import logging
        client, _, _ = make_client()
        client.check()
        record = logging.LogRecord("t", logging.INFO, "", 0, "token fake-token-value-123456 seen", None, None)
        RedactingFilter().filter(record)
        self.assertNotIn("fake-token-value-123456", record.getMessage())

    def test_candidate_ids(self):
        ids = candidate_ids("31100-00004")
        self.assertIn("31100-00014", ids)
        self.assertIn("31100-00040", ids)  # swapped neighbors
        self.assertNotIn("31100-00004", ids)


class ConnectionTests(SimpleTestCase):
    """Connection checks against the in-memory fake. No network access."""

    def token_request(self, **env):
        client, fake, _ = make_client(**env)
        seen = []
        original = fake.__call__

        def spy(method, url, headers, body, timeout):
            if "oauth" in url:
                seen.append((url, headers, json.loads(body)))
            return original(method, url, headers, body, timeout)

        client.session.transport = spy
        return client, seen

    def test_ping_signs_in_and_reads(self):
        client, fake, _ = make_client()
        self.assertIn("Turvo sandbox", client.check())
        self.assertEqual([p for m, p in fake.calls], ["/oauth/token", "/shipments/list"])

    def test_production_client_says_so(self):
        fake = FakeTurvo(host="publicapi.turvo.com")
        config = sandbox_config(**PRODUCTION)
        client = TurvoClient(config.turvo, GuardedSession(config.turvo, transport=fake, sleep=lambda s: None))
        self.assertEqual(client.mode, "production")
        self.assertIn("Turvo production", client.check())

    def test_client_credentials_puts_secrets_in_the_body_only(self):
        client, seen = self.token_request(TURVO_AUTH_MODE="client_credentials", TURVO_USERNAME="", TURVO_PASSWORD="")
        client.check()
        url, headers, body = seen[0]
        self.assertEqual(body["grant_type"], "client_credentials")
        self.assertEqual(body["client_id"], "fake-client-id-0001")
        self.assertNotIn("?", url)
        self.assertNotIn("username", body)
        self.assertIn("x-api-key", headers)

    def test_password_mode_uses_query_credentials_and_needs_user(self):
        client, seen = self.token_request(TURVO_AUTH_MODE="password")
        client.check()
        url, _, body = seen[0]
        self.assertEqual(body["grant_type"], "password")
        self.assertIn("client_id=", url)
        with self.assertRaises(GuardError):
            validate_settings(sandbox_config(TURVO_AUTH_MODE="password", TURVO_USERNAME="").turvo)

    def test_unknown_auth_mode_is_refused(self):
        with self.assertRaises(GuardError):
            validate_settings(sandbox_config(TURVO_AUTH_MODE="magic").turvo)


LIVE = os.environ.get("TURVO_LIVE_TESTS") == "1"


@unittest.skipUnless(LIVE, "Set TURVO_LIVE_TESTS=1 to run a read-only check against the real Turvo sandbox.")
class LiveSandboxTests(SimpleTestCase):
    """Read only. Uses the real .env."""

    def test_ping(self):
        config = load_config(BASE)
        self.assertIn("signed in", TurvoClient(config.turvo).check())


class ClientTests(SimpleTestCase):
    def test_reads_a_shipment_by_printed_id(self):
        client, fake, _ = make_client()
        custom = fake.add_shipment(lines=(("Freight - flat", 1000.0), ("Fuel surcharge", 150.0)), carrier="Test Carrier Co")
        order = client.find_shipment(custom).carrier_orders[0]
        self.assertEqual((order.carrier_name, order.currency, order.total), ("Test Carrier Co", "USD", Decimal("1150")))
        self.assertEqual(len(order.lines), 2)
        self.assertIsNone(client.find_shipment("31999-99999"))

    def test_suggestions_find_a_near_miss(self):
        client, fake, _ = make_client()
        custom = fake.add_shipment()
        wrong = custom[:-1] + str((int(custom[-1]) + 1) % 10)
        self.assertEqual([s.shipment_id for s in client.search_shipments(wrong)], [custom])

    def test_attach_sends_invoice_fields_and_reads_them_back(self):
        client, fake, _ = make_client()
        shipment = client.find_shipment(fake.add_shipment())
        result = client.attach_document(shipment, shipment.carrier_orders[0], "inv.pdf", "application/pdf", b"%PDF", INVOICE)
        sent = next(iter(fake.documents.values()))[0]["attributes"]
        self.assertEqual((sent["invoice_no"], sent["invoice_amount"], sent["create"], sent["account"]["type"]), ("A-1", 1587.5, True, "CARRIERORDER"))
        self.assertEqual(sent["due_date"], "2026-11-19T00:00:00.000Z")
        self.assertEqual({p for m, p in fake.calls if m == "POST"}, {"/oauth/token", "/documents"})
        documents = client.list_documents(shipment)
        self.assertEqual([(d.document_id, d.name) for d in documents], [(result.reference, "inv.pdf")])
        self.assertIn("vbp:abc:A1", documents[0].description)
        stored = client.read_document(result.reference)
        self.assertEqual((stored.invoice_number, stored.amount), ("A-1", Decimal("1587.5")))

    def test_invoice_fields_that_turvo_did_not_keep_read_back_empty(self):
        client, fake, _ = make_client(FakeTurvo(drop_invoice_fields=True))
        shipment = client.find_shipment(fake.add_shipment())
        result = client.attach_document(shipment, shipment.carrier_orders[0], "inv.pdf", "application/pdf", b"%PDF", INVOICE)
        self.assertEqual(client.read_document(result.reference).invoice_number, "")
        self.assertEqual(client.read_document("missing").invoice_number, "")

    def test_rejection_is_reported(self):
        client, fake, _ = make_client(FakeTurvo(reject_documents="Document type not allowed"))
        shipment = client.find_shipment(fake.add_shipment())
        with self.assertRaises(TmsRejected) as caught:
            client.attach_document(shipment, shipment.carrier_orders[0], "inv.pdf", "application/pdf", b"%PDF", INVOICE)
        self.assertIn("Document type not allowed", str(caught.exception))


class PhaseCommandTests(TestCase):
    """Read-only commands for the early phases, and the phase refusals of the later commands."""

    def config(self, value):
        from config.samples import sample_config

        return sample_config(pipeline_phase=value)

    def call(self, name, value, *args, **options):
        from io import StringIO

        from django.core.management import call_command
        from django.test import override_settings

        out = StringIO()
        with override_settings(APP=self.config(value)):
            call_command(name, *args, stdout=out, **options)
        return out.getvalue()

    def test_read_shipments_saves_what_it_read_and_writes_nothing(self):
        import csv
        import tempfile

        from django.core.management.base import CommandError

        with self.assertRaises(CommandError):
            self.call("read_shipments", "connect", "31000-00001")
        with tempfile.TemporaryDirectory() as folder:
            output = self.call("read_shipments", "shipments", "31000-00001", "31999-99999", output_dir=folder)
            saved = next(Path(folder).glob("shipments-mock-*.csv"))
            with saved.open(encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
        self.assertIn("1 found, 1 not found", output)
        self.assertEqual({row["Shipment"] for row in rows}, {"31000-00001", "31999-99999"})
        self.assertIn("Northwind Freight Lines", {row["Carrier"] for row in rows})

    def test_inspect_shipment_is_allowed_from_the_shipments_phase(self):
        self.assertIn("Nothing was written", self.call("inspect_shipment", "shipments", "31000-00001"))

    def test_check_connections_runs_in_every_phase_and_fails_when_one_check_fails(self):
        from unittest import mock

        from django.core.management.base import CommandError

        module = "config.management.commands.check_connections"
        with mock.patch(f"{module}.check_claude", return_value="model found"), \
                mock.patch(f"{module}.check_turvo", return_value="signed in"), \
                mock.patch(f"{module}.check_sharepoint", return_value="site found"):
            self.assertIn("All connections work", self.call("check_connections", "connect"))
        with mock.patch(f"{module}.check_claude", side_effect=RuntimeError("bad key")), \
                mock.patch(f"{module}.check_turvo", return_value="signed in"), \
                mock.patch(f"{module}.check_sharepoint", return_value="site found"):
            with self.assertRaises(CommandError):
                self.call("check_connections", "connect")

    def test_extraction_and_runs_need_the_compare_phase(self):
        from django.core.management.base import CommandError

        for name, options in (("extract", {}), ("run", {})):
            with self.subTest(name), self.assertRaises(CommandError) as raised:
                self.call(name, "shipments", **options)
            self.assertIn("PIPELINE_PHASE", str(raised.exception))
