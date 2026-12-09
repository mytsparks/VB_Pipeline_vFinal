"""The single doorway to Microsoft Graph for the invoice SharePoint site.

Every request goes through GraphSession, which enforces these rules before any network call is made.

- Only https requests to graph.microsoft.com and login.microsoftonline.com are sent with the token.
  File downloads use the short lived pre-authenticated link Graph returns, only on a sharepoint.com host,
  and never carry the token.
- Reads are allowed on the configured site only.
- Writes are limited to three things. The token request, creating a report file inside the Reports folder,
  and moving one file with PATCH on a drive item. There is no DELETE and no POST other than the token.
- A per-run request cap applies, throttling responses back off, and a 401 or 403 stops the run.
"""
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from urllib.parse import urlparse

from config.logging import register_secret
from config.secrets import Secret

GRAPH_HOST = "graph.microsoft.com"
LOGIN_HOST = "login.microsoftonline.com"
DOWNLOAD_SUFFIX = ".sharepoint.com"
GRAPH_BASE = f"https://{GRAPH_HOST}/v1.0"
TIMEOUT_SECONDS = 60
RETRIES = 3


class SharePointError(Exception):
    pass


class GuardError(SharePointError):
    """A request was refused before it was sent."""


class SharePointAuthError(SharePointError):
    pass


class SharePointRejected(SharePointError):
    def __init__(self, message: str, status_code: int):
        super().__init__(message)
        self.status_code = status_code


class SharePointUnavailable(SharePointError):
    pass


@dataclass
class Response:
    status: int
    data: dict
    headers: dict
    raw: bytes = b""


def validate_settings(settings) -> None:
    problems = [f"{name} is missing" for name in settings.missing()]
    folders = (
        ("SHAREPOINT_UPLOADS_FOLDER", settings.uploads_folder),
        ("SHAREPOINT_PROCESSED_FOLDER", settings.processed_folder),
        ("SHAREPOINT_REPORTS_FOLDER", settings.reports_folder),
    )
    for label, value in folders:
        if not value or "/" in value or "\\" in value or value.startswith("."):
            problems.append(f"{label} must be a single folder name directly inside the Documents library")
    if len({value.lower() for _, value in folders}) != 3:
        problems.append("the Uploads, Processed and Reports folders must be three different folders")
    if problems:
        raise GuardError("SharePoint settings are not usable. " + "; ".join(problems) + ".")


def urllib_transport(method: str, url: str, headers: dict, body: bytes | None, timeout: int):
    """Default transport. Returns (status, headers, body). HTTP error statuses are returned, not raised."""
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SharePointUnavailable("Could not reach Microsoft Graph. Check the network connection.") from exc


def quote_path(path: str) -> str:
    """Quote a Graph path. Commas and colons stay as they are, because site IDs and drive paths use them."""
    return urllib.parse.quote(path, safe="/:,")


class GraphSession:
    def __init__(self, settings, transport=urllib_transport, sleep=time.sleep):
        validate_settings(settings)
        self.settings = settings
        self.transport = transport
        self.sleep = sleep
        self.request_count = 0
        self.max_requests = settings.max_requests
        self.token: str | None = None
        self.locked = False
        self.site_path = quote_path(f"/sites/{settings.site_id}")

    # Guardrails ------------------------------------------------------------------------------

    def check_allowed(self, method: str, path: str) -> None:
        method = method.upper()
        if not path.startswith("/"):
            raise GuardError(f"Refused {method} {path}. Paths must start with /.")
        if ".." in path:
            raise GuardError(f"Refused {method} {path}. Paths may not contain '..'.")
        if method == "GET":
            if not path.startswith(self.site_path):
                raise GuardError(f"Refused GET {path}. Only the configured site can be read.")
            return
        if method == "PUT":
            reports = quote_path(f"{self.site_path}/drive/root:/{self.settings.reports_folder}/")
            if path.startswith(reports) and path.endswith(":/content"):
                name = path[len(reports):-len(":/content")]
                if name and "/" not in name:
                    return
            raise GuardError(f"Refused PUT {path}. Files can only be created directly inside the Reports folder.")
        if method == "PATCH":
            prefix = f"{self.site_path}/drive/items/"
            if path.startswith(prefix) and "/" not in path[len(prefix):] and len(path) > len(prefix):
                return
            raise GuardError(f"Refused PATCH {path}. Only a single drive item can be moved.")
        raise GuardError(f"Refused {method} {path}. This client does not send {method} requests.")

    # Requests --------------------------------------------------------------------------------

    def ensure_token(self) -> None:
        if self.token:
            return
        settings = self.settings
        body = urllib.parse.urlencode({
            "client_id": settings.client_id, "client_secret": settings.client_secret.reveal(),
            "scope": "https://graph.microsoft.com/.default", "grant_type": "client_credentials",
        }).encode()
        url = f"https://{LOGIN_HOST}/{urllib.parse.quote(settings.tenant_id)}/oauth2/v2.0/token"
        response = self._send("POST", url, body, "application/x-www-form-urlencoded", authenticated=False)
        token = response.data.get("access_token")
        if not token:
            raise SharePointAuthError("The sign-in request succeeded but returned no access token.")
        self.token = token
        register_secret(Secret(token))

    def request(self, method: str, path: str, query: dict | None = None, json_body: dict | None = None,
                data: bytes | None = None, content_type: str | None = None) -> Response:
        self.check_allowed(method, path)
        body = None
        if json_body is not None:
            body, content_type = json.dumps(json_body).encode(), "application/json"
        elif data is not None:
            body = data
        self.ensure_token()
        url = GRAPH_BASE + path + ("?" + urllib.parse.urlencode(query, quote_via=urllib.parse.quote, safe="$,") if query else "")
        return self._send(method.upper(), url, body, content_type, authenticated=True)

    def get_next_page(self, url: str) -> Response:
        """Follow an @odata.nextLink. It must stay on Graph and on the configured site."""
        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.hostname != GRAPH_HOST:
            raise GuardError("Refused a next page link that does not point to Microsoft Graph.")
        path = urllib.parse.unquote(parsed.path).removeprefix("/v1.0")
        self.check_allowed("GET", quote_path(path))
        self.ensure_token()
        return self._send("GET", url, None, None, authenticated=True)

    def download(self, url: str) -> bytes:
        """Fetch a pre-authenticated download link. The token is never sent."""
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or not host.endswith(DOWNLOAD_SUFFIX):
            raise GuardError("Refused a download link that is not an https sharepoint.com address.")
        return self._send("GET", url, None, None, authenticated=False, parse=False).raw

    def _send(self, method, url, body, content_type, authenticated, parse=True) -> Response:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or (parse and host not in {GRAPH_HOST, LOGIN_HOST}):
            raise GuardError(f"Refused a request to {host or 'an unknown host'}. Only Microsoft Graph and sign-in hosts are used.")
        headers = {"Accept": "application/json"}
        if content_type:
            headers["Content-Type"] = content_type
        refreshed = False
        for attempt in range(RETRIES + 1):
            if self.locked:
                raise SharePointAuthError("Authentication failed earlier in this run, so no more requests are sent.")
            if self.request_count >= self.max_requests:
                raise SharePointError(f"The per-run request cap of {self.max_requests} was reached.")
            if authenticated:
                headers["Authorization"] = f"Bearer {self.token}"
            self.request_count += 1
            status, response_headers, raw = self.transport(method, url, headers, body, TIMEOUT_SECONDS)
            data = {}
            if parse and raw:
                try:
                    data = json.loads(raw.decode("utf-8"))
                except ValueError:
                    data = {}
            if status == 401 and authenticated and not refreshed:
                refreshed = True
                self.token = None
                self.ensure_token()
                continue
            if status in (401, 403):
                self.locked = True
                raise SharePointAuthError(
                    f"Microsoft rejected {method} {parsed.path} with {status}. {_message(data)} The run was stopped. "
                    "Check admin consent, the site grant (it needs the write role) and the client secret."
                )
            if status in (429, 502, 503):
                lowered = {k.lower(): v for k, v in response_headers.items()}
                retry = str(lowered.get("retry-after", ""))
                wait = float(retry) if retry.replace(".", "", 1).isdigit() else 2 ** attempt
                if attempt < RETRIES:
                    self.sleep(min(wait, 30))
                    continue
                raise SharePointUnavailable(f"Microsoft kept returning {status} for {method} {parsed.path}.")
            if status >= 500:
                if method == "GET" and attempt < RETRIES:
                    self.sleep(min(2 ** attempt, 10))
                    continue
                raise SharePointUnavailable(f"Microsoft returned {status} for {method} {parsed.path}. {_message(data)}".strip())
            if status >= 400:
                raise SharePointRejected(f"Microsoft returned {status} for {method} {parsed.path}. {_message(data)}".strip(), status)
            return Response(status, data, response_headers, raw)
        raise SharePointUnavailable(f"Microsoft kept returning errors for {method} {parsed.path}.")


def _message(data: dict) -> str:
    error = data.get("error")
    if isinstance(error, dict):
        return str(error.get("message") or error.get("code") or "")[:300]
    return str(data.get("error_description") or error or "")[:300]
