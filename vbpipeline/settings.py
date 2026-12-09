import secrets
from pathlib import Path

from config.database import database_from_url
from config.env import load_config

BASE_DIR = Path(__file__).resolve().parent.parent

# Validated application settings. Secrets inside are wrapped so they never print.
APP = load_config(BASE_DIR)

# The CLI prototype has no sessions or GUI, so a missing key gets a throwaway
# per-process value. Set DJANGO_SECRET_KEY before the audit GUI is built.
SECRET_KEY = APP.django_secret_key.reveal() if APP.django_secret_key else secrets.token_urlsafe(50)
DEBUG = APP.debug
ALLOWED_HOSTS = list(APP.dashboard.allowed_hosts) or (["localhost", "127.0.0.1"] if DEBUG else [])

INSTALLED_APPS = [
    "config",
    "intake",
    "extraction",
    "matching",
    "processing",
    "reporting",
    "pipeline",
    "dashboard",
]

# DATABASE_URL (PostgreSQL) is used when set, which is how the hosted job connects. Otherwise SQLite.
if APP.database_url:
    DATABASES = {"default": database_from_url(APP.database_url.reveal())}
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": APP.database_path,
        }
    }
    APP.database_path.parent.mkdir(parents=True, exist_ok=True)

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
USE_TZ = True
TIME_ZONE = "UTC"

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {"redact": {"()": "config.logging.RedactingFilter"}},
    "formatters": {"plain": {"format": "%(levelname)s %(name)s %(message)s"}},
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "filters": ["redact"],
            "formatter": "plain",
        }
    },
    "root": {"handlers": ["console"], "level": "INFO"},
    "loggers": {"httpx": {"level": "WARNING"}, "httpx2": {"level": "WARNING"}},
}


# Web dashboard. The page sits behind Azure sign-in, so Django itself has no users or sessions.
ROOT_URLCONF = "vbpipeline.urls"
WSGI_APPLICATION = "vbpipeline.wsgi.application"
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "dashboard.middleware.FrameAncestorsMiddleware",
]
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {"context_processors": ["django.template.context_processors.request"]},
    }
]
CSRF_TRUSTED_ORIGINS = list(APP.dashboard.csrf_trusted_origins)
if not DEBUG:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    CSRF_COOKIE_SECURE = True
    # The page may be shown in a frame on the SharePoint site, and a framed page needs a cross-site cookie.
    CSRF_COOKIE_SAMESITE = "None" if APP.dashboard.frame_ancestors else "Lax"
