from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from pipeline.schedule import EASTERN
from reporting.services import efficiency_snapshot, summary_csv, summary_rows


def eastern_date(text: str) -> datetime:
    try:
        return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=EASTERN)
    except ValueError as exc:
        raise CommandError(f"{text} is not a date in the form YYYY-MM-DD.") from exc


class Command(BaseCommand):
    help = (
        "Read only. Print how well the pipeline is doing, namely invoices that passed, were held or were uploaded, "
        "confirmed uploads, review reasons, time to upload and Claude cost. Dates are Eastern."
    )

    def add_arguments(self, parser):
        parser.add_argument("--since", help="First day to include, YYYY-MM-DD.")
        parser.add_argument("--until", help="Last day to include, YYYY-MM-DD.")
        parser.add_argument("--days", type=int, help="The last N days including today. Cannot be used with --since.")
        parser.add_argument("--mode", help="TMS mode to count uploads for. Defaults to TMS_MODE.")
        parser.add_argument("--manual-minutes", help="Manual minutes per invoice for the time saved estimate. Defaults to MANUAL_MINUTES_PER_INVOICE.")
        parser.add_argument("--csv", help="Also save the figures to this CSV file.")

    def handle(self, *args, **options):
        config = settings.APP
        if options["days"] is not None and options["since"]:
            raise CommandError("Use --days or --since, not both.")
        since = eastern_date(options["since"]) if options["since"] else None
        until = eastern_date(options["until"]) + timedelta(days=1) if options["until"] else None
        if options["days"] is not None:
            if options["days"] < 1:
                raise CommandError("--days must be 1 or more.")
            today = datetime.now(EASTERN).replace(hour=0, minute=0, second=0, microsecond=0)
            since = today - timedelta(days=options["days"] - 1)
        try:
            minutes = Decimal(options["manual_minutes"]) if options["manual_minutes"] else config.manual_minutes_per_invoice
            if minutes < 0:
                raise InvalidOperation
        except InvalidOperation as exc:
            raise CommandError("--manual-minutes must be zero or a positive number.") from exc

        snapshot = efficiency_snapshot(options["mode"] or config.tms_mode, since, until)
        rows = summary_rows(snapshot, minutes)
        width = max(len(name) for name, _, _ in rows)
        self.stdout.write("Invoice automation efficiency")
        for name, value, note in rows:
            self.stdout.write(f"  {name:<{width}}  {value:>12}  {note}".rstrip())
        if snapshot.review_reasons:
            self.stdout.write("  An invoice can be held for more than one reason, so the review reason shares can add up to more than 100%.")
        if options["csv"]:
            with open(options["csv"], "wb") as handle:
                handle.write(summary_csv(snapshot, minutes))
            self.stdout.write(f"Saved {options['csv']}.")
