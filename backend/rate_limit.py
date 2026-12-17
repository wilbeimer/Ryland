"""In-process limits for auth routes. One API worker; no Redis."""

import os
import threading
import time

from fastapi import HTTPException, Request

AUTH_RATE_LIMIT_DETAIL = "Too many attempts. Try again shortly."
_DEFAULT_LIMIT = 30
_DEFAULT_WINDOW_SECONDS = 60
_lock = threading.Lock()
_windows: dict[str, tuple[float, int]] = {}


def reset_auth_rate_limits() -> None:
    with _lock:
        _windows.clear()


def _positive_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    if value < 1:
        return default
    return value


def _client_ip(request: Request) -> str:
    """Address used as the rate-limit key.

    Railway's proxy sets ``X-Forwarded-For`` to the connecting client, so the
    first address in that header is the client. Local dev and the test client
    omit the header and use the socket peer.
    """
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        first = forwarded.split(",")[0].strip()
        if first and len(first) <= 128:
            return first
    if request.client is not None and request.client.host:
        return request.client.host
    return "unknown"


def enforce_auth_rate_limit(request: Request, bucket: str) -> None:
    """Raise 429 when this client exceeds the window for one auth route."""
    limit = _positive_int("AUTH_RATE_LIMIT", _DEFAULT_LIMIT)
    window = _positive_int("AUTH_RATE_WINDOW_SECONDS", _DEFAULT_WINDOW_SECONDS)
    now = time.monotonic()
    key = f"{bucket}:{_client_ip(request)}"
    with _lock:
        if len(_windows) > 1024:
            stale = [
                item
                for item, (started, _) in _windows.items()
                if now - started >= window
            ]
            for item in stale:
                del _windows[item]
        started, count = _windows.get(key, (now, 0))
        if now - started >= window:
            started, count = now, 0
        count += 1
        _windows[key] = (started, count)
    if count > limit:
        raise HTTPException(status_code=429, detail=AUTH_RATE_LIMIT_DETAIL)
