"""The single doorway to the Turvo API.

Every request goes through GuardedSession.request, which enforces the safety rules before any network
call is made.

- The base URL must be https, and every request must go to its host.
  In production the host must be a turvo.com host that is not a sandbox host, and the tenant lookup values must
  be set. In the sandbox the host must equal TURVO_SANDBOX_HOST, and known production hosts are always refused.
- GET requests are allowed. POST is allowed for the token request, and for POST /documents (attaching an invoice)
  only when the session was opened with writes allowed, which happens only in the attach phases.
- There are no PUT, PATCH or DELETE calls, and no shipment or invoice is ever created.
- A per-run request cap applies, rate limit responses back off, and an authentication failure stops the run.
"""
import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from urllib.parse import urlparse

from config.logging import register_secret
from config.secrets import Secret
from tms.base import RequestCapReached, TmsAuthError, TmsError, TmsRejected, TmsUnavailable, WritesNotAllowed

# Production hosts. They are refused in sandbox mode, so a sandbox setting can never reach production by mistake.
PRODUCTION_HOSTS = frozenset({"publicapi.turvo.com", "api.turvo.com", "app.turvo.com"})
ENVIRONMENTS = ("sandbox", "production")
WRITE_PATHS = frozenset({"/documents"})
TOKEN_PATH = "/oauth/token"
TIMEOUT_SECONDS = 60
RETRIES = 3


class GuardError(TmsError):
    """A request was refused before it was sent."""


@dataclass
class Response:
    status: int
    data: dict
    headers: dict


def validate_settings(turvo) -> str:
    """Return the one allowed host, or raise GuardError saying exactly what is wrong. No network access."""
    problems = [f"{name} is missing" for name in turvo.missing()]
    if turvo.auth_mode not in ("client_credentials", "password"):
        problems.append(f"TURVO_AUTH_MODE must be client_credentials or password, not '{turvo.auth_mode}'")
    if turvo.env not in ENVIRONMENTS:
        problems.append(f"TMS_MODE must be sandbox or production for Turvo, not '{turvo.env}'")
    allowed = turvo.sandbox_host if turvo.env == "sandbox" else ""
    if turvo.env == "sandbox":
        if turvo.sandbox_host in PRODUCTION_HOSTS:
            problems.append("TURVO_SANDBOX_HOST is a production host and is always refused in sandbox mode")
        if "/" in allowed or ":" in allowed:
            problems.append("TURVO_SANDBOX_HOST must be only the host name, for example my-sandbox-publicapi.turvo.com")
    host = ""
    if turvo.base_url:
        parsed = urlparse(turvo.base_url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https":
            problems.append("TURVO_BASE_URL must start with https://")
        if turvo.env == "production" and (not host.endswith(".turvo.com") or "sandbox" in host):
            problems.append(f"the host in TURVO_BASE_URL ({host or 'none'}) must be a Turvo production host such as publicapi.turvo.com")
        elif turvo.env == "sandbox" and host in PRODUCTION_HOSTS:
            problems.append(f"{host} is a production host and is always refused in sandbox mode")
        elif allowed and host != allowed:
            problems.append(f"the host in TURVO_BASE_URL ({host or 'none'}) must equal the allowed {turvo.env} host ({allowed})")
    if problems:
        raise GuardError(f"Turvo {turvo.env} settings are not usable. " + "; ".join(problems) + ".")
    return host


def urllib_transport(method: str, url: str, headers: dict, body: bytes | None, timeout: int):
    """Default transport. Returns (status, headers, body). HTTP error statuses are returned, not raised."""
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise TmsUnavailable("Could not reach Turvo. Check the network and TURVO_BASE_URL.") from exc


def multipart(parts: list[tuple[str, str | None, str, bytes]]) -> tuple[bytes, str]:
    """parts are (field name, file name or None, content type, bytes)."""
    boundary = uuid.uuid4().hex
    chunks = []
    for name, filename, content_type, data in parts:
        disposition = f'form-data; name="{name}"' + (f'; filename="{filename}"' if filename else "")
        chunks.append(f"--{boundary}\r\nContent-Disposition: {disposition}\r\nContent-Type: {content_type}\r\n\r\n".encode() + data + b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


class GuardedSession:
    def __init__(self, turvo, transport=urllib_transport, sleep=time.sleep, allow_writes: bool = False):
        self.turvo = turvo
        self.host = validate_settings(turvo)
        self.base = turvo.base_url.rstrip("/")
        self.transport = transport
        self.sleep = sleep
        self.request_count = 0
        self.max_requests = turvo.max_requests
        self.token: str | None = None
        self.account_name = ""
        self.allow_writes = allow_writes
        self.locked = False

    # Guardrails ------------------------------------------------------------------------------

    def check_allowed(self, method: str, path: str) -> None:
        method = method.upper()
        if not path.startswith("/"):
            raise GuardError(f"Refused {method} {path}. Paths must start with /.")
        if method == "GET":
            return
        if method == "POST" and path == TOKEN_PATH:
            return
        if method == "POST" and path in WRITE_PATHS:
            if self.allow_writes:
                return
            raise WritesNotAllowed(f"Refused POST {path}. Writes are off in the current pipeline phase.")
        raise GuardError(f"Refused {method} {path}. Only reads, the sign in and attaching an invoice document are allowed.")

    # Requests --------------------------------------------------------------------------------

    def ensure_token(self) -> None:
        if self.token:
            return
        turvo = self.turvo
        if turvo.auth_mode == "password":
            # Legacy user linked profile. The client id and secret go in the query string.
            body = json.dumps({
                "grant_type": "password", "username": turvo.username.reveal(), "password": turvo.password.reveal(),
                "scope": "read+trust+write", "type": "business",
            }).encode()
            query = {"client_id": turvo.client_id.reveal(), "client_secret": turvo.client_secret.reveal()}
        else:
            # Public API Profile. The client id and secret go in the JSON body, never in the query string.
            body = json.dumps({
                "grant_type": "client_credentials", "client_id": turvo.client_id.reveal(),
                "client_secret": turvo.client_secret.reveal(),
            }).encode()
            query = None
        response = self._send("POST", TOKEN_PATH, query=query, body=body, content_type="application/json", authenticated=False)
        token = response.data.get("access_token")
        if not token:
            raise TmsAuthError("The token request succeeded but returned no access token.")
        self.token = token
        register_secret(Secret(token))
        self.account_name = response.data.get("busName", "") or ""

    def request(self, method: str, path: str, query: dict | None = None, json_body: dict | None = None,
                parts: list | None = None) -> Response:
        self.check_allowed(method, path)
        body, content_type = None, None
        if json_body is not None:
            body, content_type = json.dumps(json_body).encode(), "application/json"
        elif parts:
            body, content_type = multipart(parts)
        self.ensure_token()
        return self._send(method.upper(), path, query, body, content_type, authenticated=True)

    def _send(self, method, path, query, body, content_type, authenticated) -> Response:
        url = self.base + path + ("?" + urllib.parse.urlencode(query, quote_via=urllib.parse.quote) if query else "")
        headers = {"Accept": "application/json", "x-api-key": self.turvo.api_key.reveal()}
        if content_type:
            headers["Content-Type"] = content_type
        refreshed = False
        for attempt in range(RETRIES + 1):
            if self.locked:
                raise TmsAuthError("Authentication failed earlier in this run, so no more requests are sent.")
            if self.request_count >= self.max_requests:
                raise RequestCapReached(f"The per-run request cap of {self.max_requests} was reached. The rest waits for the next run.")
            if authenticated:
                headers["Authorization"] = f"Bearer {self.token}"
            self.request_count += 1
            status, response_headers, raw = self.transport(method, url, headers, body, TIMEOUT_SECONDS)
            try:
                data = json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError:
                data = {}
            if status == 401 and authenticated and not refreshed:
                refreshed = True
                self.token = None
                self.ensure_token()
                continue
            if status in (401, 403):
                self.locked = True
                step = "the sign-in request" if path == TOKEN_PATH else f"{method} {path}"
                raise TmsAuthError(
                    f"Turvo rejected {step} with {status}. {_message(data)} The run was stopped to avoid locking the account.".replace("  ", " ")
                )
            if status == 429:
                lowered = {k.lower(): v for k, v in response_headers.items()}
                wait = float(lowered.get("retry-after", 2 ** attempt)) if str(lowered.get("retry-after", "1")).replace(".", "").isdigit() else 2 ** attempt
                self.sleep(min(wait, 30))
                continue
            if status >= 500:
                if method == "GET" and attempt < RETRIES:
                    self.sleep(min(2 ** attempt, 10))
                    continue
                raise TmsUnavailable(f"Turvo returned {status} for {method} {path}. {_message(data)}".strip())
            if status >= 400:
                raise TmsRejected(f"Turvo returned {status} for {method} {path}. {_message(data)}".strip(), status)
            return Response(status, data, response_headers)
        raise TmsUnavailable(f"Turvo kept returning 429 (rate limited) for {method} {path}.")


def _message(data: dict) -> str:
    details = data.get("details") if isinstance(data.get("details"), dict) else {}
    return str(details.get("errorMessage") or data.get("error_description") or data.get("error") or data.get("message") or "")[:300]
