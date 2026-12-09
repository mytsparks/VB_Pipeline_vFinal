"""An in-memory stand-in for Turvo, used as a GuardedSession transport in tests.

It speaks the same request and response shapes as the Turvo public API endpoints that the client
uses, so the whole flow can be exercised offline. It is not Turvo. Validation here is only as strict as the client
needs to be tested. Shipments are added directly with add_shipment, since the client never creates them.
"""
import json
import re
from urllib.parse import parse_qs, urlparse

HOST = "my-sandbox-publicapi.turvo.com"


class FakeTurvo:
    def __init__(self, reject_documents: str = "", fail_auth: bool = False, drop_invoice_fields: bool = False, host: str = HOST):
        self.host = host
        self.shipments: dict[int, dict] = {}
        self.documents: dict[int, list[dict]] = {}
        self.calls: list[tuple[str, str]] = []
        self.reject_documents, self.fail_auth, self.drop_invoice_fields = reject_documents, fail_auth, drop_invoice_fields
        self.next_id = 5000
        self.next_custom = 31100

    def add_shipment(self, lines=(("Linehaul", 1250.0), ("Fuel Surcharge", 187.5), ("Detention", 150.0)), currency="USD",
                     carrier="Northwind Freight Lines", custom_id: str = "") -> str:
        """Add a shipment the way Turvo would return it, and return its printed shipment ID."""
        self.next_id += 1
        self.next_custom += 1
        turvo_id = self.next_id
        custom = custom_id or f"31{self.next_custom % 1000:03d}-{(self.next_custom * 37) % 100000:05d}"
        order = {
            "id": turvo_id * 10 + 1, "carrier": {"id": 31, "name": carrier},
            "costs": {
                "totalAmount": sum(amount for _, amount in lines), "transactionCurrency": {"key": "1550", "value": currency},
                "lineItem": [{"id": turvo_id * 100 + i, "code": {"key": "1600", "value": name}, "amount": amount} for i, (name, amount) in enumerate(lines)],
            },
        }
        self.shipments[turvo_id] = {"id": turvo_id, "customId": custom, "status": {}, "modeInfo": [], "carrierOrder": [order], "customerOrder": []}
        return custom

    # Transport entry point ---------------------------------------------------------------------

    def __call__(self, method, url, headers, body, timeout):
        parsed = urlparse(url)
        assert parsed.hostname == self.host, f"fake Turvo received a request for {parsed.hostname}"
        path = parsed.path.removeprefix("/v1")
        query = {k: v[0] for k, v in parse_qs(parsed.query, keep_blank_values=True).items()}
        self.calls.append((method, path))
        if path == "/oauth/token":
            if self.fail_auth:
                return 401, {}, json.dumps({"error": "invalid_grant", "error_description": "Bad credentials"}).encode()
            return 200, {}, json.dumps({"access_token": "fake-token-value-123456", "busName": "Fake Turvo Co"}).encode()
        if headers.get("Authorization") != "Bearer fake-token-value-123456":
            return 401, {}, b"{}"
        handler = self._route(method, path)
        if handler is None:
            return 404, {}, json.dumps({"Status": "ERROR", "details": {"errorMessage": f"No route {method} {path}"}}).encode()
        status, payload = handler(query, body, headers)
        return status, {}, json.dumps(payload).encode()

    def _route(self, method, path):
        table = [
            ("GET", r"/shipments/list", self.list_shipments), ("GET", r"/shipments/(\d+)", self.get_shipment),
            ("GET", r"/documents/list", self.list_documents), ("GET", r"/documents/([\w-]+)", self.get_document),
            ("POST", r"/documents", self.post_document),
        ]
        for verb, pattern, handler in table:
            match = re.fullmatch(pattern, path)
            if verb == method and match:
                groups = match.groups()
                return lambda q, b, h, handler=handler, groups=groups: handler(q, b, h, *groups)
        return None

    # Handlers ----------------------------------------------------------------------------------

    def list_shipments(self, query, body, headers):
        wanted = None
        if "customId[eq]" in query:
            wanted = {query["customId[eq]"]}
        elif "customId[in]" in query:
            wanted = set(query["customId[in]"].split(","))
        found = [s for s in self.shipments.values() if wanted is None or s["customId"] in wanted]
        size, start = int(query.get("pageSize", 24)), int(query.get("start", 0))
        return 200, {"Status": "Success", "details": {"shipments": [{"id": s["id"], "customId": s["customId"]} for s in found[start:start + size]]}}

    def get_shipment(self, query, body, headers, turvo_id):
        shipment = self.shipments.get(int(turvo_id))
        if shipment is None:
            return 404, {"Status": "ERROR", "details": {"errorMessage": "Shipment not found"}}
        return 200, {"Status": "SUCCESS", "details": json.loads(json.dumps(shipment))}

    def list_documents(self, query, body, headers):
        context = json.loads(query["context"])
        return 200, {"Status": "SUCCESS", "details": {"documents": [
            {"documentId": d["id"], "documentName": d["name"], "documentDescription": d["attributes"].get("description", "")}
            for d in self.documents.get(context["id"], [])
        ]}}

    def get_document(self, query, body, headers, document_id):
        for documents in self.documents.values():
            for document in documents:
                if document["id"] == document_id:
                    attributes = document["attributes"]
                    details = {"documentId": document_id, "documentName": document["name"], "documentDescription": attributes.get("description", "")}
                    if attributes.get("create") and attributes.get("invoice_no") and not self.drop_invoice_fields:
                        details["invoice"] = {"no": attributes["invoice_no"], "amount": attributes.get("invoice_amount")}
                    return 200, {"Status": "SUCCESS", "details": details}
        return 404, {"Status": "ERROR", "details": {"errorMessage": "Document not found"}}

    def post_document(self, query, body, headers):
        if self.reject_documents:
            return 422, {"Status": "ERROR", "details": {"errorMessage": self.reject_documents}}
        context, attributes = json.loads(query["context"]), json.loads(query["attributes"])
        if context["id"] not in self.shipments:
            return 404, {"Status": "ERROR", "details": {"errorMessage": "Shipment not found"}}
        assert b'name="attachment"' in body, "document upload had no attachment part"
        assert attributes.get("lookupKey"), "lookupKey is required"
        doc_id = f"doc-{context['id']}-{len(self.documents.get(context['id'], [])) + 1}"
        self.documents.setdefault(context["id"], []).append({"id": doc_id, "name": attributes["name"], "attributes": attributes})
        return 200, {"Status": "SUCCESS", "details": {"documentId": doc_id, "contextId": context["id"], "contextType": "SHIPMENT"}}
