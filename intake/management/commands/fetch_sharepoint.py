from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from config import phase
from intake.sharepoint_fetch import fetch_uploads
from sharepoint.factory import get_sharepoint_client
from sharepoint.guard import GuardError, SharePointError


class Command(BaseCommand):
    help = "Download new invoice files from the SharePoint Uploads folder and register them. Nothing is moved or deleted."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="List the files that would be fetched without downloading them.")
        parser.add_argument("--check", action="store_true", help="Only test the connection with one read request.")

    def handle(self, *args, **options):
        config = settings.APP
        try:
            client = get_sharepoint_client(config)
        except GuardError as exc:
            raise CommandError(str(exc)) from exc
        if client is None:
            raise CommandError("SharePoint is not configured. Missing " + ", ".join(config.sharepoint.missing()) + ".")
        try:
            if options["check"]:
                self.stdout.write(client.check())
                return
            if not options["dry_run"]:
                phase.require(config, "fetch", "Downloading invoices from SharePoint")
            self.stdout.write(f"Reading the '{config.sharepoint.uploads_folder}' folder.")
            summary = fetch_uploads(client, config, dry_run=options["dry_run"], write=self.stdout.write)
        except SharePointError as exc:
            raise CommandError(str(exc)) from exc
        verb = "would be added" if options["dry_run"] else "added"
        self.stdout.write(
            f"Fetch: {summary.added} {verb}, {summary.already_known} already known, "
            f"{summary.duplicates} duplicate, {len(summary.skipped)} skipped."
        )
        for item in summary.skipped:
            self.stdout.write(f"  needs attention: {item.name} ({item.reason})")
        if summary.stopped_reason:
            self.stdout.write(self.style.WARNING(summary.stopped_reason))
