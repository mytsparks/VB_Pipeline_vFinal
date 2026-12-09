"""When scheduled runs happen. Pure date logic so it can be tested without a database or a clock.

All times shown to people are Eastern. A schedule never runs for a time before it was saved, so turning it on
does not trigger a burst of catch-up runs.
"""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from pipeline.models import ScheduleSetting

EASTERN = ZoneInfo("America/New_York")


def _slot_on(day, time, tz):
    return datetime.combine(day, time, tzinfo=tz)


def _eligible(day, weekdays_only: bool) -> bool:
    return not weekdays_only or day.weekday() < 5


CLOCK_MODES = (ScheduleSetting.Mode.DAILY, ScheduleSetting.Mode.TWICE)


def run_times(setting: ScheduleSetting) -> list:
    """The times of day a once or twice a day schedule runs at, earliest first."""
    if setting.mode == ScheduleSetting.Mode.TWICE:
        return sorted([setting.daily_time, setting.second_time])
    return [setting.daily_time]


def latest_daily_slot(setting: ScheduleSetting, now: datetime) -> datetime | None:
    """The most recent run time that has already passed."""
    local = now.astimezone(EASTERN)
    day = local.date()
    for _ in range(8):
        for time in reversed(run_times(setting)):
            slot = _slot_on(day, time, EASTERN)
            if slot <= local and _eligible(day, setting.weekdays_only):
                return slot
        day -= timedelta(days=1)
    return None


def next_daily_slot(setting: ScheduleSetting, now: datetime) -> datetime:
    local = now.astimezone(EASTERN)
    day = local.date()
    for _ in range(9):
        for time in run_times(setting):
            slot = _slot_on(day, time, EASTERN)
            if slot > local and _eligible(day, setting.weekdays_only):
                return slot
        day += timedelta(days=1)
    raise ValueError("No eligible day found.")


def interval_anchor(setting: ScheduleSetting, last_scheduled_start: datetime | None) -> datetime:
    return max(setting.updated_at, last_scheduled_start) if last_scheduled_start else setting.updated_at


def is_due(setting: ScheduleSetting, last_scheduled_start: datetime | None, now: datetime) -> bool:
    if setting.mode == ScheduleSetting.Mode.INTERVAL:
        return now >= interval_anchor(setting, last_scheduled_start) + timedelta(hours=setting.interval_hours)
    if setting.mode in CLOCK_MODES:
        slot = latest_daily_slot(setting, now)
        if slot is None or slot < setting.updated_at:
            return False
        return last_scheduled_start is None or last_scheduled_start < slot
    return False


def next_run(setting: ScheduleSetting, last_scheduled_start: datetime | None, now: datetime) -> datetime | None:
    """When the next scheduled run should start, in Eastern time, or None when the schedule is off."""
    if setting.mode == ScheduleSetting.Mode.INTERVAL:
        due = interval_anchor(setting, last_scheduled_start) + timedelta(hours=setting.interval_hours)
        return max(due, now).astimezone(EASTERN)
    if setting.mode in CLOCK_MODES:
        if is_due(setting, last_scheduled_start, now):
            return now.astimezone(EASTERN)
        return next_daily_slot(setting, now)
    return None


def describe(setting: ScheduleSetting) -> str:
    if setting.mode == ScheduleSetting.Mode.INTERVAL:
        hours = setting.interval_hours
        return f"Every {hours} hour{'s' if hours != 1 else ''}"
    if setting.mode in CLOCK_MODES:
        days = "weekdays" if setting.weekdays_only else "every day"
        times = " and ".join(time.strftime("%I:%M %p").lstrip("0") for time in run_times(setting))
        return f"{times} Eastern, {days}"
    return "Off"
