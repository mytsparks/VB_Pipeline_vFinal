import getpass
from collections import Counter

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from config import phase
from config.ui import Prompter
from extraction.services import current_invoices
from intake.models import ProcessingRun
from matching.management.commands.match import tms_banner
from matching.models import MatchResult
from matching.render import render_match
from matching.services import approve, override
from processing.services import ProcessAborted, WritesPaused, budget_for_run, process_match, writes_paused, written_for
from tms.base import RequestCapReached, TmsError, WritesNotAllowed
from tms.factory import get_tms_client


def operator() -> str:
    try:
        return f"cli:{getpass.getuser()}"
    except Exception:
        return "cli:unknown"


class Command(BaseCommand):
    help = "Send invoices marked ready to the TMS. This is the only command that writes to a TMS."
    stealth_options = ("client",)

    def add_arguments(self, parser):
        parser.add_argument("--file", help="Only process invoices from files whose name contains this text.")
        parser.add_argument("--dry-run", action="store_true", help="Show every write that would be made without making any.")
        parser.add_argument("--yes", action="store_true", help="Process ready invoices without asking for each one. Held invoices are never processed this way. Refused when ATTACH_REQUIRE_APPROVAL is true.")
        parser.add_argument("--no-input", action="store_true", help="Never ask questions. When approval is required, only invoices already approved on the dashboard are sent.")

    def handle(self, *args, **options):
        config = settings.APP
        dry_run = options["dry_run"]
        phase.require(config, "compare" if dry_run else "attach", "Sending invoices to the TMS")
        supervised = phase.needs_approval(config)
        if supervised and options["yes"]:
            raise CommandError("ATTACH_REQUIRE_APPROVAL is true, so a person approves each invoice and --yes is refused.")
        client = options.get("client")
        try:
            if client is None:
                client = get_tms_client(config)
                description = client.check()
            else:
                description = "using the run's connection"
        except (ValueError, TmsError) as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(f"[{tms_banner(client)}] {description}. Phase {phase.describe(config)}. " + ("DRY RUN, nothing will be written." if dry_run else "Writes are enabled."))
        paused, why = writes_paused()
        if paused and not dry_run:
            self.stdout.write(self.style.WARNING(f"{why} Nothing was sent. Resume with python manage.py pause_writes --off."))
            return

        matches = MatchResult.objects.filter(invoice__in=current_invoices()).select_related("invoice__document", "shipment")
        if options["file"]:
            matches = matches.filter(invoice__document__file_name__icontains=options["file"])
        matches = [m for m in matches.order_by("invoice_id") if not written_for(m, client.mode)]
        if not matches:
            self.stdout.write("No matched invoices waiting to be sent. Run match first.")
            return

        prompter = Prompter(self.stdout.write, interactive=False if options["no_input"] else None)
        ready = [m for m in matches if m.can_process]
        held = [m for m in matches if not m.can_process]
        self.stdout.write(f"{len(ready)} invoice(s) ready, {len(held)} held for review.")
        if ready and not dry_run and not options["yes"] and not prompter.interactive and not supervised:
            raise CommandError("Not running interactively. Add --yes to process ready invoices without prompts, or --dry-run to preview.")

        run = ProcessingRun.objects.create(command="process", dry_run=dry_run, documents_seen=len(matches))
        budget = budget_for_run(config, client.mode)
        start_budget = budget.remaining
        if not dry_run:
            self.stdout.write(f"Write budget for this run is {budget.remaining} (per run {config.tms_max_writes_per_run}, per day {config.tms_max_writes_per_day}).")
        tally = Counter()
        try:
            self.process_ready(ready, client, budget, dry_run, run, prompter, options["yes"], supervised, config, tally)
            if held:
                self.handle_held(held, client, budget, dry_run, run, prompter, config, tally)
        except WritesPaused as exc:
            self.stdout.write(self.style.WARNING(f"Stopped. {exc}"))
        except (RequestCapReached, WritesNotAllowed) as exc:
            self.stdout.write(self.style.WARNING(f"Stopped. {exc}"))
        except ProcessAborted as exc:
            raise CommandError(f"Run stopped. {exc}") from exc
        finally:
            run.finished_at = timezone.now()
            run.documents_sent = tally["processed"] + tally["discrepancy"]
            run.save()

        self.summary(tally, dry_run, start_budget - budget.remaining, start_budget)

    def process_ready(self, ready, client, budget, dry_run, run, prompter, auto_yes, supervised, config, tally):
        approve_all = auto_yes
        for index, match in enumerate(ready, start=1):
            self.stdout.write("-" * 78)
            if supervised and match.is_approved:
                self.stdout.write(f"Invoice {match.invoice.invoice_number}: approved by {match.approved_by}.")
                self.run_one(match, client, budget, dry_run, run, config, tally)
                continue
            render_match(self.stdout.write, self.style, match.invoice, match, show_comparison=not approve_all)
            if not dry_run and not approve_all:
                if not prompter.interactive:
                    tally["needs_approval"] += 1
                    self.stdout.write("  Waiting for approval on the dashboard.")
                    continue
                choices = {"y": "yes", "n": "no", "q": "quit"} if supervised else {"y": "yes", "n": "no", "a": "yes to all remaining", "q": "quit"}
                answer = prompter.ask(f"[{index}/{len(ready)}] Send this invoice to the TMS?", choices, default="n")
                if answer == "q":
                    tally["declined"] += len(ready) - index + 1
                    self.stdout.write("Stopped by user.")
                    return
                if answer == "n":
                    tally["declined"] += 1
                    continue
                approve(match, operator())
                approve_all = answer == "a"
            self.run_one(match, client, budget, dry_run, run, config, tally)

    def handle_held(self, held, client, budget, dry_run, run, prompter, config, tally):
        self.stdout.write("=" * 78)
        self.stdout.write(f"{len(held)} invoice(s) are held for review and will not be sent unless a person approves them.")
        if dry_run or not prompter.interactive:
            for match in held:
                names = ", ".join(flag.flag_type.name for flag in match.flags.select_related("flag_type")) or "no shipment"
                self.stdout.write(f"  {match.invoice.invoice_number or '(no number)'} [{match.invoice.document.file_name}]: {names}")
            tally["held"] += len(held)
            return
        if prompter.ask("Walk through the held invoices now?", {"y": "yes", "n": "no"}, default="n") != "y":
            tally["held"] += len(held)
            return
        for index, match in enumerate(held, start=1):
            self.stdout.write("-" * 78)
            render_match(self.stdout.write, self.style, match.invoice, match)
            if match.shipment is None:
                self.stdout.write("  No shipment was matched, so it cannot be sent. Run match again and confirm a shipment.")
                tally["held"] += 1
                continue
            answer = prompter.ask(f"[{index}/{len(held)}] Override the flags and send anyway?", {"o": "override and send", "s": "skip", "q": "quit"}, default="s")
            if answer == "q":
                tally["held"] += len(held) - index + 1
                return
            if answer == "s":
                tally["held"] += 1
                continue
            note = prompter.ask_text("Why is it safe to send? A note is required")
            if not note:
                tally["held"] += 1
                continue
            override(match, note, by=operator())
            tally["overridden"] += 1
            self.run_one(match, client, budget, dry_run, run, config, tally)

    def run_one(self, match, client, budget, dry_run, run, config, tally):
        result = process_match(match, client, budget, config, dry_run=dry_run, processing_run=run)
        tally[result.status] += 1
        style = {"processed": self.style.SUCCESS, "dry_run": self.style.SUCCESS, "already_done": str, "discrepancy": self.style.WARNING,
                 "needs_approval": str, "changed": self.style.WARNING}.get(result.status, self.style.ERROR)
        self.stdout.write(style(f"  Result: {result.status.replace('_', ' ')}"))
        for message in result.messages:
            self.stdout.write(f"    {message}")

    def summary(self, tally, dry_run, used, budget):
        self.stdout.write("=" * 78)
        if dry_run:
            self.stdout.write(f"Dry run. {tally['dry_run']} invoice(s) would be written.")
        else:
            self.stdout.write(f"Done. {tally['processed']} invoice(s) processed.")
        parts = [
            ("with read back discrepancies", tally["discrepancy"]), ("failed", tally["failed"]), ("already written earlier", tally["already_done"]),
            ("changed since matching and not sent", tally["changed"]), ("waiting for approval", tally["needs_approval"]),
            ("declined by you", tally["declined"]), ("approved despite flags", tally["overridden"]), ("held for review", tally["held"]),
            ("stopped at the write cap", tally["stopped"]),
        ]
        for label, number in parts:
            if number:
                self.stdout.write(f"  {number} {label}")
        if not dry_run:
            self.stdout.write(f"  {used} write(s) used of {budget} available for this run.")
        if tally["failed"]:
            self.stdout.write("Failed invoices were recorded with the TMS error. Fix the cause and run process again, since finished writes are not repeated.")
