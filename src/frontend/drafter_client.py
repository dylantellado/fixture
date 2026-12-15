"""Calls to the Fixture drafter (src/drafter), which drafts a reply to one email
and owns the rules format: its defaults and validation.

All HTTP calls to the drafter live here, so tests can replace them with fakes.
Email text goes out in the request body only; it is never logged here.
"""

import os
import threading
import time

import httpx

# Where the drafter runs. Docker sets DRAFTER_URL=http://drafter:8003.
DRAFTER_URL = os.environ.get("DRAFTER_URL", "http://localhost:8003")

# Gemini, maybe a retry, and maybe a classifier call (which alone can take classifier_client's
# CLASSIFY_TIMEOUT): allow just under the load balancer's 180 s (deploy/k8s/frontend.yaml).
DRAFT_TIMEOUT = 170
RULES_TIMEOUT = 10  # the rules endpoints call no model
DEFAULTS_CACHE_SECONDS = 300  # the default rules change only with a drafter release


class DrafterUnavailable(Exception):
    """The drafter couldn't be reached or answered with an HTTP error."""


def draft(payload: dict) -> dict:
    """POST /draft. Returns the drafter's response (it has a "status"). Raises DrafterUnavailable."""
    try:
        response = httpx.post(f"{DRAFTER_URL}/draft", json=payload, timeout=DRAFT_TIMEOUT)
    except httpx.HTTPError as e:
        raise DrafterUnavailable(type(e).__name__) from e
    if response.status_code != 200:
        raise DrafterUnavailable(f"drafter returned {response.status_code}")
    try:
        return response.json()
    except ValueError as e:
        raise DrafterUnavailable("drafter answer is not JSON") from e


def _call(method: str, path: str, **kwargs) -> dict:
    try:
        response = httpx.request(method, f"{DRAFTER_URL}{path}", timeout=RULES_TIMEOUT, **kwargs)
    except httpx.HTTPError as e:
        raise DrafterUnavailable(type(e).__name__) from e
    if response.status_code != 200:
        raise DrafterUnavailable(f"drafter returned {response.status_code}")
    try:
        return response.json()
    except ValueError as e:
        raise DrafterUnavailable("drafter answer is not JSON") from e


_defaults: dict = {"value": None, "fetched": 0.0}
_defaults_lock = threading.Lock()


def rules_defaults() -> dict:
    """GET /rules/defaults: {"rules_version", "rules", "description", "limits", "tiers", ...}.

    Cached for a few minutes. Raises DrafterUnavailable.
    """
    with _defaults_lock:
        if _defaults["value"] and time.monotonic() - _defaults["fetched"] < DEFAULTS_CACHE_SECONDS:
            return _defaults["value"]
    value = _call("GET", "/rules/defaults")
    with _defaults_lock:
        _defaults.update(value=value, fetched=time.monotonic())
    return value


def validate_rules(rules: dict) -> dict:
    """POST /rules/validate: {"valid", "errors": [{"field", "message"}], "rules" (canonical, to store),
    "effective", "rules_version", "description"}. Raises DrafterUnavailable."""
    return _call("POST", "/rules/validate", json={"rules": rules})
