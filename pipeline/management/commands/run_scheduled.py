from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.utils import timezone

from config import phase
from pipeline.models import ScheduleSetting
from pipeline.schedule import is_due
from pipeline.services import last_scheduled_start, pending_requests


class Command(BaseCommand):
    help = (
        "Meant to be started every minute by a scheduled job. Starts run_hosted when the Run now button was pressed "
        "or the saved schedule is due, and otherwise exits straight away."
    )

    def handle(self, *args, **options):
        if not phase.at_least(settings.APP, "fetch"):
            self.stdout.write(f"Phase {phase.describe(settings.APP)}, so no pipeline runs are started.")
            return
        requested = pending_requests().exists()
        due = is_due(ScheduleSetting.load(), last_scheduled_start(), timezone.now())
        if not requested and not due:
            self.stdout.write("Nothing due.")
            return
        call_command("run_hosted", trigger="manual" if requested else "scheduled", stdout=self.stdout)
