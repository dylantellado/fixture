"""The api client for demo search (api_client.py), with httpx.post faked."""

import httpx
import pytest

import api_client
from api_client import ApiUnavailable, SearchApi, UnknownMailbox


def fake_post(monkeypatch, status=200, body=None, error=None):
    sent = []

    def post(url, json, timeout):
        sent.append({"url": url, "json": json})
        if error:
            raise error
        return httpx.Response(status, json=body if body is not None else {"results": [{"text": "hi"}]})
    monkeypatch.setattr(api_client.httpx, "post", post)
    return sent


def test_search_posts_to_the_api(monkeypatch):
    sent = fake_post(monkeypatch)
    assert SearchApi("http://api:8000/").search("user_01", "interview", 3) == [{"text": "hi"}]
    assert sent == [{"url": "http://api:8000/search", "json": {"user_id": "user_01", "query": "interview", "k": 3}}]


def test_unknown_mailbox(monkeypatch):
    fake_post(monkeypatch, status=400, body={"detail": "unknown user"})
    with pytest.raises(UnknownMailbox):
        SearchApi("http://api:8000").search("user_99", "x", 1)


@pytest.mark.parametrize("kwargs", [{"status": 503, "body": {"detail": "down"}}, {"body": {"nope": 1}},
                                    {"error": httpx.ConnectError("refused")}])
def test_api_problems_are_unavailable(monkeypatch, kwargs):
    fake_post(monkeypatch, **kwargs)
    with pytest.raises(ApiUnavailable):
        SearchApi("http://api:8000").search("user_01", "x", 1)
