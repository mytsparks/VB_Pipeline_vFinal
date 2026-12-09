"""Turvo client for the sandbox or the production tenant. Endpoints and fields follow the Turvo public API.

Reads
    GET  /shipments/list?customId[eq]=...   find a shipment by its printed ID
    GET  /shipments/{id}                    full shipment with carrier order cost lines
    GET  /documents/list?context=...        documents attached to a shipment
    GET  /documents/{documentId}            one document, including the invoice number and amount Turvo kept
The one write (document mode)
    POST /documents                         attach the invoice file with its invoice number, dates and amount

POST /invoice is not used. It returned a generic 500 in the sandbox, so the invoice details travel with the document
and the read back of GET /documents/{documentId} confirms whether Turvo kept them.
"""
import json
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from tms.base import AttachedDocument, CarrierOrder, DocumentInvoice, Shipment, TmsRejected, WriteResult
from tms.guard import GuardedSession
from tms.turvo_format import parse_shipment

DUE_DAYS = 30


def candidate_ids(text: str, limit: int = 120) -> list[str]:
    """IDs one wrong digit or one swapped neighbor away from the text, for suggestions."""
    text = text.strip()
    if "-" not in text:
        return []
    head, _, tail = text.partition("-")
    found = []
    for i, ch in enumerate(tail):
        if ch.isdigit():
            found += [f"{head}-{tail[:i]}{d}{tail[i + 1:]}" for d in "0123456789" if d != ch]
    for i in range(len(tail) - 1):
        if tail[i] != tail[i + 1]:
            found.append(f"{head}-{tail[:i]}{tail[i + 1]}{tail[i]}{tail[i + 2:]}")
    return list(dict.fromkeys(found))[:limit]


class TurvoClient:
    def __init__(self, turvo, session: GuardedSession | None = None, allow_writes: bool = False):
        self.turvo = turvo
        self.mode = turvo.env  # sandbox or production, so the two write ledgers never mix
        self.session = session or GuardedSession(turvo, allow_writes=allow_writes)
        self._cache: dict[str, Shipment | None] = {}

    # Reads -----------------------------------------------------------------------------------

    def check(self) -> str:
        self.session.ensure_token()
        self.session.request("GET", "/shipments/list", {"pageSize": 1})
        who = f" as {self.session.account_name}" if self.session.account_name else ""
        return f"Turvo {self.mode} at {self.session.host}, signed in{who}"

    def _lookup(self, shipment_id: str) -> Shipment | None:
        listing = self.session.request("GET", "/shipments/list", {"customId[eq]": shipment_id, "pageSize": 5}).data
        found = (listing.get("details") or {}).get("shipments") or []
        match = next((s for s in found if s.get("customId") == shipment_id), None)
        return self._load(match["id"]) if match else None

    def _load(self, turvo_id: int) -> Shipment | None:
        try:
            payload = self.session.request("GET", f"/shipments/{turvo_id}").data
        except TmsRejected as exc:
            if exc.status_code == 404:
                return None
            raise
        shipment = parse_shipment(payload)
        try:
            shipment.documents = self.list_documents(shipment)
        except TmsRejected:
            pass  # Document listing is optional. The read back then reports the document as not confirmed.
        return shipment

    def find_shipment(self, shipment_id: str) -> Shipment | None:
        if shipment_id not in self._cache:
            self._cache[shipment_id] = self._lookup(shipment_id)
        return self._cache[shipment_id]

    def search_shipments(self, text: str, limit: int = 5) -> list[Shipment]:
        ids = candidate_ids(text)
        if not ids:
            return []
        listing = self.session.request("GET", "/shipments/list", {"customId[in]": ",".join(ids), "pageSize": limit}).data
        found = (listing.get("details") or {}).get("shipments") or []
        shipments = []
        for item in found[:limit]:
            shipment = self.find_shipment(item.get("customId", ""))
            if shipment:
                shipments.append(shipment)
        return shipments

    def refresh(self, shipment_id: str) -> Shipment | None:
        self._cache.pop(shipment_id, None)
        return self.find_shipment(shipment_id)

    def list_documents(self, shipment: Shipment) -> list[AttachedDocument]:
        context = json.dumps({"id": shipment.turvo_id, "type": "SHIPMENT"})
        listing = self.session.request("GET", "/documents/list", {"context": context}).data
        return [
            AttachedDocument(
                str(item.get("documentId") or item.get("id") or ""), item.get("documentName") or "", item.get("documentDescription") or "",
            )
            for item in (listing.get("details") or {}).get("documents") or []
        ]

    def read_document(self, document_id: str) -> DocumentInvoice:
        try:
            details = self.session.request("GET", f"/documents/{document_id}").data.get("details") or {}
        except TmsRejected as exc:
            if exc.status_code == 404:
                return DocumentInvoice(document_id)
            raise
        invoice = details.get("invoice") or {}
        try:
            amount = Decimal(str(invoice["amount"])) if invoice.get("amount") is not None else None
        except InvalidOperation:
            amount = None
        return DocumentInvoice(document_id, str(invoice.get("no") or ""), amount)

    # The write -------------------------------------------------------------------------------

    def attach_document(self, shipment: Shipment, order: CarrierOrder, file_name: str, media_type: str, data: bytes,
                        invoice: dict) -> WriteResult:
        """Upload the file with its invoice details, linked to the carrier order. invoice holds invoice_number,
        invoice_date, amount and description. create=true asks Turvo to keep the invoice details on the document."""
        turvo = self.turvo
        invoice_date = invoice.get("invoice_date") or date.today().isoformat()
        due = date.fromisoformat(invoice_date) + timedelta(days=DUE_DAYS)
        attributes = {
            "name": file_name, "description": invoice.get("description", ""),
            "lookupKey": turvo.doc_type_key, "lookupName": turvo.doc_type_name,
            "invoice_no": invoice["invoice_number"], "invoice_amount": float(Decimal(str(invoice["amount"]))),
            "invoice_date": f"{invoice_date}T00:00:00.000Z", "due_date": f"{due.isoformat()}T00:00:00.000Z",
            "create": True,
            "account": {"id": order.order_id, "accountId": order.carrier_id, "name": order.carrier_name, "type": "CARRIERORDER"},
            "documentStatus": {"key": turvo.invoice_status_key, "value": turvo.invoice_status_name},
        }
        query = {"context": json.dumps({"id": shipment.turvo_id, "type": "SHIPMENT"}), "attributes": json.dumps(attributes)}
        response = self.session.request(
            "POST", "/documents", query, parts=[("attachment", file_name, media_type or "application/octet-stream", data)],
        )
        self._cache.pop(shipment.shipment_id, None)
        details = response.data.get("details") or {}
        if str(response.data.get("Status", "")).upper() == "ERROR":
            raise TmsRejected(f"Turvo did not attach the document. {details.get('errorMessage', '')}".strip(), response.status)
        return WriteResult("attach_document", response.status, str(details.get("documentId", "")), response.data)
