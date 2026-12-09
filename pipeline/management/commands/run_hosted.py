from pathlib import Path

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Count, Q

from config import phase
from extraction.management.commands.extract import run_extraction
from intake.models import Document
from intake.sharepoint_fetch import FetchSummary, fetch_uploads
from matching.models import MatchResult
from pipeline.models import PipelineRun
from pipeline.reports import build_reports
from pipeline.services import AlreadyRunning, MoveSummary, claim_requests, finish_run, move_finished, start_run
from sharepoint.factory import get_sharepoint_client
from sharepoint.guard import GuardError, SharePointError
from tms.base import TmsError
from tms.factory import get_tms_client

MAX_FAILED_ATTEMPTS = 3


class Command(BaseCommand):
    help = (
        "The unattended run. Fetch from SharePoint Uploads, extract, match (and re-check held invoices), send ready invoices "
        "to the TMS, move finished files to Processed and save two reports to Reports. It stops after the stage that "
        "PIPELINE_PHASE allows (3 fetch, 4 extract, 5 compare, 6 attach). Only one run can be active at a time."
    )

    def add_arguments(self, parser):
        parser.add_argument("--trigger", choices=[c for c, _ in PipelineRun.Trigger.choices], default="manual")
        parser.add_argument("--triggered-by", default="", help="Who or what started the run, for the run log.")
        parser.add_argument("--dry-run", action="store_true", help="No Claude calls, no TMS writes and no moves. Reports are still saved.")

    def handle(self, *args, **options):
        config = settings.APP
        dry_run = options["dry_run"]
        phase.require(config, "fetch", "The hosted run")
        extracting = phase.at_least(config, "extract")
        comparing = phase.at_least(config, "compare")
        writing = phase.writes_allowed(config) and not dry_run
        try:
            sharepoint = get_sharepoint_client(config)
            # Turvo is only needed from the compare step on.
            tms = get_tms_client(config) if comparing else None
        except (GuardError, ValueError) as exc:
            raise CommandError(str(exc)) from exc
        if sharepoint is None:
            raise CommandError("SharePoint is not configured. Missing " + ", ".join(config.sharepoint.missing()) + ".")
        try:
            run = start_run(options["trigger"], options["triggered_by"], tms.mode if tms else config.tms_mode, dry_run, config.pipeline_phase)
        except AlreadyRunning:
            self.stdout.write("Another run is still in progress, so this one did nothing.")
            return

        claim_requests(run)
        fetch, moves = FetchSummary(), MoveSummary()
        errors: list[str] = []
        status = PipelineRun.Status.SUCCESS
        failure = None
        self.stdout.write(f"Run #{run.pk} ({run.trigger}). TMS mode {run.tms_mode}. Phase {phase.describe(config)}." + (" DRY RUN." if dry_run else ""))
        try:
            if tms:
                self.stdout.write(tms.check())
            fetch = fetch_uploads(sharepoint, config, dry_run=dry_run, write=self.stdout.write)
            self.stdout.write(f"Fetch: {fetch.added} new, {fetch.already_known} known, {len(fetch.skipped)} skipped.")
            if fetch.stopped_reason:
                self.stdout.write(self.style.WARNING(fetch.stopped_reason))
            if not extracting:
                self.stdout.write(f"Phase {config.pipeline_phase}, so the run stops after fetching. Nothing is sent to Claude or Turvo.")
            else:
                # A file that failed extraction three times is left for a person, so it stops costing Claude calls.
                documents = (
                    Document.objects.filter(moved_at__isnull=True).exclude(status=Document.Status.UNSUPPORTED)
                    .annotate(failed_attempts=Count("extraction_runs", filter=~Q(extraction_runs__status="success")))
                    .exclude(failed_attempts__gte=MAX_FAILED_ATTEMPTS).order_by("id")
                )
                run_extraction(self, {"dry_run": dry_run, "force": False, "file": None}, processing_command="run_hosted", documents=documents)
            if not extracting:
                pass  # already reported above
            elif not comparing:
                self.stdout.write(f"Phase {config.pipeline_phase}, so the run stops after extraction. Nothing is read from or sent to Turvo.")
            elif dry_run:
                self.stdout.write("Dry run, so matching, sending and moving are skipped.")
            else:
                # One client for every stage, so the run signs in once and has one request cap.
                call_command("match", no_input=True, recheck_held=True, client=tms, stdout=self.stdout)
                if writing:
                    process_options = {"no_input": True, "client": tms}
                    if not phase.needs_approval(config):
                        process_options["yes"] = True
                    call_command("process", stdout=self.stdout, **process_options)
                else:
                    self.stdout.write(f"Phase {config.pipeline_phase}, so nothing is sent to the TMS and no file is moved.")
            if writing:
                moves = move_finished(sharepoint, config, run.tms_mode, write=self.stdout.write)
                if moves.stopped_reason:
                    self.stdout.write(self.style.WARNING(moves.stopped_reason))
        except (CommandError, SharePointError, TmsError) as exc:
            status, failure = PipelineRun.Status.FAILED, exc
            errors.append(str(exc)[:300])
        except Exception as exc:  # the run row must always be closed
            status, failure = PipelineRun.Status.FAILED, exc
            errors.append(f"Unexpected error ({type(exc).__name__}). See the job log.")

        counts = self.counts(run, fetch, moves)
        errors += [f"{name}: {reason}" for name, reason in moves.failed]
        self.save_reports(sharepoint, run, fetch, moves, errors, status)
        finish_run(run, status, counts, errors)
        self.stdout.write(
            f"Run #{run.pk} {run.get_status_display().lower()}. {counts['fetched']} fetched, {counts['extracted']} read, "
            f"{counts['sent']} attached in the TMS, {counts['moved']} moved, {counts['needs_review']} need review."
        )
        if failure is not None:
            raise CommandError(f"The run failed. {errors[0]}") from failure

    def counts(self, run, fetch, moves) -> dict:
        from extraction.models import ExtractionRun
        from processing.models import TmsWrite

        started = run.started_at
        return {
            "fetched": fetch.added,
            "skipped": len(fetch.skipped),
            "extracted": ExtractionRun.objects.filter(created_at__gte=started, status=ExtractionRun.Status.SUCCESS).count(),
            "sent": TmsWrite.objects.filter(created_at__gte=started, mode=run.tms_mode, status=TmsWrite.Status.SUCCESS, sent=True).count(),
            "moved": moves.moved,
            "needs_review": MatchResult.objects.filter(outcome=MatchResult.Outcome.NEEDS_REVIEW, invoice__document__moved_at__isnull=True).count(),
            "move_failures": len(moves.failed),
        }

    def save_reports(self, sharepoint, run, fetch, moves, errors, status):
        """Always writes the reports (all invoices, needs manual review, today's summary) to reports/ and tries to save them to the Reports folder. A failure here never fails the run."""
        try:
            files = build_reports(run, fetch.skipped, moves.failed)
        except Exception as exc:
            errors.append(f"Reports could not be built ({type(exc).__name__}).")
            return
        folder = Path(settings.BASE_DIR) / "reports"
        folder.mkdir(exist_ok=True)
        urls = []
        for name, data in (files.all_invoices, files.manual_review, files.summary):
            (folder / name).write_bytes(data)
            try:
                urls.append(sharepoint.upload_report(name, data).web_url)
            except SharePointError as exc:
                urls.append("")
                errors.append(f"Report {name} could not be saved to SharePoint ({str(exc)[:150]}).")
                self.stdout.write(self.style.WARNING(f"Report not saved to SharePoint: {name}"))
        run.all_invoices_report_url, run.manual_review_report_url = urls[:2]
