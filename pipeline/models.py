import datetime

from django.db import models


class PipelineRun(models.Model):
    """One hosted run of the whole pipeline. The dashboard reads this table, and it doubles as the run lock."""

    class Status(models.TextChoices):
        RUNNING = "running", "Running"
        SUCCESS = "success", "Finished"
        FAILED = "failed", "Failed"
        CRASHED = "crashed", "Stopped without finishing"

    class Trigger(models.TextChoices):
        SCHEDULED = "scheduled", "Scheduled"
        MANUAL = "manual", "Manual"

    trigger = models.CharField(max_length=20, choices=Trigger.choices, default=Trigger.MANUAL)
    triggered_by = models.CharField(max_length=200, blank=True)
    tms_mode = models.CharField(max_length=20, blank=True)
    phase = models.CharField(max_length=30, blank=True, help_text="PIPELINE_PHASE when the run started.")
    dry_run = models.BooleanField(default=False)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.RUNNING)
    started_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    counts = models.JSONField(default=dict, blank=True)
    errors = models.JSONField(default=list, blank=True, help_text="Short plain messages. Never tokens or invoice text.")
    all_invoices_report_url = models.CharField(max_length=1000, blank=True)
    manual_review_report_url = models.CharField(max_length=1000, blank=True)

    class Meta:
        ordering = ["-id"]
        constraints = [
            # The database allows only one running row, so two overlapping runs cannot both start.
            models.UniqueConstraint(fields=["status"], condition=models.Q(status="running"), name="one_running_pipeline_run"),
        ]

    def __str__(self):
        return f"{self.trigger} run #{self.pk} ({self.status})"


class ScheduleSetting(models.Model):
    """The one row that says when scheduled runs happen. Times are in Eastern time. Edited from the dashboard."""

    class Mode(models.TextChoices):
        OFF = "off", "Off"
        INTERVAL = "interval", "Every few hours"
        DAILY = "daily", "Once a day"
        TWICE = "twice", "Twice a day"

    mode = models.CharField(max_length=20, choices=Mode.choices, default=Mode.OFF)
    interval_hours = models.PositiveSmallIntegerField(default=4)
    daily_time = models.TimeField(default=datetime.time(8, 0), help_text="Eastern time.")
    second_time = models.TimeField(default=datetime.time(14, 0), help_text="Eastern time. Used only for twice a day.")
    weekdays_only = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.CharField(max_length=200, blank=True)

    @classmethod
    def load(cls) -> "ScheduleSetting":
        setting, _ = cls.objects.get_or_create(pk=1)
        return setting


class RunRequest(models.Model):
    """Left by the Run now button. The next check picks it up and starts a run."""

    requested_by = models.CharField(max_length=200)
    requested_at = models.DateTimeField(auto_now_add=True)
    consumed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["id"]
