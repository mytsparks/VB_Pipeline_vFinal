"""Phase 0. Test every outside connection without doing any pipeline work.

Claude is checked by asking the API about the configured model, which needs a valid key and costs nothing. Turvo is
checked by signing in and making one read. SharePoint is checked with one read request. Nothing is written anywhere.
"""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from config import phase
from dashboard.connections import check_claude, check_turvo
from sharepoint.factory import get_sharepoint_client


def check_sharepoint(config) -> str:
    client = get_sharepoint_client(config)
    if client is None:
        raise RuntimeError("SharePoint is not configured. Missing " + ", ".join(config.sharepoint.missing()) + ".")
    return client.check()


class Command(BaseCommand):
    help = "Test the Claude API, the TMS and SharePoint, one read each. Allowed in every phase."

    def handle(self, *args, **options):
        config = settings.APP
        self.stdout.write(f"Phase {phase.describe(config)}. TMS mode {config.tms_mode}.")
        failed = 0
        for name, check in (("Claude API", check_claude), ("TMS", check_turvo), ("SharePoint", check_sharepoint)):
            try:
                self.stdout.write(self.style.SUCCESS(f"  ok    {name}: {check(config)}"))
            except Exception as exc:  # each check reports on its own, then the command fails at the end
                failed += 1
                self.stdout.write(self.style.ERROR(f"  fail  {name}: {str(exc)[:300]}"))
        if failed:
            raise CommandError(f"{failed} connection check(s) failed.")
        self.stdout.write("All connections work. Nothing was written.")
