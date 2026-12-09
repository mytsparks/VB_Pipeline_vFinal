from collections import Counter

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from config import phase
from config.ui import Prompter
from extraction.services import current_invoices
from matching.models import MatchResult
from matching.render import render_match
from matching.services import evaluate, held_for_recheck, save_match
from processing.models import TmsWrite
from tms.base import RequestCapReached, TmsError
from tms.factory import get_tms_client

BANNERS = {"mock": "SIMULATED TMS", "sandbox": "TURVO SANDBOX", "production": "TURVO PRODUCTION"}


def tms_banner(client) -> str:
    return BANNERS.get(client.mode, client.mode.upper())


class Command(BaseCommand):
    help = "Compare extracted invoices with shipments in the TMS and decide ready or needs review. Nothing is written to the TMS."
    # run_hosted passes its own client, so one run uses one sign in and one request cap.
    stealth_options = ("client",)

    def add_arguments(self, parser):
        parser.add_argument("--file", help="Only match invoices from files whose name contains this text.")
        parser.add_argument("--rematch", action="store_true", help="Match again even if a result exists.")
        parser.add_argument("--recheck-held", action="store_true", help="Also compare held invoices again (see HELD_RECHECK_DAYS and HELD_RECHECK_HOURS).")
        parser.add_argument("--no-input", action="store_true", help="Never ask questions. Suggestions are listed but not applied.")

    def handle(self, *args, **options):
        config = settings.APP
        phase.require(config, "compare", "Matching")
        client = options.get("client")
        try:
            if client is None:
                client = get_tms_client(config)
                description = client.check()
            else:
                description = "using the run's connection"
        except (ValueError, TmsError) as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(f"[{tms_banner(client)}] {description}. Matching is read only.")

        invoices = current_invoices().select_related("document")
        if options["file"]:
            invoices = invoices.filter(document__file_name__icontains=options["file"])
        invoices = list(invoices.order_by("pk"))
        recheck = []
        if options["recheck_held"] and not options["rematch"]:
            recheck = list(held_for_recheck(config)[: config.max_pipeline_docs_per_run])
        if not invoices:
            self.stdout.write("No extracted invoices found. Run extract first.")
            return

        prompter = Prompter(self.stdout.write, interactive=False if options["no_input"] else None)
        counts, flag_counts = Counter(), Counter()
        try:
            for invoice in invoices:
                existing = MatchResult.objects.filter(invoice=invoice).first()
                if existing and not options["rematch"]:
                    counts["skipped"] += 1
                    continue
                if TmsWrite.objects.filter(invoice=invoice, status=TmsWrite.Status.SUCCESS).exists():
                    self.stdout.write(f"Invoice {invoice.invoice_number}: already processed to the TMS, not matched again.")
                    counts["skipped"] += 1
                    continue
                self.stdout.write("-" * 78)
                result = evaluate(invoice, client, config)
                if result.shipment is None and result.suggestions:
                    result = self.offer_suggestions(invoice, client, config, result, prompter)
                match = save_match(invoice, result)
                render_match(self.stdout.write, self.style, invoice, match)
                counts[match.outcome] += 1
                flag_counts.update(flag.flag_type.name for flag in match.flags.select_related("flag_type"))
            for held in recheck:
                counts.update(self.recheck(held, client, config))
        except RequestCapReached as exc:
            self.stdout.write(self.style.WARNING(str(exc)))

        self.stdout.write("=" * 78)
        self.stdout.write(
            f"Matched {sum(v for k, v in counts.items() if k not in ('skipped', 'rechecked', 'now_ready'))} invoice(s). "
            f"{counts['ready']} ready, {counts['needs_review']} need review"
            + (f", {counts['skipped']} already matched (use --rematch to redo)." if counts["skipped"] else ".")
        )
        if counts["rechecked"]:
            self.stdout.write(f"Re-checked {counts['rechecked']} held invoice(s), {counts['now_ready']} now ready.")
        for name, number in flag_counts.most_common():
            self.stdout.write(f"  {number} x {name}")
        if counts["ready"] or counts["now_ready"]:
            self.stdout.write("Next: python manage.py process (add --dry-run to preview the writes).")

    def recheck(self, held, client, config) -> Counter:
        """Compare a held invoice again. Shipment costs are often entered in the TMS after the invoice arrives."""
        override_id = held.shipment.shipment_id if held.shipment_confirmed_by_user and held.shipment else ""
        result = evaluate(held.invoice, client, config, shipment_id_override=override_id)
        match = save_match(held.invoice, result, recheck=True)
        if match.outcome == MatchResult.Outcome.READY:
            self.stdout.write(self.style.SUCCESS(f"Invoice {held.invoice.invoice_number}: re-checked and now ready."))
            return Counter(rechecked=1, now_ready=1)
        return Counter(rechecked=1)

    def offer_suggestions(self, invoice, client, config, result, prompter):
        label = invoice.shipment_id or "(none)"
        self.stdout.write(self.style.WARNING(f"Invoice {invoice.invoice_number}: shipment {label} was not found."))
        for suggestion in result.suggestions:
            candidate = client.find_shipment(suggestion)
            order = candidate.carrier_orders[0] if candidate and candidate.carrier_orders else None
            detail = f"{order.carrier_name}, total {order.total}" if order else "no carrier order"
            answer = prompter.ask(f"  Use shipment {suggestion} ({detail}) instead?", {"y": "yes", "n": "no"}, default="n")
            if answer == "y":
                return evaluate(invoice, client, config, shipment_id_override=suggestion)
        return result
