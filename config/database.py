"""Turns a DATABASE_URL into a Django database entry, so no extra package is needed."""
from urllib.parse import parse_qs, unquote, urlparse

from config.env import ConfigError

SUPPORTED_SCHEMES = {"postgres": "django.db.backends.postgresql", "postgresql": "django.db.backends.postgresql"}


def database_from_url(url: str) -> dict:
    parsed = urlparse(url)
    engine = SUPPORTED_SCHEMES.get(parsed.scheme)
    if engine is None:
        raise ConfigError("DATABASE_URL must start with postgresql:// (or postgres://).")
    name = unquote(parsed.path.lstrip("/"))
    if not parsed.hostname or not name:
        raise ConfigError("DATABASE_URL needs a host and a database name, for example postgresql://user:password@host:5432/dbname.")
    options = {key: values[-1] for key, values in parse_qs(parsed.query).items() if key in {"sslmode", "connect_timeout"}}
    return {
        "ENGINE": engine,
        "NAME": name,
        "USER": unquote(parsed.username or ""),
        "PASSWORD": unquote(parsed.password or ""),
        "HOST": parsed.hostname,
        "PORT": str(parsed.port or 5432),
        "OPTIONS": options,
        "CONN_MAX_AGE": 0,
    }
