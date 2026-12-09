import tempfile
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase, TestCase, override_settings

from config.database import database_from_url
from config.env import ConfigError, load_config
from intake.models import Document
from intake.sharepoint_fetch import fetch_uploads
from sharepoint.client import SharePointClient
from sharepoint.fake_graph import FakeGraph
from sharepoint.guard import GraphSession, GuardError, SharePointAuthError, SharePointRejected, validate_settings

BASE = Path(settings.BASE_DIR)
SITE = "fake.sharepoint.com,aaa,bbb"
ENV = {
    "GRAPH_TENANT_ID": "tenant-0001", "GRAPH_CLIENT_ID": "client-0001", "GRAPH_CLIENT_SECRET": "fake-graph-value-0001",
    "SHAREPOINT_SITE_ID": SITE, "SHAREPOINT_MOVE_PROCESSED": "true", "PIPELINE_PHASE": "attach", "ATTACH_REQUIRE_APPROVAL": "false",
}
PDF = b"%PDF-1.4 /Type /Page test"


def hosted_config(**env):
    return load_config(BASE, {**ENV, **env})


def make_client(fake=None, **env):
    fake = fake or FakeGraph(site_id=SITE)
    config = hosted_config(**env)
    session = GraphSession(config.sharepoint, transport=fake, sleep=lambda seconds: None)
    return SharePointClient(config.sharepoint, session), fake, config


class SettingsTests(SimpleTestCase):
    def test_defaults_name_the_three_folders(self):
        sp = hosted_config().sharepoint
        self.assertEqual((sp.uploads_folder, sp.processed_folder, sp.reports_folder), ("Uploads", "Processed", "Reports"))
        self.assertTrue(sp.configured)

    def test_unconfigured_lists_what_is_missing(self):
        sp = load_config(BASE, {}).sharepoint
        self.assertFalse(sp.configured)
        self.assertIn("SHAREPOINT_SITE_ID", sp.missing())

    def test_secret_is_masked(self):
        self.assertNotIn("fake-graph-value-0001", repr(hosted_config()))

    def test_default_caps(self):
        config = load_config(BASE, {})
        self.assertEqual((config.max_docs_per_run, config.max_pipeline_docs_per_run, config.tms_max_writes_per_run), (10, 50, 25))
        self.assertEqual((config.tms_max_writes_per_day, config.pipeline_phase, config.tms_mode), (25, "connect", "mock"))

    def test_folders_must_differ_and_be_single_names(self):
        with self.assertRaises(GuardError):
            validate_settings(hosted_config(SHAREPOINT_REPORTS_FOLDER="Uploads").sharepoint)
        with self.assertRaises(GuardError):
            validate_settings(hosted_config(SHAREPOINT_UPLOADS_FOLDER="Documents/Uploads").sharepoint)

    def test_database_url_is_parsed(self):
        entry = database_from_url("postgresql://vbadmin:p%40ss@psql-test.postgres.database.azure.com:5432/vbpipeline?sslmode=require")
        self.assertEqual((entry["USER"], entry["PASSWORD"], entry["NAME"], entry["PORT"]), ("vbadmin", "p@ss", "vbpipeline", "5432"))
        self.assertEqual(entry["OPTIONS"], {"sslmode": "require"})
        with self.assertRaises(ConfigError):
            database_from_url("mysql://a:b@host/db")


class GuardTests(SimpleTestCase):
    def setUp(self):
        self.client, self.fake, self.config = make_client()
        self.session = self.client.session

    def test_delete_and_post_are_refused(self):
        for method in ("DELETE", "POST", "PUT"):
            with self.assertRaises(GuardError):
                self.session.check_allowed(method, f"{self.session.site_path}/drive/items/abc")

    def test_put_only_directly_inside_reports(self):
        site = self.session.site_path
        self.session.check_allowed("PUT", f"{site}/drive/root:/Reports/run.csv:/content")
        for path in (f"{site}/drive/root:/Uploads/run.csv:/content", f"{site}/drive/root:/Reports/sub/run.csv:/content",
                     f"{site}/drive/root:/Reports/../Uploads/x.csv:/content"):
            with self.assertRaises(GuardError):
                self.session.check_allowed("PUT", path)

    def test_patch_only_a_single_item(self):
        site = self.session.site_path
        self.session.check_allowed("PATCH", f"{site}/drive/items/abc123")
        for path in (f"{site}/drive/items/abc/children", f"{site}/drive/items/", f"{site}/drive"):
            with self.assertRaises(GuardError):
                self.session.check_allowed("PATCH", path)

    def test_other_sites_cannot_be_read(self):
        with self.assertRaises(GuardError):
            self.session.check_allowed("GET", "/sites/other.sharepoint.com,x,y/drive")
        with self.assertRaises(GuardError):
            self.session.check_allowed("GET", "/me/drive")

    def test_download_must_be_sharepoint_and_never_carries_the_token(self):
        item = self.fake.add_file("a.pdf", PDF)
        self.assertEqual(self.client.download(self.client.list_files("Uploads")[0]), PDF)
        self.assertEqual(self.fake.sent_authorization[-1], ("fake-tenant.sharepoint.com", ""))
        with self.assertRaises(GuardError):
            self.session.download("https://evil.example.com/file")
        with self.assertRaises(GuardError):
            self.session.download("http://fake-tenant.sharepoint.com/file")
        self.assertIn(item, self.fake.files)

    def test_request_cap(self):
        client, fake, _ = make_client(GRAPH_MAX_REQUESTS_PER_RUN="2")
        with self.assertRaises(Exception) as caught:
            for _ in range(3):
                client.list_files("Uploads")
        self.assertIn("request cap", str(caught.exception))

    def test_auth_failure_locks_the_session(self):
        client, fake, _ = make_client(FakeGraph(site_id=SITE, fail_auth=True))
        with self.assertRaises(SharePointAuthError):
            client.list_files("Uploads")
        calls = len(fake.calls)
        with self.assertRaises(SharePointAuthError):
            client.list_files("Uploads")
        self.assertEqual(len(fake.calls), calls)

    def test_throttling_is_retried(self):
        client, fake, _ = make_client()
        real, answers = fake.__call__, [429, 429]

        def flaky(method, url, headers, body, timeout):
            if "children" in url and answers:
                return answers.pop(0), {"Retry-After": "1"}, b""
            return real(method, url, headers, body, timeout)

        client.session.transport = flaky
        self.assertEqual(client.list_files("Uploads"), [])


class ClientTests(SimpleTestCase):
    def test_list_move_and_report(self):
        client, fake, _ = make_client()
        item = fake.add_file("invoice.pdf", PDF)
        files = client.list_files("Uploads")
        self.assertEqual([(f.name, f.item_id) for f in files], [("invoice.pdf", item)])
        moved = client.move(item, "Processed", "20261102-120000_invoice.pdf")
        self.assertEqual(moved.item_id, item)
        self.assertEqual(fake.names("Processed"), ["20261102-120000_invoice.pdf"])
        self.assertEqual(fake.names("Uploads"), [])
        client.upload_report("run-1-all-invoices.csv", b"a,b\r\n")
        self.assertEqual(fake.names("Reports"), ["run-1-all-invoices.csv"])

    def test_report_names_with_spaces_work(self):
        client, fake, _ = make_client()
        client.upload_report("run 1.csv", b"x")
        self.assertEqual(fake.names("Reports"), ["run 1.csv"])

    def test_read_only_grant_fails_at_the_first_write_and_stops(self):
        client, fake, _ = make_client(FakeGraph(site_id=SITE, deny_writes=True))
        item = fake.add_file("invoice.pdf", PDF)
        with self.assertRaises(SharePointAuthError):
            client.move(item, "Processed", "x.pdf")

    def test_missing_folder_is_a_clear_error(self):
        client, _, _ = make_client()
        with self.assertRaises(SharePointRejected):
            client.list_files("Nope")

    def test_connection_check(self):
        client, _, _ = make_client()
        self.assertIn("Documents", client.check())


class FetchTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        override = override_settings(BASE_DIR=self.tmp.name)
        override.enable()
        self.addCleanup(override.disable)
        self.client, self.fake, self.config = make_client()
        self.now = self.fake.now

    def fetch(self, **kwargs):
        return fetch_uploads(self.client, self.config, now=self.now, **kwargs)

    def test_new_files_are_registered_with_their_sharepoint_details(self):
        item = self.fake.add_file("invoice_a.pdf", PDF + b"a")
        summary = self.fetch()
        self.assertEqual(summary.added, 1)
        document = Document.objects.get()
        self.assertEqual((document.file_name, document.sp_item_id, document.source), ("invoice_a.pdf", item, "real"))
        self.assertTrue(document.sp_etag and document.sp_web_url)
        self.assertTrue((Path(self.tmp.name) / "data" / "sharepoint").exists())

    def test_second_fetch_does_not_download_again(self):
        self.fake.add_file("invoice_a.pdf", PDF + b"a")
        self.fetch()
        downloads = [c for c in self.fake.calls if "download" in c[1]]
        summary = self.fetch()
        self.assertEqual((summary.added, summary.already_known), (0, 1))
        self.assertEqual(len([c for c in self.fake.calls if "download" in c[1]]), len(downloads))

    def test_unsupported_temporary_and_oversized_files_are_skipped_with_a_reason(self):
        self.fake.add_file("notes.txt", b"hello")
        self.fake.add_file("~$invoice.pdf", b"lock")
        self.fake.add_file("big.pdf", b"x" * 100)
        config = hosted_config()  # settings are frozen, so lower the size limit on a fresh copy
        object.__setattr__(config.sharepoint, "max_file_bytes", 50)
        summary = fetch_uploads(self.client, config, now=self.now)
        reasons = {item.name: item.reason for item in summary.skipped}
        self.assertIn("unsupported", reasons["notes.txt"])
        self.assertIn("temporary", reasons["~$invoice.pdf"])
        self.assertIn("20 MB", reasons["big.pdf"])
        self.assertEqual(Document.objects.count(), 0)

    def test_file_still_being_uploaded_waits(self):
        self.fake.add_file("new.pdf", PDF, age_seconds=30)
        self.assertEqual(self.fetch().added, 0)
        self.assertEqual(Document.objects.count(), 0)

    def test_exact_copy_is_reported_and_not_registered_twice(self):
        self.fake.add_file("a.pdf", PDF)
        self.fake.add_file("a copy.pdf", PDF)
        summary = self.fetch()
        self.assertEqual((summary.added, summary.duplicates), (1, 1))
        self.assertIn("exact copy", summary.skipped[0].reason)

    def test_per_run_cap_stops_fetching(self):
        for index in range(3):
            self.fake.add_file(f"f{index}.pdf", PDF + bytes([index]))
        config = hosted_config(PIPELINE_MAX_DOCS_PER_RUN="2")
        summary = fetch_uploads(self.client, config, now=self.now)
        self.assertEqual(summary.added, 2)
        self.assertIn("cap of 2", summary.stopped_reason)

    def test_dry_run_downloads_and_registers_nothing(self):
        self.fake.add_file("a.pdf", PDF)
        summary = self.fetch(dry_run=True)
        self.assertEqual(summary.added, 1)
        self.assertEqual(Document.objects.count(), 0)
        self.assertFalse([c for c in self.fake.calls if "download" in c[1]])
