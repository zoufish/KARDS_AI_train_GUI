"""Thread-safe client for the simulator's HTTP API."""

from __future__ import annotations

import json
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import ProxyHandler, Request, build_opener


class KardsHttpError(RuntimeError):
    """The simulator rejected a request or remained unreachable."""


class KardsHttpClient:
    """Same-session requests serialize; independent sessions use independent locks.

    Never retry ``create_game`` or ``step``: either may already have changed server state.
    Only idempotent reads (and DELETE) use the bounded read retry policy.
    """

    def __init__(self, base_url: str = "http://127.0.0.1:8642", *, timeout: float = 15,
                 read_retries: int = 2, retry_delay: float = 0.1):
        parts = urlsplit(base_url.rstrip("/"))
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            raise ValueError("base_url must be an absolute http(s) URL")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.read_retries = read_retries
        self.retry_delay = retry_delay
        # The simulator is local; bypass environment HTTP proxies.
        self._opener = build_opener(ProxyHandler({}))
        self._guard = threading.Lock()
        self._locks: dict[str, threading.RLock] = {}
        self._active: dict[str, threading.Session] = {}

    def _url(self, path: str) -> str:
        return self.base_url + "/" + path.lstrip("/")

    def _reserve(self, session_id: str) -> threading.Lock:
        if not isinstance(session_id, str) or not session_id or "/" in session_id:
            raise ValueError("session_id must be a non-empty opaque identifier")
        with self._guard:
            lock = self._locks.setdefault(session_id, threading.Lock())
            # Another request may have finished waiting for this lock in the meantime.
            if not lock.acquire(blocking=False):
                self._active[session_id] = self._active.get(session_id, 0) + 1
                lock.acquire()
                self._active[session_id] -= 1
                if self._active[session_id] == 0:
                    del self._active[session_id]
                    del self._locks[session_id]
            return lock

    def _release(self, session_id: str, lock: threading.Lock) -> None:
        lock.release()
        with self._guard:
            if session_id not in self._active and self._locks.get(session_id) is lock:
                del self._locks[session_id]

    def _request(self, method: str, path: str, body: dict | None = None, *,
                 session_id: str | None = None, read: bool = False):
        lock = None
        try:
            if session_id is not None:
                lock = self._reserve(session_id)
            data = None if body is None else json.dumps(body, separators=(",", ":")).encode("utf-8")
            request = Request(self._url(path), data=data, method=method,
                              headers={"Content-Type": "application/json", "Connection": "close"})
            for attempt in range(self.read_retries + 1 if read else 1):
                try:
                    with self._opener.open(request, timeout=self.timeout) as response:
                        payload = json.loads(response.read().decode("utf-8"))
                    if not isinstance(payload, dict):
                        raise KardsHttpError(f"{method} {path}: response is not a JSON object")
                    return payload
                except HTTPError as error:
                    try:
                        detail = json.loads(error.read().decode("utf-8"))
                    except (ValueError, OSError):
                        detail = error.reason
                    raise KardsHttpError(f"{method} {path}: HTTP {error.code}: {detail}") from error
                except (URLError, TimeoutError, OSError, ValueError) as error:
                    if not read or attempt == self.read_retries:
                        raise KardsHttpError(f"{method} {path}: {error}") from error
                    time.sleep(self.retry_delay * (2 ** attempt))
        finally:
            if lock is not None and session_id is not None:
                self._release(session_id, lock)

    def health(self) -> dict:
        return self._request("GET", "", read=True)

    def create_game(self, seed: int, left_deck: str, right_deck: str) -> dict:
        if type(seed) is not int:
            raise TypeError("seed must be an integer")
        if not all(isinstance(deck, str) and deck.strip() for deck in (left_deck, right_deck)):
            raise ValueError("left_deck and right_deck must be non-empty")
        return self._request("POST", "games", {"seed": seed, "leftDeck": left_deck, "rightDeck": right_deck})

    @staticmethod
    def _game_path(session_id: str, suffix: str = "") -> str:
        return "games/" + quote(session_id, safe="") + suffix

    def get_state(self, session_id: str) -> dict:
        return self._request("GET", self._game_path(session_id, "/state"), session_id=session_id, read=True)

    def get_legal(self, session_id: str) -> dict:
        return self._request("GET", self._game_path(session_id, "/legal"), session_id=session_id, read=True)

    def get_decks(self) -> dict:
        return self._request("GET", "decks", read=True)

    def step(self, session_id: str, index: int) -> dict:
        # Deliberately reject bool/float before encoding. Never retry this method.
        if type(index) is not int or isinstance(index, bool):
            raise ValueError("action index must be an integer")
        return self._request("POST", self._game_path(session_id, "/step"), {"index": index}, session_id=session_id)

    def close_session(self, session_id: str) -> None:
        self._request("DELETE", self._game_path(session_id), session_id=session_id, read=True)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False
