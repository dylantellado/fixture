"""Tests for drafter_client.py and tracker_client.py: what reaches the services and how every kind
of failure becomes the one exception the web app handles (DrafterUnavailable, TrackerUnavailable).

The other tests replace these clients' functions with fakes; here httpx itself is faked, so the
clients' own code runs. Nothing is sent over the network.
"""

import httpx
import pytest

import drafter_client
import tracker_client

# conftest.py replaces rules_defaults with a fake for every test; keep the real one to test it here.
REAL_RULES_DEFAULTS = drafter_client.rules_defaults


class FakeHttp:
    """Stands in for httpx.post / httpx.get / httpx.request: records each call, returns a canned answer."""

    def __init__(self, status=200, body=None, text=None, error=None):
        self.status, self.body, self.text, self.error = status, body, text, error
        self.calls = []

    def respond(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        if self.error:
            raise self.error
        request = httpx.Request(method, url)
        if self.text is not None:
            return httpx.Response(self.status, text=self.text, request=request)
        return httpx.Response(self.status, json=self.body if self.body is not None else {}, request=request)

    def post(self, url, **kwargs):
        return self.respond("POST", url, **kwargs)

    def get(self, url, **kwargs):
        return self.respond("GET", url, **kwargs)

    def request(self, method, url, **kwargs):
        return self.respond(method, url, **kwargs)


@pytest.fixture
def http(monkeypatch):
    """Install a FakeHttp; tests change its answer before calling a client."""
    fake = FakeHttp()
    monkeypatch.setattr(httpx, "post", fake.post)
    monkeypatch.setattr(httpx, "get", fake.get)
    monkeypatch.setattr(httpx, "request", fake.request)
    drafter_client._defaults.update(value=None, fetched=0.0)  # no cached defaults from another test
    return fake


FAILURES = [
    (dict(error=httpx.ConnectError("refused")), "ConnectError"),          # service down
    (dict(error=httpx.ReadTimeout("slow")), "ReadTimeout"),               # Gemini took too long
    (dict(status=503, body={"detail": "busy"}), "returned 503"),          # service error
    (dict(status=200, text="<html>proxy error</html>"), "not JSON"),      # something else answered
]


# --- drafter_client -------------------------------------------------------------------------------

def test_draft_posts_the_payload_and_returns_the_answer(http):
    http.body = {"status": "drafted", "draft": "Tuesday 3pm works."}
    assert drafter_client.draft({"thread": []}) == {"status": "drafted", "draft": "Tuesday 3pm works."}
    call = http.calls[0]
    assert call["url"].endswith("/draft") and call["json"] == {"thread": []}
    assert call["timeout"] == drafter_client.DRAFT_TIMEOUT  # long enough for Gemini and a retry


@pytest.mark.parametrize("answer, message", FAILURES, ids=["down", "timeout", "http-error", "not-json"])
def test_draft_failures_become_drafter_unavailable(http, answer, message):
    vars(http).update(answer)
    with pytest.raises(drafter_client.DrafterUnavailable, match=message):
        drafter_client.draft({"thread": []})


@pytest.mark.parametrize("answer, message", FAILURES, ids=["down", "timeout", "http-error", "not-json"])
def test_rules_calls_fail_the_same_way(http, answer, message):
    vars(http).update(answer)
    with pytest.raises(drafter_client.DrafterUnavailable, match=message):
        drafter_client.validate_rules({"buffer_minutes": 10})


def test_validate_rules_sends_the_rules_under_rules(http):
    http.body = {"valid": True, "errors": []}
    assert drafter_client.validate_rules({"buffer_minutes": 10})["valid"] is True
    assert http.calls[0]["method"] == "POST" and http.calls[0]["url"].endswith("/rules/validate")
    assert http.calls[0]["json"] == {"rules": {"buffer_minutes": 10}}


def test_rules_defaults_are_cached_then_fetched_again(http, monkeypatch):
    http.body = {"rules_version": "2.0+abc"}
    clock = {"now": 1000.0}
    monkeypatch.setattr(drafter_client.time, "monotonic", lambda: clock["now"])
    assert REAL_RULES_DEFAULTS() == {"rules_version": "2.0+abc"}
    REAL_RULES_DEFAULTS()
    assert len(http.calls) == 1  # the settings page doesn't ask the drafter on every load
    clock["now"] += drafter_client.DEFAULTS_CACHE_SECONDS + 1
    REAL_RULES_DEFAULTS()
    assert len(http.calls) == 2  # a new drafter release is picked up after a few minutes


def test_a_failed_defaults_call_is_not_cached(http):
    http.error = httpx.ConnectError("refused")
    with pytest.raises(drafter_client.DrafterUnavailable):
        REAL_RULES_DEFAULTS()
    http.error, http.body = None, {"rules_version": "2.0+abc"}
    assert REAL_RULES_DEFAULTS() == {"rules_version": "2.0+abc"}


# --- tracker_client -------------------------------------------------------------------------------

def test_track_posts_the_payload_and_returns_the_answer(http):
    http.body = {"status": "ok", "stage": "waiting_on_them"}
    assert tracker_client.track({"thread": []})["stage"] == "waiting_on_them"
    assert http.calls[0]["url"].endswith("/track") and http.calls[0]["timeout"] == tracker_client.TRACK_TIMEOUT


@pytest.mark.parametrize("answer, message", FAILURES, ids=["down", "timeout", "http-error", "not-json"])
def test_track_failures_become_tracker_unavailable(http, answer, message):
    vars(http).update(answer)
    with pytest.raises(tracker_client.TrackerUnavailable, match=message):
        tracker_client.track({"thread": []})


def test_tracker_health(http):
    http.body = {"status": "ok", "model": "gemini-3.8-flash", "rules_check": "rules_v2"}
    assert tracker_client.health()["rules_check"] == "rules_v2"
    assert http.calls[0]["timeout"] == tracker_client.HEALTH_TIMEOUT  # short: the dashboard waits on it


@pytest.mark.parametrize("answer", [a for a, _ in FAILURES], ids=["down", "timeout", "http-error", "not-json"])
def test_tracker_health_failures_become_tracker_unavailable(http, answer):
    vars(http).update(answer)
    with pytest.raises(tracker_client.TrackerUnavailable):
        tracker_client.health()
