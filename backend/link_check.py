"""Check whether a resource URL is reachable.

YouTube watch and youtu.be links use the public oEmbed endpoint. Every other
http(s) URL is a GET that follows redirects. Any domain is accepted when the
response is ok. A dead result is final. An unknown result should be retried.

Agent-submitted URLs use ``check_suggested_link``, which also refuses
credentials, private addresses, and redirect hops onto those addresses.
"""

import ipaddress
import re
import socket
import time
from dataclasses import dataclass
from typing import Literal
from urllib.parse import parse_qs, urljoin, urlparse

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


_SUGGEST_TIMEOUT_SECONDS = 10.0
_SUGGEST_MAX_REDIRECTS = 5
_SUGGEST_MAX_BODY_BYTES = 256 * 1024
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
# Whole path segments only. "accounts/login" matches because "login" is a segment.
_LOGIN_PATH_SEGMENTS = frozenset(
    {"login", "signin", "sign-in", "sign_in", "auth", "sso"}
)
_HTML_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_NOT_FOUND_TITLE = re.compile(
    r"^(?:page not found|not found)(?:\b.*)?$|^(?:404)\b",
    re.IGNORECASE,
)


def is_youtube_video_id(value: str) -> bool:
    """True when ``value`` is a bare 11-character YouTube id, not a URL."""
    return _VIDEO_ID.fullmatch(value) is not None


def _blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _host_is_public(hostname: str) -> bool:
    try:
        infos = socket.getaddrinfo(hostname, None)
    except socket.gaierror:
        return False
    if not infos:
        return False
    for info in infos:
        try:
            address = ipaddress.ip_address(info[4][0])
        except ValueError:
            return False
        if _blocked_ip(address):
            return False
    return True


def _suggested_url_is_safe(url: str) -> bool:
    """http(s) only, no credentials, and every resolved address is public."""
    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    return _host_is_public(parsed.hostname)


def _html_title(body: bytes) -> str:
    text = body.decode("utf-8", errors="replace")
    match = _HTML_TITLE.search(text)
    if match is None:
        return ""
    return re.sub(r"\s+", " ", match.group(1)).strip()


def _read_capped(response: httpx.Response, limit: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    for chunk in response.iter_bytes():
        if not chunk:
            continue
        room = limit - total
        if room <= 0:
            break
        piece = chunk[:room]
        chunks.append(piece)
        total += len(piece)
        if total >= limit:
            break
    return b"".join(chunks)


def _path_segments(url: str) -> list[str]:
    return [part.casefold() for part in urlparse(url).path.split("/") if part]


def _is_soft_404_title(title: str) -> bool:
    """True when the title itself is a not-found page, not a lesson about one.

    ``404`` counts as its own leading token (``404 Not Found``). ``not found``
    and ``page not found`` count only when the title starts with that phrase.
    """
    folded = re.sub(r"\s+", " ", title).strip().casefold()
    if not folded:
        return False
    if _NOT_FOUND_TITLE.match(folded):
        return True
    tokens = re.findall(r"[a-z0-9]+", folded)
    return (
        bool(tokens)
        and all(token in {"404", "error", "page", "not", "found"} for token in tokens)
        and "404" in tokens
    )


def _soft_dead(original_url: str, final_url: str, body: bytes) -> bool:
    """A login wall is a login segment the redirect added, not one already there.

    ``/en/stable/topics/auth/`` redirecting to ``/en/5.1/topics/auth/`` stays ok.
    A hop that introduces ``login`` or ``accounts/login`` does not.
    """
    added = set(_path_segments(final_url)) - set(_path_segments(original_url))
    if added & _LOGIN_PATH_SEGMENTS:
        return True
    return _is_soft_404_title(_html_title(body))


def _fetch_suggested_page(url: str) -> LinkStatus:
    """GET ``url`` with a 10s budget, manual redirects, and a 256KB body cap."""
    deadline = time.monotonic() + _SUGGEST_TIMEOUT_SECONDS
    current = url
    for hop in range(_SUGGEST_MAX_REDIRECTS + 1):
        if not _suggested_url_is_safe(current):
            return LinkStatus(outcome="dead", url=current)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return LinkStatus(outcome="unknown", url=current)
        try:
            with httpx.stream(
                "GET",
                current,
                headers=_request_headers(),
                timeout=remaining,
                follow_redirects=False,
            ) as response:
                if response.status_code in _REDIRECT_STATUSES:
                    if hop == _SUGGEST_MAX_REDIRECTS:
                        return LinkStatus(outcome="dead", url=current)
                    location = response.headers.get("location")
                    if not location:
                        return LinkStatus(outcome="dead", url=current)
                    current = urljoin(current, location.strip())
                    continue
                outcome = _http_outcome(response.status_code)
                if outcome != "ok":
                    return LinkStatus(outcome=outcome, url=current)
                body = _read_capped(response, _SUGGEST_MAX_BODY_BYTES)
        except httpx.HTTPError:
            return LinkStatus(outcome="unknown", url=current)
        if _soft_dead(url, current, body):
            return LinkStatus(outcome="dead", url=current)
        return LinkStatus(outcome="ok", url=current)
    return LinkStatus(outcome="dead", url=current)


def check_suggested_link(url: str) -> LinkStatus:
    """Check an agent-submitted URL. Unsafe targets are dead, not retried.

    YouTube watch links still use oEmbed after the watch URL itself is
    accepted. Other URLs are fetched with manual redirects.
    """
    canonical = canonical_resource_url(url)
    if not _suggested_url_is_safe(canonical):
        return LinkStatus(outcome="dead", url=canonical)
    if youtube_video_id(canonical):
        return check_link(canonical)
    return _fetch_suggested_page(canonical)
