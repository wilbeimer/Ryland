"""Check whether a resource URL is reachable.

YouTube watch and youtu.be links use the public oEmbed endpoint. Every other
http(s) URL is a GET that follows redirects. Any domain is accepted when the
response is ok. A dead result is final. An unknown result should be retried.
"""

import re
from dataclasses import dataclass
from typing import Literal
from urllib.parse import parse_qs, urlparse

import httpx

Outcome = Literal["ok", "dead", "unknown"]

OEMBED_URL = "https://www.youtube.com/oembed"
CHECK_TIMEOUT_SECONDS = 5.0
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
_YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com"}
_YOUTU_BE_HOSTS = {"youtu.be", "www.youtu.be"}


@dataclass(frozen=True)
class LinkStatus:
    """``ok`` is reachable, ``dead`` is gone, ``unknown`` should be retried."""

    outcome: Outcome
    url: str
    title: str | None = None

    @property
    def ok(self) -> bool:
        return self.outcome == "ok"


def youtube_video_id(url: str) -> str | None:
    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"}:
        return None
    host = (parsed.hostname or "").lower()
    if host in _YOUTU_BE_HOSTS:
        segment = parsed.path.strip("/").split("/", 1)[0]
        if _VIDEO_ID.fullmatch(segment):
            return segment
        return None
    if host in _YOUTUBE_HOSTS and parsed.path.rstrip("/") == "/watch":
        values = parse_qs(parsed.query).get("v", [])
        if values and _VIDEO_ID.fullmatch(values[0]):
            return values[0]
    return None


def canonical_resource_url(url: str) -> str:
    """Normalize a YouTube watch/short link to ``youtube.com/watch?v=<id>``."""
    stripped = url.strip()
    video_id = youtube_video_id(stripped)
    if video_id is None:
        return stripped
    return f"https://www.youtube.com/watch?v={video_id}"


def _request_headers() -> dict[str, str]:
    return {"User-Agent": USER_AGENT}


def _http_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme in {"http", "https"} and bool(parsed.hostname)


def _http_outcome(status_code: int) -> Outcome:
    """2xx/3xx is ok. 404 and 410 are dead. 403, 408, 429, and 5xx are unknown."""
    if 200 <= status_code < 400:
        return "ok"
    if status_code in {404, 410}:
        return "dead"
    if status_code in {403, 408, 429} or status_code >= 500:
        return "unknown"
    if 400 <= status_code < 500:
        return "dead"
    return "unknown"


def _oembed_outcome(status_code: int) -> Outcome:
    """oEmbed 200 is ok. 400, 404, and 410 mean the video is gone.

    401 is unknown, not ok. YouTube uses 401 both when embedding is disabled
    and when the video is private, so treating it as ok would let a private
    video into the usable catalog. Leave it unchecked and retry later.
    """
    if status_code == 200:
        return "ok"
    if status_code in {400, 404, 410}:
        return "dead"
    if status_code in {401, 403, 408, 429} or status_code >= 500:
        return "unknown"
    return "unknown"


def _oembed_title(response: httpx.Response) -> str | None:
    try:
        payload = response.json()
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    title = payload.get("title")
    if not isinstance(title, str):
        return None
    stripped = title.strip()
    return stripped or None


def check_link(url: str) -> LinkStatus:
    """Classify ``url`` as ok, dead, or unknown.

    Unknown covers 401 from YouTube oEmbed, 403, 408, 429, 5xx, timeouts,
    and connection errors. Callers should leave those rows unchecked so a
    later pass can retry. A YouTube title is included only when oEmbed
    returns 200. An oEmbed 401 is unknown because it covers both private
    videos and videos with embedding disabled.
    """
    canonical = canonical_resource_url(url)
    if not _http_url(canonical):
        return LinkStatus(outcome="dead", url=canonical)
    try:
        if youtube_video_id(canonical):
            response = httpx.get(
                OEMBED_URL,
                params={"url": canonical, "format": "json"},
                headers=_request_headers(),
                timeout=CHECK_TIMEOUT_SECONDS,
                follow_redirects=True,
            )
            outcome = _oembed_outcome(response.status_code)
            title = _oembed_title(response) if response.status_code == 200 else None
            return LinkStatus(outcome=outcome, url=canonical, title=title)
        response = httpx.get(
            canonical,
            headers=_request_headers(),
            timeout=CHECK_TIMEOUT_SECONDS,
            follow_redirects=True,
        )
        return LinkStatus(outcome=_http_outcome(response.status_code), url=canonical)
    except httpx.HTTPError:
        return LinkStatus(outcome="unknown", url=canonical)
