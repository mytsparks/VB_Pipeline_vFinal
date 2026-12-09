"""A stand-in for Turvo, built from fixture files, so the whole flow runs offline.

Each fixture is a Turvo style shipment response saved as JSON. An optional top level "simulation" object makes the
simulated TMS misbehave, so error handling is exercised without Turvo, for example
    "simulation": {"reject_attach_document": "Document type not allowed"}
    "simulation": {"auth_error": true}
    "simulation": {"drop_invoice_fields": true}   the document is attached but the invoice details are not kept
Fixture files are only read. Writes are never applied to them.
"""
import copy
import json
import uuid
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path

from tms.base import (
    AttachedDocument,
    DocumentInvoice,
    Shipment,
    TmsAuthError,
    TmsError,
    TmsRejected,
    WriteResult,
    WritesNotAllowed,
)
from tms.turvo_format import parse_shipment


def close_ids(text: str, known: list[str], limit: int = 5) -> list[str]:
    """IDs that differ from the text by one wrong character or one swap of neighbors."""
    text = text.strip()
    found = []
    for candidate in known:
        if candidate == text or len(candidate) != len(text):
            continue
        diffs = [i for i, (a, b) in enumerate(zip(candidate, text)) if a != b]
        swapped = len(diffs) == 2 and diffs[1] == diffs[0] + 1 and candidate[diffs[0]] == text[diffs[1]] and candidate[diffs[1]] == text[diffs[0]]
        if len(diffs) == 1 or swapped:
            found.append(candidate)
    return found[:limit]


class SimulatedTms:
    mode = "mock"

    def __init__(self, fixture_dirs: list[Path], ledger: Callable[[str], list[dict]] | None = None, allow_writes: bool = False):
        """ledger returns the successful writes already recorded for a shipment ID, so reads reflect earlier
        processing runs the way Turvo would."""
        self._payloads: dict[str, dict] = {}
        self.load_errors: list[str] = []
        self.allow_writes = allow_writes
        for directory in fixture_dirs:
            if not directory.is_dir():
                continue
            for path in sorted(directory.glob("*.json")):
                try:
                    payload = json.loads(path.read_text(encoding="utf-8"))
                    shipment_id = payload.get("details", payload).get("customId")
                    if not shipment_id:
                        raise ValueError("no customId")
                    self._payloads[shipment_id] = payload
                except (OSError, ValueError) as exc:
                    self.load_errors.append(f"{path.name}: {exc}")
        self._ledger = ledger or (lambda shipment_id: [])

    def check(self) -> str:
        message = f"Simulated TMS with {len(self._payloads)} shipment fixture(s)"
        if self.load_errors:
            raise TmsError(f"{message}, but {len(self.load_errors)} file(s) could not be read: {'; '.join(self.load_errors)}")
        return message

    def _writes(self, shipment_id: str) -> list[dict]:
        return [w for w in self._ledger(shipment_id) if w.get("operation") == "attach_document" and w.get("reference")]

    def find_shipment(self, shipment_id: str) -> Shipment | None:
        payload = self._payloads.get(shipment_id)
        if payload is None:
            return None
        shipment = parse_shipment(copy.deepcopy(payload))
        shipment.documents = self.list_documents(shipment)
        return shipment

    def refresh(self, shipment_id: str) -> Shipment | None:
        return self.find_shipment(shipment_id)

    def search_shipments(self, text: str, limit: int = 5) -> list[Shipment]:
        return [self.find_shipment(shipment_id) for shipment_id in close_ids(text, list(self._payloads), limit)]

    def list_documents(self, shipment: Shipment) -> list[AttachedDocument]:
        return [
            AttachedDocument(w["reference"], w["request_summary"].get("file_name", ""), w["request_summary"].get("description", ""))
            for w in self._writes(shipment.shipment_id)
        ]

    def read_document(self, document_id: str) -> DocumentInvoice:
        for payload in self._payloads.values():
            shipment_id = payload.get("details", payload).get("customId")
            for write in self._writes(shipment_id):
                if write["reference"] == document_id:
                    if payload.get("simulation", {}).get("drop_invoice_fields"):
                        return DocumentInvoice(document_id)
                    summary = write["request_summary"]
                    amount = summary.get("amount")
                    return DocumentInvoice(document_id, summary.get("invoice_number", ""), Decimal(amount) if amount else None)
        return DocumentInvoice(document_id)

    def attach_document(self, shipment, order, file_name, media_type, data, invoice) -> WriteResult:
        if not self.allow_writes:
            raise WritesNotAllowed("Refused the document upload. Writes are off in the current pipeline phase.")
        simulation = self._payloads.get(shipment.shipment_id, {}).get("simulation", {})
        if simulation.get("auth_error"):
            raise TmsAuthError("The simulated TMS rejected the credentials (401).")
        if shipment.shipment_id not in self._payloads:
            raise TmsRejected(f"Shipment {shipment.shipment_id} does not exist.", 404)
        if simulation.get("reject_attach_document"):
            raise TmsRejected(simulation["reject_attach_document"], 422)
        reference = f"SIM-DOC-{uuid.uuid4().hex[:10]}"
        return WriteResult("attach_document", 200, reference, {
            "Status": "SUCCESS",
            "details": {"documentId": reference, "contextType": "SHIPMENT", "contextId": shipment.turvo_id, "documentName": file_name, "bytes": len(data)},
        })
