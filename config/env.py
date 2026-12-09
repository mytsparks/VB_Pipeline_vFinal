"""Single place where configuration and secrets are read.

Secrets come only from environment variables or the root .env file. They are
never accepted as command line arguments.
"""
import os
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

from dotenv import load_dotenv

from config.logging import register_secret
from config.secrets import Secret

PLACEHOLDER_PREFIXES = ("your", "paste", "replace", "changeme", "<", "example")


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class TurvoSettings:
    """Turvo settings for the production tenant (or the sandbox). env follows TMS_MODE. Secrets are wrapped. The
    document type and status keys are tenant lookup values. Production must set every one in .env, and the sandbox
    falls back to the API spec examples."""

    env: str
    base_url: str
    sandbox_host: str
    api_key: Secret | None
    client_id: Secret | None
    client_secret: Secret | None
    username: Secret | None
    password: Secret | None
    auth_mode: str
    max_requests: int
    doc_type_key: str
    doc_type_name: str
    invoice_status_key: str
    invoice_status_name: str
    def missing(self) -> list[str]:
        required = {"TURVO_BASE_URL": self.base_url}
        if self.env == "sandbox":
            required["TURVO_SANDBOX_HOST"] = self.sandbox_host
        required |= {
            "TURVO_API_KEY": self.api_key,
            "TURVO_CLIENT_ID": self.client_id, "TURVO_CLIENT_SECRET": self.client_secret,
            "TURVO_DOC_TYPE_KEY": self.doc_type_key, "TURVO_DOC_TYPE_NAME": self.doc_type_name,
            "TURVO_INVOICE_STATUS_KEY": self.invoice_status_key, "TURVO_INVOICE_STATUS_NAME": self.invoice_status_name,
        }
        if self.auth_mode == "password":
            required.update({"TURVO_USERNAME": self.username, "TURVO_PASSWORD": self.password})
        return [name for name, value in required.items() if not value]


@dataclass(frozen=True)
class SharePointSettings:
    """Microsoft Graph settings for the invoice site. The client secret is wrapped so it never prints."""

    tenant_id: str
    client_id: str
    client_secret: Secret | None
    site_id: str
    uploads_folder: str
    processed_folder: str
    reports_folder: str
    move_processed: bool
    max_requests: int
    min_age_seconds: int
    max_file_bytes: int

    def missing(self) -> list[str]:
        required = {
            "GRAPH_TENANT_ID": self.tenant_id, "GRAPH_CLIENT_ID": self.client_id, "GRAPH_CLIENT_SECRET": self.client_secret,
            "SHAREPOINT_SITE_ID": self.site_id,
        }
        return [name for name, value in required.items() if not value]

    @property
    def configured(self) -> bool:
        return not self.missing()


@dataclass(frozen=True)
class DashboardSettings:
    """Settings for the web dashboard. Nothing here is secret."""

    admins: tuple[str, ...]  # the only people who can press Run now or change the schedule
    trust_easy_auth: bool  # trust the sign-in header added by Azure. Leave false until sign-in is switched on.
    dev_user: str  # local testing only. Never set this in Azure.
    frame_ancestors: tuple[str, ...]  # sites allowed to show the page in a frame, for example the SharePoint site
    allowed_hosts: tuple[str, ...]
    csrf_trusted_origins: tuple[str, ...]
    timezone: str = "America/New_York"


@dataclass(frozen=True)
class AppConfig:
    anthropic_api_key: Secret | None
    claude_model: str
    allow_real_invoices_to_llm: bool
    max_docs_per_run: int
    max_pipeline_docs_per_run: int
    run_cost_cap_usd: Decimal
    low_confidence_threshold: float
    tms_mode: str
    tms_fixture_dirs: tuple[Path, ...]
    tms_max_writes_per_run: int
    tms_max_writes_per_day: int
    pipeline_phase: str
    attach_require_approval: bool
    held_recheck_days: int
    held_recheck_hours: int
    manual_minutes_per_invoice: Decimal
    turvo: TurvoSettings
    sharepoint: SharePointSettings
    dashboard: DashboardSettings
    database_url: Secret | None
    django_secret_key: Secret | None
    debug: bool
    database_path: Path
    data_dir: Path


def is_placeholder(value: str | None) -> bool:
    text = (value or "").strip().lower()
    return not text or text.startswith(PLACEHOLDER_PREFIXES) or "xxxx" in text


# The six deployment steps, in order. PIPELINE_PHASE takes the name or the step number.
PHASES = ("connect", "shipments", "fetch", "extract", "compare", "attach")


def _phase(value: str) -> str:
    value = value.strip().lower()
    if value.isdigit() and 1 <= int(value) <= len(PHASES):
        return PHASES[int(value) - 1]
    return value


def _flag(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _secret(environ, name: str) -> Secret | None:
    value = environ.get(name, "").strip()
    if is_placeholder(value):
        return None
    return Secret(value)


def load_config(base_dir: Path, environ=None) -> AppConfig:
    if environ is None:
        load_dotenv(base_dir / ".env", override=False)
        environ = os.environ
    try:
        cost_cap = Decimal(environ.get("LLM_RUN_COST_CAP_USD", "5.00"))
        max_docs = int(environ.get("LLM_MAX_DOCS_PER_RUN", "10"))
        max_pipeline_docs = int(environ.get("PIPELINE_MAX_DOCS_PER_RUN", "50"))
        threshold = float(environ.get("LOW_CONFIDENCE_THRESHOLD", "0.85"))
        max_writes = int(environ.get("TMS_MAX_WRITES_PER_RUN", "25"))
        max_writes_day = int(environ.get("TMS_MAX_WRITES_PER_DAY", "25"))
        max_requests = int(environ.get("TURVO_MAX_REQUESTS_PER_RUN", "800"))
        held_days = int(environ.get("HELD_RECHECK_DAYS", "14"))
        held_hours = int(environ.get("HELD_RECHECK_HOURS", "1"))
        manual_minutes = Decimal(environ.get("MANUAL_MINUTES_PER_INVOICE", "5"))
        graph_max_requests = int(environ.get("GRAPH_MAX_REQUESTS_PER_RUN", "400"))
        sp_min_age = int(environ.get("SHAREPOINT_MIN_FILE_AGE_SECONDS", "120"))
    except (InvalidOperation, ValueError) as exc:
        raise ConfigError(f"A numeric setting in .env is not valid ({exc}).") from exc

    database_path = Path(environ.get("DATABASE_PATH", "data/db.sqlite3"))
    if not database_path.is_absolute():
        database_path = base_dir / database_path

    def text(name: str, default: str = "") -> str:
        value = environ.get(name, default).strip()
        return "" if is_placeholder(value) and not default else value

    # The Turvo environment follows TMS_MODE, so one setting decides where requests go.
    tms_mode = environ.get("TMS_MODE", "mock").strip().lower()
    turvo_env = tms_mode if tms_mode in ("sandbox", "production") else "sandbox"

    def lookup(name: str, sandbox_default: str) -> str:
        # Production lookup values differ per tenant, so they are never filled in from sandbox examples.
        return text(name) if turvo_env == "production" else text(name, sandbox_default)

    turvo = TurvoSettings(
        env=turvo_env,
        base_url=text("TURVO_BASE_URL"),
        sandbox_host=text("TURVO_SANDBOX_HOST").lower(),
        api_key=_secret(environ, "TURVO_API_KEY"),
        client_id=_secret(environ, "TURVO_CLIENT_ID"),
        client_secret=_secret(environ, "TURVO_CLIENT_SECRET"),
        username=_secret(environ, "TURVO_USERNAME"),
        password=_secret(environ, "TURVO_PASSWORD"),
        auth_mode=text("TURVO_AUTH_MODE", "client_credentials").lower(),
        max_requests=max_requests,
        doc_type_key=lookup("TURVO_DOC_TYPE_KEY", "3006"),
        doc_type_name=lookup("TURVO_DOC_TYPE_NAME", "Carrier invoice"),
        invoice_status_key=lookup("TURVO_INVOICE_STATUS_KEY", "2800"),
        invoice_status_name=lookup("TURVO_INVOICE_STATUS_NAME", "Draft"),
    )
    sharepoint = SharePointSettings(
        tenant_id=text("GRAPH_TENANT_ID"),
        client_id=text("GRAPH_CLIENT_ID"),
        client_secret=_secret(environ, "GRAPH_CLIENT_SECRET"),
        site_id=text("SHAREPOINT_SITE_ID"),
        uploads_folder=text("SHAREPOINT_UPLOADS_FOLDER", "Uploads"),
        processed_folder=text("SHAREPOINT_PROCESSED_FOLDER", "Processed"),
        reports_folder=text("SHAREPOINT_REPORTS_FOLDER", "Reports"),
        move_processed=_flag(environ.get("SHAREPOINT_MOVE_PROCESSED", "false")),
        max_requests=graph_max_requests,
        min_age_seconds=sp_min_age,
        max_file_bytes=20 * 1024 * 1024,
    )
    def listed(name: str) -> tuple[str, ...]:
        return tuple(item.strip() for item in environ.get(name, "").split(",") if item.strip())

    dashboard = DashboardSettings(
        admins=tuple(item.lower() for item in listed("DASHBOARD_ADMINS")),
        trust_easy_auth=_flag(environ.get("DASHBOARD_TRUST_EASY_AUTH", "false")),
        dev_user=environ.get("DASHBOARD_DEV_USER", "").strip(),
        frame_ancestors=listed("DASHBOARD_FRAME_ANCESTORS"),
        allowed_hosts=listed("DJANGO_ALLOWED_HOSTS"),
        csrf_trusted_origins=listed("CSRF_TRUSTED_ORIGINS"),
    )
    config = AppConfig(
        anthropic_api_key=_secret(environ, "ANTHROPIC_API_KEY"),
        claude_model=environ.get("CLAUDE_MODEL", "claude-sonnet-5-5").strip(),
        allow_real_invoices_to_llm=_flag(environ.get("ALLOW_REAL_INVOICES_TO_LLM", "false")),
        max_docs_per_run=max_docs,
        max_pipeline_docs_per_run=max_pipeline_docs,
        run_cost_cap_usd=cost_cap,
        low_confidence_threshold=threshold,
        tms_mode=tms_mode,
        tms_fixture_dirs=(base_dir / "data" / "fixtures" / "shipments", base_dir / "data" / "synthetic" / "shipments"),
        tms_max_writes_per_run=max_writes,
        tms_max_writes_per_day=max_writes_day,
        pipeline_phase=_phase(environ.get("PIPELINE_PHASE", "connect")),
        attach_require_approval=_flag(environ.get("ATTACH_REQUIRE_APPROVAL", "true")),
        held_recheck_days=held_days,
        held_recheck_hours=held_hours,
        manual_minutes_per_invoice=manual_minutes,
        turvo=turvo,
        sharepoint=sharepoint,
        dashboard=dashboard,
        database_url=_secret(environ, "DATABASE_URL"),
        django_secret_key=_secret(environ, "DJANGO_SECRET_KEY"),
        debug=_flag(environ.get("DJANGO_DEBUG", "false")),
        database_path=database_path,
        data_dir=base_dir / "data",
    )
    register_secret(config.anthropic_api_key)
    register_secret(config.django_secret_key)
    register_secret(config.database_url)
    register_secret(sharepoint.client_secret)
    for secret in (turvo.api_key, turvo.client_id, turvo.client_secret, turvo.username, turvo.password):
        register_secret(secret)
    return config


def require_llm_key(config: AppConfig) -> Secret:
    if config.anthropic_api_key is None:
        raise ConfigError(
            "ANTHROPIC_API_KEY is missing or still a placeholder. "
            "Copy .env.example to .env and paste your key there."
        )
    return config.anthropic_api_key
