from datetime import datetime
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from reporting.evaluation import CORRECT, FIELDS, INVENTED, MISSED, WRONG, evaluate, evaluation_csv
from reporting.models import GroundTruthInvoice


class Command(BaseCommand):
    help = (
        "Read only. Compare the pipeline with the hand-labeled answer key loaded by load_ground_truth. Shows field "
        "and line accuracy for extraction, and how often the pass or hold decision agrees with AP. Saves a CSV with "
        "one row per labeled invoice to reports/."
    )

    def add_arguments(self, parser):
        parser.add_argument("--output-dir", default="reports", help="Where to save the CSV. Default reports/.")

    def handle(self, *args, **options):
        if not GroundTruthInvoice.objects.exists():
            raise CommandError("No labels are loaded. Fill in data/ground_truth and run python manage.py load_ground_truth.")
        evaluation = evaluate()
        write = self.stdout.write
        evaluated = evaluation.evaluated
        write(f"Labeled invoices {len(evaluation.results)}, evaluated {len(evaluated)}.")
        for r in evaluation.results:
            if r.status != "evaluated":
                write(self.style.WARNING(f"  {r.label}: {r.status}."))
        if evaluated:
            write("Extraction accuracy by field (correct, wrong, missed, invented)")
            for name in FIELDS:
                counts = evaluation.field_counts(name)
                write(
                    f"  {name:<16} {evaluation.field_accuracy(name):6.1f}%   "
                    f"{counts[CORRECT]}, {counts[WRONG]}, {counts[MISSED]}, {counts[INVENTED]}"
                )
            write(f"  {'all fields':<16} {evaluation.overall_accuracy:6.1f}%")
            labeled, found, extra = evaluation.line_totals
            if labeled:
                write(f"Charge lines found {found} of {labeled} ({found * 100 / labeled:.1f}%), extra lines read {extra}.")
            compared = evaluation.decisions_compared
            if compared:
                agree, false_pass, false_hold = (evaluation.decisions(kind) for kind in ("agree", "false pass", "false hold"))
                write(
                    f"Decisions compared {compared}. Agree {len(agree)} ({len(agree) * 100 / compared:.1f}%), "
                    f"false pass {len(false_pass)}, false hold {len(false_hold)}."
                )
                for r in false_pass:
                    write(self.style.ERROR(f"  False pass: {r.label} was held by AP but passed by the pipeline."))
                missing = [r for r in evaluated if r.reasons_missing]
                if missing:
                    write(f"  {len(missing)} held invoice(s) were missing an expected reason. See the CSV.")
            else:
                write("No expected outcomes are labeled, or none of the labeled invoices has been compared yet.")

        folder = Path(options["output_dir"])
        folder = folder if folder.is_absolute() else Path(settings.BASE_DIR) / folder
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"evaluation-{datetime.now():%Y%m%d-%H%M%S}.csv"
        path.write_bytes(evaluation_csv(evaluation))
        write(f"Saved {path}. Nothing was changed.")
