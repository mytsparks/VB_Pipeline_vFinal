"""The two checks behind the status banner. Each one sends a real request and says what came back.

Claude is checked by asking the API about the configured model. That needs a valid key and costs nothing.
Turvo is checked by signing in and making one read request. Messages never include keys or tokens.
"""
import time
from concurrent.futures import ThreadPoolExecutor

import anthropic

from tms.base import TmsError
from tms.factory import get_tms_client

TIMEOUT_SECONDS = 25


def timed(check) -> dict:
    started = time.monotonic()
    try:
        detail = check()
        result = {"ok": True, "detail": detail}
    except Exception as exc:  # the banner must always get an answer
        result = {"ok": False, "detail": str(exc)[:200] or type(exc).__name__}
    result["ms"] = int((time.monotonic() - started) * 1000)
    return result


def check_claude(config) -> str:
    if config.anthropic_api_key is None:
        raise RuntimeError("No Claude API key is set.")
    client = anthropic.Anthropic(api_key=config.anthropic_api_key.reveal(), max_retries=0, timeout=15.0)
    try:
        client.models.retrieve(config.claude_model)
    except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as exc:
        raise RuntimeError(f"The Claude API rejected the key ({exc.status_code}).") from exc
    except anthropic.NotFoundError as exc:
        raise RuntimeError(f"The model {config.claude_model} is not available to this key.") from exc
    except anthropic.APIConnectionError as exc:
        raise RuntimeError("Could not reach the Claude API.") from exc
    except anthropic.APIStatusError as exc:
        raise RuntimeError(f"The Claude API returned {exc.status_code}.") from exc
    return f"Connected, model {config.claude_model} is available"


def check_turvo(config) -> str:
    try:
        return get_tms_client(config).check()
    except (TmsError, ValueError) as exc:
        raise RuntimeError(str(exc)) from exc


def check_all(config) -> dict:
    """Both checks at the same time, so the banner waits for the slower one instead of the sum."""
    with ThreadPoolExecutor(max_workers=2) as pool:
        claude = pool.submit(timed, lambda: check_claude(config))
        turvo = pool.submit(timed, lambda: check_turvo(config))
        results = {}
        for name, future in (("claude", claude), ("turvo", turvo)):
            try:
                results[name] = future.result(timeout=TIMEOUT_SECONDS)
            except Exception:
                results[name] = {"ok": False, "detail": "The check took too long.", "ms": TIMEOUT_SECONDS * 1000}
    return results
