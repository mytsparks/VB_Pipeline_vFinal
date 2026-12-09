from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from intake.models import Document
from reporting.ground_truth import check, replace_labels, write_templates


class Command(BaseCommand):
    help = (
        "Load the hand-labeled answer key from data/ground_truth/invoices.csv and lines.csv, replacing any labels "
        "loaded before. Every row is checked first, and nothing is loaded if any row has a problem. Use --template "
        "to create the two files, with one row for each file the pipeline has registered. See docs/labeling-guide.md."
    )

    def add_arguments(self, parser):
        parser.add_argument("--folder", default="data/ground_truth", help="Folder holding invoices.csv and lines.csv.")
        parser.add_argument("--template", action="store_true", help="Create the two files to fill in. Refused if they already exist.")
        parser.add_argument("--check", action="store_true", help="Only check the files. Nothing is loaded.")

    def handle(self, *args, **options):
        folder = Path(options["folder"])
        folder = folder if folder.is_absolute() else Path(settings.BASE_DIR) / folder
        registered = Document.objects.exclude(status__in=[Document.Status.UNSUPPORTED, Document.Status.NON_INVOICE])
        if options["template"]:
            existing = [path for path in (folder / "invoices.csv", folder / "lines.csv") if path.exists()]
            if existing:
                raise CommandError(f"{', '.join(str(p) for p in existing)} already exists. Move it first so no labels are lost.")
            names = sorted(set(registered.values_list("file_name", flat=True)))
            for path in write_templates(folder, names):
                self.stdout.write(f"Created {path}")
            self.stdout.write(f"{len(names)} registered file(s) listed in invoices.csv. Fill in the rest as described in docs/labeling-guide.md.")
            return

        result = check(folder, known_files=set(registered.values_list("file_name", flat=True)))
        for warning in result.warnings:
            self.stdout.write(self.style.WARNING(warning))
        if result.errors:
            for error in result.errors:
                self.stdout.write(self.style.ERROR(error))
            raise CommandError(f"{len(result.errors)} problem(s) found. Nothing was loaded.")
        if options["check"]:
            self.stdout.write(f"{len(result.invoices)} invoice(s) and {len(result.lines)} line(s) checked. Nothing was loaded.")
            return
        replace_labels(result)
        decided = sum(1 for row in result.invoices if row["expected_outcome"])
        self.stdout.write(
            f"Loaded {len(result.invoices)} labeled invoice(s), {decided} with an expected outcome, and {len(result.lines)} line(s). "
            "Run python manage.py evaluate to compare them with the pipeline."
        )
