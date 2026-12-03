"""Search a demo mailbox through the api's POST /search (demo mode's search_emails).

The api searches one user's ChromaDB collection only (README "Data contract" →
"API"), so the chat can never see another mailbox than the one in the request.
"""

import httpx

TIMEOUT_SECONDS = 20


class ApiUnavailable(Exception):
    """The api can't be reached or can't search right now (the chat returns 503)."""


class UnknownMailbox(Exception):
    """The api has no collection for this mailbox (its 400 "unknown user")."""


class SearchApi:
    def __init__(self, base_url: str, timeout: float = TIMEOUT_SECONDS):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def search(self, user_id: str, query: str, k: int) -> list[dict]:
        """The api's results: [{"text", "score", "metadata": {...}}], best first."""
        try:
            response = httpx.post(f"{self.base_url}/search", json={"user_id": user_id, "query": query, "k": k},
                                  timeout=self.timeout)
        except httpx.HTTPError as error:
            raise ApiUnavailable(f"can't reach the api ({type(error).__name__})") from error
        if response.status_code == 400:
            raise UnknownMailbox("unknown mailbox")
        if response.status_code != 200:
            raise ApiUnavailable(f"the api returned {response.status_code}")
        try:
            return list(response.json()["results"])
        except (ValueError, KeyError, TypeError) as error:
            raise ApiUnavailable("the api's answer was not valid") from error
