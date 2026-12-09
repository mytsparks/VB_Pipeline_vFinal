"""An in-memory stand-in for Microsoft Graph, used as a GraphSession transport in tests.

It speaks only the request and response shapes the client uses. It is not SharePoint.
"""
import json
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, unquote, urlparse

DOWNLOAD_HOST = "fake-tenant.sharepoint.com"


class FakeGraph:
    def __init__(self, site_id="fake.sharepoint.com,aaa,bbb", fail_auth=False, reject_moves=False, deny_writes=False):
        self.site_id = site_id
        self.fail_auth, self.reject_moves, self.deny_writes = fail_auth, reject_moves, deny_writes
        self.folders = {"Uploads": "folder-uploads", "Processed": "folder-processed", "Reports": "folder-reports"}
        self.files: dict[str, dict] = {}
        self.calls: list[tuple[str, str]] = []
        self.sent_authorization: list[tuple[str, str]] = []
        self.counter = 0
        self.now = datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)

    # Test helpers ------------------------------------------------------------------------------

    def add_file(self, name, data: bytes, folder="Uploads", age_seconds=3600, item_id=None) -> str:
        self.counter += 1
        item_id = item_id or f"item-{self.counter}"
        self.files[item_id] = {
            "name": name, "data": data, "folder": folder, "etag": f"etag-{self.counter}",
            "modified": self.now - timedelta(seconds=age_seconds),
        }
        return item_id

    def names(self, folder) -> list[str]:
        return sorted(f["name"] for f in self.files.values() if f["folder"] == folder)

    def content(self, folder, name) -> bytes:
        return next(f["data"] for f in self.files.values() if f["folder"] == folder and f["name"] == name)

    # Transport ---------------------------------------------------------------------------------

    def __call__(self, method, url, headers, body, timeout):
        parsed = urlparse(url)
        host = parsed.hostname
        self.calls.append((method, parsed.path))
        self.sent_authorization.append((host, headers.get("Authorization", "")))
        if host == "login.microsoftonline.com":
            if self.fail_auth:
                return 401, {}, json.dumps({"error": "invalid_client", "error_description": "Bad secret"}).encode()
            return 200, {}, json.dumps({"access_token": "fake-graph-token-123456"}).encode()
        if host == DOWNLOAD_HOST:
            item = self.files.get(parsed.path.rsplit("/", 1)[-1])
            return (200, {}, item["data"]) if item else (404, {}, b"")
        assert host == "graph.microsoft.com", f"fake Graph received a request for {host}"
        if headers.get("Authorization") != "Bearer fake-graph-token-123456":
            return 401, {}, b"{}"
        path = unquote(parsed.path).removeprefix("/v1.0")
        prefix = f"/sites/{self.site_id}"
        if not path.startswith(prefix):
            return 404, {}, json.dumps({"error": {"code": "itemNotFound", "message": "Unknown site"}}).encode()
        path = path[len(prefix):]
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        return self._route(method, path, query, body)

    def _ok(self, payload, status=200):
        return status, {}, json.dumps(payload).encode()

    def _error(self, status, code, message):
        return status, {}, json.dumps({"error": {"code": code, "message": message}}).encode()

    def _item(self, item_id):
        file = self.files[item_id]
        return {
            "id": item_id, "name": file["name"], "size": len(file["data"]), "eTag": file["etag"],
            "lastModifiedDateTime": file["modified"].isoformat().replace("+00:00", "Z"),
            "webUrl": f"https://{DOWNLOAD_HOST}/sites/fake/Shared Documents/{file['folder']}/{file['name']}",
            "file": {"mimeType": "application/octet-stream"},
            "@microsoft.graph.downloadUrl": f"https://{DOWNLOAD_HOST}/download/{item_id}",
        }

    def _route(self, method, path, query, body):
        if method == "GET" and path == "/drive":
            return self._ok({"name": "Documents"})
        match = re.fullmatch(r"/drive/root:/([^/:]+):/children", path)
        if method == "GET" and match:
            folder = match.group(1)
            if folder not in self.folders:
                return self._error(404, "itemNotFound", "folder not found")
            return self._ok({"value": [self._item(i) for i, f in self.files.items() if f["folder"] == folder]})
        match = re.fullmatch(r"/drive/root:/([^/:]+)", path)
        if method == "GET" and match:
            folder = match.group(1)
            if folder not in self.folders:
                return self._error(404, "itemNotFound", "folder not found")
            return self._ok({"id": self.folders[folder], "name": folder, "folder": {}, "webUrl": f"https://{DOWNLOAD_HOST}/sites/fake/Shared Documents/{folder}"})
        match = re.fullmatch(r"/drive/items/([^/]+)", path)
        if method == "GET" and match:
            return self._ok(self._item(match.group(1))) if match.group(1) in self.files else self._error(404, "itemNotFound", "no item")
        if method == "PATCH" and match:
            if self.deny_writes:
                return self._error(403, "accessDenied", "Access denied")
            item_id = match.group(1)
            if self.reject_moves or item_id not in self.files:
                return self._error(409, "nameAlreadyExists", "could not move")
            payload = json.loads(body)
            target = next(name for name, ident in self.folders.items() if ident == payload["parentReference"]["id"])
            if any(f["folder"] == target and f["name"] == payload["name"] for f in self.files.values()):
                return self._error(409, "nameAlreadyExists", "A file with that name exists")
            self.files[item_id]["folder"], self.files[item_id]["name"] = target, payload["name"]
            return self._ok(self._item(item_id))
        match = re.fullmatch(r"/drive/root:/([^/:]+)/([^/:]+):/content", path)
        if method == "PUT" and match:
            if self.deny_writes:
                return self._error(403, "accessDenied", "Access denied")
            folder, name = match.groups()
            existing = next((i for i, f in self.files.items() if f["folder"] == folder and f["name"] == name), None)
            if existing:
                del self.files[existing]
            item_id = self.add_file(name, body, folder=folder, age_seconds=0)
            return self._ok(self._item(item_id), status=201)
        return self._error(404, "itemNotFound", f"No route {method} {path}")
