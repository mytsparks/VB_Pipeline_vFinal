"""Phase 1. Read shipments from the TMS and save what the pipeline understood, so staff can compare it with Turvo."""
import csv
from datetime import datetime
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from config import phase
from extraction.normalize import normalize_shipment_id
from matching.management.commands.match import tms_banner
from tms.base import RequestCapReached, TmsError
from tms.factory import get_tms_client

COLUMNS = [
    "Shipment", "Turvo ID", "Status", "Container", "Carrier order", "Carrier", "Currency", "Total",
    "Cost line", "Cost line amount", "Invoices on the order", "Documents attached",
]


class Command(BaseCommand):
    help = "Read only. Read shipments from the TMS and save the parsed result to a CSV for checking against the Turvo screen."

    def add_arguments(self, parser):
        parser.add_argument("shipment_ids", nargs="*", help="Shipment IDs such as 31416-90586.")
        parser.add_argument("--from-file", help="A text or CSV file with one shipment ID per line (the first column is used).")
        parser.add_argument("--output-dir", default="reports", help="Where to save the CSV. Default reports/.")

    def handle(self, *args, **options):
        config = settings.APP
        phase.require(config, "shipments", "Reading shipments")
        ids = list(options["shipment_ids"])
        if options["from_file"]:
            with open(options["from_file"], encoding="utf-8-sig", newline="") as handle:
                ids += [row[0].strip() for row in csv.reader(handle) if row and row[0].strip()]
        ids = list(dict.fromkeys(ids))
        if not ids:
            raise CommandError("Give at least one shipment ID, or --from-file.")
        try:
            client = get_tms_client(config)
            self.stdout.write(f"[{tms_banner(client)}] {client.check()}. Read only.")
        except (ValueError, TmsError) as exc:
            raise CommandError(str(exc)) from exc

        rows, found, missing = [], 0, []
        try:
            for raw in ids:
                shipment_id = normalize_shipment_id(raw) or raw
                if shipment_id != raw:
                    self.stdout.write(f"  {raw} read as {shipment_id}")
                shipment = client.refresh(shipment_id)
                if shipment is None:
                    missing.append(shipment_id)
                    rows.append([shipment_id, "", "not found"] + [""] * (len(COLUMNS) - 3))
                    continue
                found += 1
                rows += self.shipment_rows(shipment)
                self.stdout.write(f"  {shipment_id}: {len(shipment.carrier_orders)} carrier order(s), {len(shipment.documents)} document(s)")
        except RequestCapReached as exc:
            self.stdout.write(self.style.WARNING(str(exc)))

        folder = Path(options["output_dir"])
        folder = folder if folder.is_absolute() else Path(settings.BASE_DIR) / folder
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"shipments-{config.tms_mode}-{datetime.now():%Y%m%d-%H%M%S}.csv"
        with path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(COLUMNS)
            writer.writerows(rows)
        self.stdout.write(f"{found} found, {len(missing)} not found. Saved {path}. Nothing was written to the TMS.")
        if missing:
            self.stdout.write("Not found: " + ", ".join(missing))

    @staticmethod
    def shipment_rows(shipment) -> list[list]:
        base = [shipment.shipment_id, shipment.turvo_id, shipment.status, shipment.container_number]
        documents = "; ".join(d.name or d.document_id for d in shipment.documents)
        if not shipment.carrier_orders:
            return [base + ["", "no carrier order", "", "", "", "", "", documents]]
        rows = []
        for order in shipment.carrier_orders:
            invoices = "; ".join(i.invoice_number for i in order.invoices)
            head = base + [order.order_id, order.carrier_name, order.currency, order.total]
            if not order.lines:
                rows.append(head + ["", "", invoices, documents])
            for line in order.lines:
                rows.append(head + [line.charge_type, line.amount, invoices, documents])
        return rows
