from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from config import phase
from matching.management.commands.match import tms_banner
from tms.base import TmsError
from tms.factory import get_tms_client


class Command(BaseCommand):
    help = (
        "Read only. Show what the TMS holds for one or more shipments, including each attached document and the invoice "
        "number and amount Turvo kept on it."
    )

    def add_arguments(self, parser):
        parser.add_argument("shipment_ids", nargs="+", help="Shipment IDs such as 31416-90586.")

    def handle(self, *args, **options):
        config = settings.APP
        phase.require(config, "shipments", "Inspecting shipments")
        try:
            client = get_tms_client(config)
            self.stdout.write(f"[{tms_banner(client)}] {client.check()}.")
            for shipment_id in options["shipment_ids"]:
                self.inspect(client, shipment_id)
        except (ValueError, TmsError) as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write("Nothing was written.")

    def inspect(self, client, shipment_id: str) -> None:
        self.stdout.write("=" * 70)
        shipment = client.refresh(shipment_id)
        if shipment is None:
            self.stdout.write(self.style.WARNING(f"{shipment_id}: not found."))
            return
        self.stdout.write(f"{shipment.shipment_id}  Turvo ID {shipment.turvo_id}  status {shipment.status or '-'}")
        for order in shipment.carrier_orders:
            self.stdout.write(
                f"  Carrier order {order.order_id}: {order.carrier_name} (id {order.carrier_id}), currency {order.currency or 'not set'}, "
                f"total {order.total}"
            )
            for line in order.lines:
                self.stdout.write(f"    cost line {line.line_id}: {line.charge_type} {line.amount} (type key {line.type_key})")
            for invoice in order.invoices:
                self.stdout.write(f"    invoice record: {invoice.invoice_number} amount {invoice.amount} document {invoice.document_id}")
        for document in shipment.documents:
            stored = client.read_document(document.document_id)
            kept = f"invoice {stored.invoice_number} amount {stored.amount}" if stored.invoice_number else "no invoice details"
            self.stdout.write(f"  document {document.document_id}: {document.name} ({kept})")
            if document.description:
                self.stdout.write(f"    description: {document.description[:200]}")
        self.stdout.write(f"  Result: {len(shipment.documents)} document(s) attached.")
