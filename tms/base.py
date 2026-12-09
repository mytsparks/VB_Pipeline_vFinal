"""The TMS client interface. Matching and processing depend only on this shape, so the
simulated client and the Turvo client (sandbox or production) are interchangeable."""
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Protocol


class TmsError(Exception):
    """Base class for TMS failures. Messages must never contain secrets."""


class TmsAuthError(TmsError):
    """Credentials were rejected (401 or 403). The run stops instead of retrying."""


class TmsRejected(TmsError):
    """The TMS refused a request, for example a validation error on a write."""

    def __init__(self, message: str, status_code: int = 422):
        super().__init__(message)
        self.status_code = status_code


class TmsUnavailable(TmsError):
    """The TMS could not be reached or returned a server error."""


class RequestCapReached(TmsError):
    """The per-run request cap was reached. Nothing was sent, and the rest of the work waits for the next run."""


class WritesNotAllowed(TmsError):
    """A write was refused because the pipeline phase does not allow writes."""


@dataclass(frozen=True)
class CostLine:
    charge_type: str
    amount: Decimal
    qty: Decimal = Decimal("1")
    line_id: int | None = None
    type_key: str = ""


@dataclass(frozen=True)
class ExistingInvoice:
    invoice_number: str
    amount: Decimal | None = None
    document_id: str = ""


@dataclass
class CarrierOrder:
    order_id: int | None
    carrier_name: str
    carrier_id: int | None = None
    currency: str = ""
    currency_key: str = ""
    total: Decimal | None = None
    lines: list[CostLine] = field(default_factory=list)
    invoices: list[ExistingInvoice] = field(default_factory=list)


@dataclass(frozen=True)
class AttachedDocument:
    document_id: str
    name: str = ""
    description: str = ""


@dataclass(frozen=True)
class DocumentInvoice:
    """The invoice details Turvo holds on an uploaded document. Empty values mean Turvo did not keep them."""

    document_id: str
    invoice_number: str = ""
    amount: Decimal | None = None


@dataclass
class Shipment:
    turvo_id: int | None
    shipment_id: str
    status: str = ""
    container_number: str = ""
    carrier_orders: list[CarrierOrder] = field(default_factory=list)
    documents: list[AttachedDocument] = field(default_factory=list)


@dataclass
class WriteResult:
    operation: str
    status_code: int
    reference: str
    response: dict


class TmsClient(Protocol):
    mode: str

    def check(self) -> str:
        """Return a short description of what is reachable, or raise TmsError."""
        ...

    def find_shipment(self, shipment_id: str) -> Shipment | None:
        """Exact lookup by the 31xxx-xxxxx shipment ID. None when it does not exist."""
        ...

    def search_shipments(self, text: str, limit: int = 5) -> list[Shipment]:
        """Shipments whose ID is close to the text. Used to suggest corrections, never to auto match."""
        ...

    def refresh(self, shipment_id: str) -> Shipment | None:
        """Read the shipment again, ignoring anything cached earlier in the run."""
        ...

    def list_documents(self, shipment: Shipment) -> list[AttachedDocument]:
        """The documents attached to the shipment right now."""
        ...

    def read_document(self, document_id: str) -> DocumentInvoice:
        """The invoice details Turvo stored on one document, for the read back after a write."""
        ...

    def attach_document(self, shipment: Shipment, order: CarrierOrder, file_name: str, media_type: str, data: bytes,
                        invoice: dict) -> WriteResult:
        """Upload the invoice file to the shipment with its invoice number, date and amount (Turvo document mode)."""
        ...
