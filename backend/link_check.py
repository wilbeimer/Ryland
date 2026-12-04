"""Check whether a resource URL is reachable.

YouTube watch and youtu.be links use the public oEmbed endpoint. Every other
http(s) URL is a GET that follows redirects. Any domain is accepted when the
response is 2xx or 3xx.
"""

import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse

import httpx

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
    ok: bool
    url: str
    title: str | None = None
    checked: bool = True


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


def _status_ok(status_code: int) -> bool:
    return 200 <= status_code < 400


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
    """Return whether ``url`` is reachable, plus a YouTube title when oEmbed has one.

    Transport failures are not ok and are left unchecked so a later pass can retry.
    An HTTP response, including 404, counts as checked.
    """
    canonical = canonical_resource_url(url)
    if not _http_url(canonical):
        return LinkStatus(ok=False, url=canonical, checked=True)
    try:
        if youtube_video_id(canonical):
            response = httpx.get(
                OEMBED_URL,
                params={"url": canonical, "format": "json"},
                headers=_request_headers(),
                timeout=CHECK_TIMEOUT_SECONDS,
                follow_redirects=True,
            )
            ok = response.status_code == 200
            title = _oembed_title(response) if ok else None
            return LinkStatus(ok=ok, url=canonical, title=title, checked=True)
        response = httpx.get(
            canonical,
            headers=_request_headers(),
            timeout=CHECK_TIMEOUT_SECONDS,
            follow_redirects=True,
        )
        return LinkStatus(
            ok=_status_ok(response.status_code),
            url=canonical,
            checked=True,
        )
    except httpx.HTTPError:
        return LinkStatus(ok=False, url=canonical, checked=False)
