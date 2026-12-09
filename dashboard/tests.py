import dataclasses
import io
from datetime import datetime, time, timedelta, timezone
from unittest import mock

from django.core.cache import cache
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone as dj_timezone

from config.env import DashboardSettings
from pipeline.models import PipelineRun, RunRequest, ScheduleSetting
from pipeline.schedule import EASTERN, describe, is_due, next_run
from pipeline.services import claim_requests, finish_run, start_run
from sharepoint.tests import hosted_config

UTC = timezone.utc


def eastern(year, month, day, hour, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=EASTERN)


def setting(mode, updated, **values):
    return ScheduleSetting(mode=mode, updated_at=updated.astimezone(UTC), **values)


class ScheduleRuleTests(SimpleTestCase):
    saved = eastern(2026, 11, 2, 7)  # Monday

    def test_off_is_never_due(self):
        rule = setting("off", self.saved)
        self.assertFalse(is_due(rule, None, eastern(2026, 11, 3, 9)))
        self.assertIsNone(next_run(rule, None, eastern(2026, 11, 3, 9)))
        self.assertEqual(describe(rule), "Off")

    def test_daily_runs_once_after_the_time_passes(self):
        rule = setting("daily", self.saved, daily_time=time(8, 0), weekdays_only=False)
        self.assertFalse(is_due(rule, None, eastern(2026, 11, 2, 7, 59)))
        self.assertTrue(is_due(rule, None, eastern(2026, 11, 2, 8, 1)))
        ran = eastern(2026, 11, 2, 8, 1).astimezone(UTC)
        self.assertFalse(is_due(rule, ran, eastern(2026, 11, 2, 12)))
        self.assertTrue(is_due(rule, ran, eastern(2026, 11, 3, 8, 1)))

    def test_daily_does_not_catch_up_on_times_before_it_was_saved(self):
        rule = setting("daily", eastern(2026, 11, 2, 9), daily_time=time(8, 0), weekdays_only=False)
        self.assertFalse(is_due(rule, None, eastern(2026, 11, 2, 9, 30)))
        self.assertEqual(next_run(rule, None, eastern(2026, 11, 2, 9, 30)), eastern(2026, 11, 3, 8))

    def test_weekdays_only_skips_the_weekend(self):
        rule = setting("daily", eastern(2026, 11, 2, 7), daily_time=time(8, 0), weekdays_only=True)
        friday_run = eastern(2026, 11, 6, 8, 1).astimezone(UTC)
        self.assertFalse(is_due(rule, friday_run, eastern(2026, 11, 7, 9)))  # Saturday
        self.assertFalse(is_due(rule, friday_run, eastern(2026, 11, 8, 9)))  # Sunday
        self.assertTrue(is_due(rule, friday_run, eastern(2026, 11, 9, 8, 5)))  # Monday
        self.assertEqual(next_run(rule, friday_run, eastern(2026, 11, 7, 9)), eastern(2026, 11, 9, 8))

    def test_daily_follows_daylight_saving_time(self):
        rule = setting("daily", eastern(2026, 10, 30, 7), daily_time=time(8, 0), weekdays_only=False)
        after_change = eastern(2026, 11, 2, 8, 1)  # clocks went back on Nov 1
        self.assertTrue(is_due(rule, eastern(2026, 11, 1, 8, 1).astimezone(UTC), after_change))
        self.assertEqual(next_run(rule, after_change.astimezone(UTC), after_change).utcoffset(), timedelta(hours=-5))

    def test_interval_counts_from_the_save_time_then_from_the_last_run(self):
        rule = setting("interval", self.saved, interval_hours=4)
        self.assertFalse(is_due(rule, None, eastern(2026, 11, 2, 10, 59)))
        self.assertTrue(is_due(rule, None, eastern(2026, 11, 2, 11, 1)))
        last = eastern(2026, 11, 2, 11, 1).astimezone(UTC)
        self.assertFalse(is_due(rule, last, eastern(2026, 11, 2, 14)))
        self.assertTrue(is_due(rule, last, eastern(2026, 11, 2, 15, 2)))
        self.assertEqual(describe(rule), "Every 4 hours")

    def test_twice_a_day_runs_at_both_times_and_skips_weekends(self):
        rule = setting("twice", eastern(2026, 11, 1, 12), daily_time=time(14, 0), second_time=time(8, 0), weekdays_only=True)
        self.assertTrue(is_due(rule, None, eastern(2026, 11, 2, 8, 1)))
        morning = eastern(2026, 11, 2, 8, 1).astimezone(UTC)
        self.assertFalse(is_due(rule, morning, eastern(2026, 11, 2, 13, 59)))
        self.assertTrue(is_due(rule, morning, eastern(2026, 11, 2, 14, 1)))
        self.assertEqual(next_run(rule, morning, eastern(2026, 11, 2, 9)), eastern(2026, 11, 2, 14))
        friday = eastern(2026, 11, 6, 14, 1).astimezone(UTC)
        self.assertFalse(is_due(rule, friday, eastern(2026, 11, 7, 15)))
        self.assertEqual(next_run(rule, friday, eastern(2026, 11, 7, 15)), eastern(2026, 11, 9, 8))
        self.assertEqual(describe(rule), "8:00 AM and 2:00 PM Eastern, weekdays")

    def test_next_run_is_shown_in_eastern_time(self):
        rule = setting("interval", self.saved, interval_hours=2)
        self.assertEqual(next_run(rule, None, eastern(2026, 11, 2, 7, 30)), eastern(2026, 11, 2, 9))


def dashboard_config(**values):
    base = hosted_config()
    dash = DashboardSettings(
        admins=("admin@example.com",), trust_easy_auth=True, dev_user="", frame_ancestors=("https://example.sharepoint.com",),
        allowed_hosts=(), csrf_trusted_origins=(),
    )
    return dataclasses.replace(base, tms_mode="sandbox", dashboard=dataclasses.replace(dash, **values))


ADMIN = {"HTTP_X_MS_CLIENT_PRINCIPAL_NAME": "admin@example.com"}
VIEWER = {"HTTP_X_MS_CLIENT_PRINCIPAL_NAME": "viewer@example.com"}


class DashboardTests(TestCase):
    def setUp(self):
        cache.clear()
        patcher = override_settings(APP=dashboard_config())
        patcher.enable()
        self.addCleanup(patcher.disable)
        uploads = mock.patch("dashboard.status.uploads_info", return_value={"total": 3, "waiting": 2, "attention": 1})
        links = mock.patch("dashboard.status.folder_links", return_value={"Uploads": "https://example.sharepoint.com/u"})
        uploads.start(), links.start()
        self.addCleanup(uploads.stop)
        self.addCleanup(links.stop)

    def test_page_needs_a_signed_in_person(self):
        self.assertEqual(self.client.get("/").status_code, 403)
        self.assertEqual(self.client.get("/status").status_code, 403)

    def test_header_is_ignored_until_easy_auth_is_trusted(self):
        with override_settings(APP=dashboard_config(trust_easy_auth=False)):
            self.assertEqual(self.client.get("/", **ADMIN).status_code, 403)

    def test_dev_user_works_only_when_set(self):
        with override_settings(APP=dashboard_config(trust_easy_auth=False, dev_user="dev@example.test")):
            self.assertEqual(self.client.get("/").status_code, 200)

    def test_health_needs_no_sign_in(self):
        self.assertEqual(self.client.get("/healthz").content, b"ok")

    def test_page_shows_the_main_information(self):
        run = start_run("scheduled", "", "sandbox", False)
        finish_run(run, "success", {"fetched": 2, "sent": 1, "moved": 1}, ["held.pdf: needs review"])
        page = self.client.get("/", **ADMIN).content.decode()
        for text in ("SANDBOX", "Waiting in Uploads", "Next scheduled run", "Errors in the last run", "held.pdf: needs review", "Recent runs", "Run now", "administrator"):
            self.assertIn(text, page)

    def test_frame_headers_allow_only_sharepoint(self):
        response = self.client.get("/", **ADMIN)
        self.assertEqual(response["Content-Security-Policy"], "frame-ancestors 'self' https://example.sharepoint.com")
        self.assertNotIn("X-Frame-Options", response)

    def test_admin_can_request_a_run_once(self):
        response = self.client.post("/run-now", **ADMIN)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(RunRequest.objects.get().requested_by, "admin@example.com")
        self.client.post("/run-now", **ADMIN)
        self.assertEqual(RunRequest.objects.count(), 1)

    def test_nobody_else_can_request_a_run_or_change_the_schedule(self):
        self.client.post("/run-now", **VIEWER)
        self.client.post("/schedule", {"mode": "daily", "daily_time": "09:00"}, **VIEWER)
        self.assertEqual(RunRequest.objects.count(), 0)
        self.assertEqual(ScheduleSetting.load().mode, "off")

    def test_no_run_is_requested_while_one_is_running(self):
        start_run("manual", "x", "sandbox", False)
        self.client.post("/run-now", **ADMIN)
        self.assertEqual(RunRequest.objects.count(), 0)

    def test_get_cannot_start_a_run(self):
        self.assertEqual(self.client.get("/run-now", **ADMIN).status_code, 405)

    def test_post_needs_the_csrf_token(self):
        strict = self.client_class(enforce_csrf_checks=True)
        self.assertEqual(strict.post("/run-now", **ADMIN).status_code, 403)
        self.assertEqual(RunRequest.objects.count(), 0)

    def test_twice_a_day_is_saved_and_needs_two_different_times(self):
        self.client.post("/schedule", {"mode": "twice", "daily_time": "08:00", "second_time": "15:30"}, **ADMIN)
        self.client.post("/schedule", {"mode": "twice", "daily_time": "09:00", "second_time": "09:00"}, **ADMIN)
        saved = ScheduleSetting.load()
        self.assertEqual((saved.mode, saved.daily_time, saved.second_time), ("twice", time(8, 0), time(15, 30)))
        self.assertContains(self.client.get("/", **ADMIN), 'name="second_time" value="15:30"')

    def test_schedule_can_be_saved_and_is_validated(self):
        self.client.post("/schedule", {"mode": "daily", "daily_time": "09:30", "weekdays_only": "on"}, **ADMIN)
        saved = ScheduleSetting.load()
        self.assertEqual((saved.mode, saved.daily_time, saved.weekdays_only, saved.updated_by), ("daily", time(9, 30), True, ADMIN["HTTP_X_MS_CLIENT_PRINCIPAL_NAME"]))
        self.client.post("/schedule", {"mode": "interval", "interval_hours": "99", "daily_time": "09:30"}, **ADMIN)
        self.client.post("/schedule", {"mode": "hourly"}, **ADMIN)
        self.client.post("/schedule", {"mode": "daily", "daily_time": "not a time"}, **ADMIN)
        self.assertEqual(ScheduleSetting.load().mode, "daily")

    def test_admin_can_pause_and_resume_writes_and_resuming_needs_a_reason(self):
        from processing.services import writes_paused

        self.client.post("/writes", {"action": "pause"}, **VIEWER)
        self.assertFalse(writes_paused()[0])
        self.client.post("/writes", {"action": "pause", "reason": "audit"}, **ADMIN)
        self.assertTrue(writes_paused()[0])
        self.assertIn("Writes are paused", self.client.get("/", **ADMIN).content.decode())
        self.client.post("/writes", {"action": "resume"}, **ADMIN)
        self.assertTrue(writes_paused()[0])
        self.client.post("/writes", {"action": "resume", "reason": "audit done"}, **ADMIN)
        self.assertFalse(writes_paused()[0])

    def test_run_now_is_refused_before_the_compare_phase(self):
        with override_settings(APP=dataclasses.replace(dashboard_config(), pipeline_phase="shipments")):
            self.assertIn("disabled>Run now", self.client.get("/", **ADMIN).content.decode())
            self.client.post("/run-now", **ADMIN)
        self.assertEqual(RunRequest.objects.count(), 0)

    def ready_match(self):
        from config.samples import make_invoice, sample_config
        from matching.services import evaluate, save_match
        from tms.factory import get_tms_client

        config = sample_config()
        invoice = make_invoice()
        return save_match(invoice, evaluate(invoice, get_tms_client(config), config))

    def test_approval_works_only_in_the_supervised_phase_and_for_the_shown_comparison(self):
        match = self.ready_match()
        self.client.post(f"/approve/{match.pk}", {"fingerprint": match.fingerprint}, **ADMIN)
        match.refresh_from_db()
        self.assertFalse(match.is_approved)
        supervised = dataclasses.replace(dashboard_config(), pipeline_phase="attach", attach_require_approval=True)
        with override_settings(APP=supervised):
            self.assertIn("Waiting for approval", self.client.get("/", **ADMIN).content.decode())
            self.client.post(f"/approve/{match.pk}", {"fingerprint": match.fingerprint}, **VIEWER)
            self.client.post(f"/approve/{match.pk}", {"fingerprint": "stale"}, **ADMIN)
            match.refresh_from_db()
            self.assertFalse(match.is_approved)
            self.client.post(f"/approve/{match.pk}", {"fingerprint": match.fingerprint}, **ADMIN)
        match.refresh_from_db()
        self.assertTrue(match.is_approved)
        self.assertEqual(match.approved_by, ADMIN["HTTP_X_MS_CLIENT_PRINCIPAL_NAME"])


@override_settings(APP=hosted_config())
class RunScheduledTests(TestCase):
    def test_nothing_starts_before_the_compare_phase(self):
        with override_settings(APP=hosted_config(PIPELINE_PHASE="shipments")):
            run, output = self.run_check()
        run.assert_not_called()
        self.assertIn("no pipeline runs are started", output)

    def run_check(self):
        out = io.StringIO()
        with mock.patch("pipeline.management.commands.run_scheduled.call_command") as run:
            call_command("run_scheduled", stdout=out)
        return run, out.getvalue()

    def test_does_nothing_when_nothing_is_due(self):
        run, output = self.run_check()
        run.assert_not_called()
        self.assertIn("Nothing due", output)

    def test_run_now_request_starts_a_manual_run(self):
        RunRequest.objects.create(requested_by="me@example.test")
        run, _ = self.run_check()
        self.assertEqual(run.call_args.kwargs["trigger"], "manual")

    def test_due_schedule_starts_a_scheduled_run(self):
        ScheduleSetting.objects.update_or_create(pk=1, defaults={"mode": "interval", "interval_hours": 1})
        ScheduleSetting.objects.filter(pk=1).update(updated_at=dj_timezone.now() - timedelta(hours=2))
        run, _ = self.run_check()
        self.assertEqual(run.call_args.kwargs["trigger"], "scheduled")

    def test_a_started_run_takes_the_request_so_one_click_is_one_run(self):
        RunRequest.objects.create(requested_by="me@example.test")
        RunRequest.objects.create(requested_by="me@example.test")
        run = start_run("scheduled", "", "sandbox", False)
        claim_requests(run)
        run.refresh_from_db()
        self.assertEqual((run.trigger, run.triggered_by), ("manual", "me@example.test"))
        self.assertFalse(RunRequest.objects.filter(consumed_at__isnull=True).exists())

    def test_request_stays_waiting_if_a_run_is_already_active(self):
        from pipeline.services import AlreadyRunning

        RunRequest.objects.create(requested_by="me@example.test")
        start_run("scheduled", "", "sandbox", False)
        with self.assertRaises(AlreadyRunning):
            start_run("manual", "", "sandbox", False)
        self.assertTrue(RunRequest.objects.filter(consumed_at__isnull=True).exists())
        self.assertEqual(PipelineRun.objects.count(), 1)
