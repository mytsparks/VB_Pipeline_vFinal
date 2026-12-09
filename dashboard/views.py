from datetime import datetime

from django.conf import settings
from django.http import HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from config import phase
from dashboard import connections
from dashboard.auth import current_user, is_admin
from dashboard.status import approvals, schedule_form_values, snapshot
from matching.models import MatchResult
from matching.services import approve
from pipeline.models import RunRequest, ScheduleSetting
from processing.services import set_paused, written_for

MESSAGES = {
    "requested": ("ok", "Run requested. It should start within about a minute."),
    "busy": ("warn", "A run is already running or waiting to start, so nothing new was requested."),
    "saved": ("ok", "Schedule saved."),
    "invalid": ("warn", "The schedule was not saved. Check the values and try again."),
    "denied": ("warn", "Only an administrator can do that."),
    "phase": ("warn", "The current pipeline phase does not allow that."),
    "paused": ("ok", "Writes are paused. Nothing will be sent to the TMS until they are resumed."),
    "resumed": ("ok", "Writes are allowed again. The pipeline phase still applies."),
    "reason": ("warn", "Give a reason when resuming writes."),
    "approved": ("ok", "Invoice approved. It will be sent in the next run."),
    "stale": ("warn", "That invoice changed or was already sent, so it was not approved. Check it again."),
}


def deny(request):
    return HttpResponse("Sign in is required to use this page.", status=403, content_type="text/plain")


def back(code: str):
    return HttpResponseRedirect(reverse("dashboard:index") + f"?msg={code}")


@require_GET
def health(request):
    return HttpResponse("ok", content_type="text/plain")


def page_context(user: str, **extra) -> dict:
    config = settings.APP
    status = snapshot()
    return {
        "user": user, "admin": is_admin(user), "status": status, "tms_mode": status["tms_mode"],
        "schedule": schedule_form_values(), "approvals": approvals(config) if phase.needs_approval(config) else [], **extra,
    }


@require_GET
def index(request):
    user = current_user(request)
    if not user:
        return deny(request)
    level, text = MESSAGES.get(request.GET.get("msg", ""), ("", ""))
    return render(request, "dashboard/index.html", page_context(user, message=text, message_level=level))


@require_GET
def status_fragment(request):
    user = current_user(request)
    if not user:
        return deny(request)
    return render(request, "dashboard/_status.html", {"status": snapshot(), "admin": is_admin(user)})


@require_POST
def run_now(request):
    user = current_user(request)
    if not user:
        return deny(request)
    if not is_admin(user):
        return back("denied")
    if not phase.at_least(settings.APP, "fetch"):
        return back("phase")
    status = snapshot(with_sharepoint=False)
    if status["busy"]:
        return back("busy")
    RunRequest.objects.create(requested_by=user)
    return back("requested")


@require_POST
def save_schedule(request):
    user = current_user(request)
    if not user:
        return deny(request)
    if not is_admin(user):
        return back("denied")
    mode = request.POST.get("mode", "")
    try:
        hours = int(request.POST.get("interval_hours", "") or 0)
        daily_time = datetime.strptime(request.POST.get("daily_time", "") or "08:00", "%H:%M").time()
        second_time = datetime.strptime(request.POST.get("second_time", "") or "14:00", "%H:%M").time()
    except ValueError:
        return back("invalid")
    if mode not in ScheduleSetting.Mode.values or (mode == ScheduleSetting.Mode.INTERVAL and not 1 <= hours <= 24):
        return back("invalid")
    if mode == ScheduleSetting.Mode.TWICE and daily_time == second_time:
        return back("invalid")
    setting = ScheduleSetting.load()
    setting.mode = mode
    if 1 <= hours <= 24:
        setting.interval_hours = hours
    setting.daily_time = daily_time
    setting.second_time = second_time
    setting.weekdays_only = request.POST.get("weekdays_only") == "on"
    setting.updated_by = user
    setting.save()
    return back("saved")


@require_POST
def writes(request):
    """The kill switch. Pausing needs no reason, resuming does."""
    user = current_user(request)
    if not user:
        return deny(request)
    if not is_admin(user):
        return back("denied")
    reason = request.POST.get("reason", "").strip()
    if request.POST.get("action") == "pause":
        set_paused(True, user, reason)
        return back("paused")
    if not reason:
        return back("reason")
    set_paused(False, user, reason)
    return back("resumed")


@require_POST
def approve_invoice(request, match_id: int):
    """Approve one ready invoice when ATTACH_REQUIRE_APPROVAL is true. The approval is tied to the comparison shown on the page."""
    user = current_user(request)
    if not user:
        return deny(request)
    if not is_admin(user):
        return back("denied")
    config = settings.APP
    if not phase.needs_approval(config):
        return back("phase")
    match = MatchResult.objects.filter(pk=match_id, outcome=MatchResult.Outcome.READY).select_related("shipment", "invoice__document").first()
    if match is None or match.fingerprint != request.POST.get("fingerprint", "") or written_for(match, config.tms_mode):
        return back("stale")
    approve(match, user)
    return back("approved")


@require_POST
def connection_check(request):
    if not current_user(request):
        return deny(request)
    results = connections.check_all(settings.APP)
    results["checked_at"] = timezone.now().isoformat()
    return JsonResponse(results)
