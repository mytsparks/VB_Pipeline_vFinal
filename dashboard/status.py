"""Everything the dashboard shows, collected into plain values so the template stays simple.

The file counts come from SharePoint and are cached for a minute. Everything else comes from the database.
Nothing here includes keys, tokens or invoice text.
"""
from datetime import datetime, timedelta
from decimal import Decimal

from django.conf import settings
from django.core.cache import cache
from django.db.models import Sum
from django.utils import timezone

from config import phase
from extraction.models import ExtractionRun
from extraction.services import current_invoices
from intake.models import Document
from intake.services import MEDIA_TYPES
from pipeline.models import PipelineRun, ScheduleSetting
from pipeline.schedule import EASTERN, describe, next_run
from matching.models import MatchResult
from pipeline.services import STALE_AFTER, last_scheduled_start, pending_requests
from processing.models import WriteControl
from processing.services import writes_today, written_for
from reporting.services import efficiency_snapshot
from sharepoint.factory import get_sharepoint_client
from sharepoint.guard import SharePointError

UPLOADS_CACHE_SECONDS = 60
LINKS_CACHE_SECONDS = 600
RECENT_RUNS = 10
MODE_LABELS = {"sandbox": "SANDBOX", "mock": "SIMULATED", "production": "PRODUCTION"}
APPROVAL_LIMIT = 50


def when(value: datetime | None) -> str:
    if value is None:
        return ""
    local = value.astimezone(EASTERN)
    return f"{local.strftime('%b')} {local.day}, {local.strftime('%I:%M %p').lstrip('0')} ET"


def how_long(start: datetime, end: datetime | None) -> str:
    if end is None:
        return ""
    seconds = int((end - start).total_seconds())
    return f"{seconds // 60} min {seconds % 60} s" if seconds >= 60 else f"{seconds} s"


def uploads_info() -> dict | None:
    """Files in the Uploads folder. None when SharePoint is not configured."""
    config = settings.APP

    def read() -> dict:
        try:
            client = get_sharepoint_client(config)
            if client is None:
                return {"unavailable": "SharePoint is not configured."}
            files = [f for f in client.list_files(config.sharepoint.uploads_folder) if f.is_file]
        except SharePointError as exc:
            return {"unavailable": str(exc)[:200]}
        known = set(Document.objects.exclude(sp_item_id="").values_list("sp_item_id", flat=True))
        supported = [f for f in files if "." + f.name.rsplit(".", 1)[-1].lower() in MEDIA_TYPES]
        new = [f for f in supported if f.item_id not in known]
        return {"total": len(files), "waiting": len(new), "attention": len(files) - len(new)}

    result = cache.get("uploads_info")
    if result is None:
        result = read()
        cache.set("uploads_info", result, 15 if "unavailable" in result else UPLOADS_CACHE_SECONDS)
    return result


def folder_links() -> dict:
    config = settings.APP

    def read() -> dict:
        try:
            client = get_sharepoint_client(config)
            if client is None:
                return {}
            sp = config.sharepoint
            return {name: client.folder_web_url(name) for name in (sp.uploads_folder, sp.processed_folder, sp.reports_folder)}
        except SharePointError:
            return {}

    links = cache.get("folder_links")
    if links is None:
        links = read()
        cache.set("folder_links", links, LINKS_CACHE_SECONDS if links else 15)
    return links


def run_row(run: PipelineRun) -> dict:
    return {
        "id": run.pk,
        "trigger": run.get_trigger_display(),
        "by": run.triggered_by,
        "status": run.get_status_display(),
        "status_key": run.status,
        "started": when(run.started_at),
        "duration": how_long(run.started_at, run.finished_at),
        "counts": run.counts,
        "errors": run.errors,
        "dry_run": run.dry_run,
        "all_report": run.all_invoices_report_url,
        "review_report": run.manual_review_report_url,
    }


def snapshot(now: datetime | None = None, with_sharepoint: bool = True) -> dict:
    now = now or timezone.now()
    config = settings.APP
    setting = ScheduleSetting.load()
    running = PipelineRun.objects.filter(status=PipelineRun.Status.RUNNING).first()
    waiting_request = pending_requests().first()
    stuck = running is not None and running.started_at < now - STALE_AFTER

    if running and not stuck:
        state = {"key": "running", "text": f"Running since {when(running.started_at)}", "by": running.triggered_by or running.get_trigger_display()}
    elif waiting_request:
        state = {"key": "requested", "text": f"Run requested by {waiting_request.requested_by}, starting within about a minute.", "by": ""}
    else:
        state = {"key": "idle", "text": "Nothing is running.", "by": ""}

    finished = list(PipelineRun.objects.exclude(status=PipelineRun.Status.RUNNING)[:RECENT_RUNS])
    last = run_row(finished[0]) if finished else None
    following = None if state["key"] == "running" else next_run(setting, last_scheduled_start(), now)
    midnight = now.astimezone(EASTERN).replace(hour=0, minute=0, second=0, microsecond=0)
    spend = ExtractionRun.objects.filter(created_at__gte=midnight).aggregate(total=Sum("estimated_cost_usd"))["total"] or Decimal("0")
    today = efficiency_snapshot(config.tms_mode, since=midnight)

    return {
        "tms_mode": MODE_LABELS.get(config.tms_mode, config.tms_mode.upper()),
        "phase": phase.describe(config),
        "run_allowed": phase.at_least(config, "fetch"),
        "writes": write_state(config),
        "state": state,
        "stuck": stuck,
        "uploads": uploads_info() if with_sharepoint else None,
        "last": last,
        "recent": [run_row(r) for r in finished],
        "schedule_text": describe(setting),
        "next_run": when(following) if following else ("Not scheduled" if setting.mode == ScheduleSetting.Mode.OFF else ""),
        "spend_today": f"${spend:.2f}",
        "spend_cap": f"${config.run_cost_cap_usd}",
        "today": {
            "measured": today.total, "passed": today.clean_matches, "held": today.needs_review,
            "confirmed": today.uploads_confirmed, "unconfirmed": today.uploads_unconfirmed + today.uploads_failed,
        },
        "links": folder_links() if with_sharepoint else {},
        "busy": state["key"] in ("running", "requested"),
        "as_of": when(now),
    }


def schedule_form_values() -> dict:
    setting = ScheduleSetting.load()
    return {
        "mode": setting.mode,
        "modes": ScheduleSetting.Mode.choices,
        "interval_hours": setting.interval_hours,
        "daily_time": setting.daily_time.strftime("%H:%M"),
        "second_time": setting.second_time.strftime("%H:%M"),
        "weekdays_only": setting.weekdays_only,
        "updated": f"Last saved {when(setting.updated_at)}" + (f" by {setting.updated_by}" if setting.updated_by else ""),
    }


def write_state(config) -> dict:
    """Phase, kill switch and today's write count, for the controls panel."""
    control = WriteControl.load()
    return {
        "allowed_by_phase": phase.writes_allowed(config),
        "supervised": phase.needs_approval(config),
        "paused": control.paused,
        "reason": control.reason,
        "changed": f"{when(control.changed_at)} by {control.changed_by}" if control.changed_at else "",
        "today": writes_today(config.tms_mode),
        "per_day": config.tms_max_writes_per_day,
        "per_run": config.tms_max_writes_per_run,
    }


def approvals(config) -> list[dict]:
    """Ready invoices not yet written, for approval when ATTACH_REQUIRE_APPROVAL is true."""
    rows = []
    matches = (
        MatchResult.objects.filter(outcome=MatchResult.Outcome.READY, invoice__in=current_invoices())
        .select_related("invoice__document", "shipment").order_by("invoice_id")
    )
    for match in matches:
        if written_for(match, config.tms_mode):
            continue
        invoice = match.invoice
        rows.append({
            "id": match.pk, "fingerprint": match.fingerprint, "file": invoice.document.file_name, "number": invoice.invoice_number, "carrier": invoice.carrier_name,
            "shipment": match.shipment.shipment_id if match.shipment else "", "total": invoice.total_amount, "currency": invoice.currency,
            "rows": match.comparison, "notes": match.notes, "approved": match.is_approved, "approved_by": match.approved_by,
            "approved_at": when(match.approved_at),
        })
        if len(rows) >= APPROVAL_LIMIT:
            break
    return rows
