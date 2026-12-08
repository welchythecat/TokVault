"""TikTok URL validation, normalisation and short-link resolution.

Supported inputs
----------------
* https://www.tiktok.com/@user/video/ID
* https://www.tiktok.com/@user/photo/ID
* https://m.tiktok.com/@user/video/ID  (and /photo/)
* https://vm.tiktok.com/CODE/, https://vt.tiktok.com/CODE/, https://www.tiktok.com/t/CODE/
* URLs carrying tracking query parameters (utm_*, _r, _t, share_* ...)

Short links are resolved with an HTTP HEAD/GET that does *not* follow redirects, so
the Location header yields the canonical URL without downloading a page.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

# TikTok post IDs are 19-digit numbers (snowflake-like). Accept 15-22 digits to be
# tolerant of future changes while staying far away from ordinary words.
POST_ID_RE = re.compile(r"^\d{15,22}$")
USERNAME_RE = re.compile(r"^@?([A-Za-z0-9._]{1,30})$")

CANONICAL_HOSTS = {"tiktok.com", "www.tiktok.com"}
SHORT_HOSTS = {"vm.tiktok.com", "vt.tiktok.com"}
SHORT_PATH_HOSTS = {"tiktok.com", "www.tiktok.com", "m.tiktok.com"}
ALLOWED_HOSTS = CANONICAL_HOSTS | SHORT_HOSTS | {"m.tiktok.com"}

# Query parameters that carry no meaning for the archive.
TRACKING_PARAMS = {
    "_r", "_t", "_d", "checksum", "share_id", "share_app_id", "share_link_id",
    "share_item_id", "share_iid", "share_from", "share_medium", "share_plat",
    "share_form", "share_region", "share_tag", "share_session_id", "share_time",
    "tt_from", "u_code", "user_id", "sec_uid", "preview_pb", "link_source",
    "source", "sender_device", "sender_web_id", "is_copy_url", "is_from_webapp",
    "sender_uid", "utm_source", "utm_medium", "utm_campaign", "utm_term",
    "utm_content", "refer", "refer_url", "lang", "enter_from", "enter_method",
    "q", "t",
}

SHORT_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{4,40}$")

# Direct canonical paths: /@user/(video|photo)/ID  -- optionally with a trailing slash.
_CANONICAL_PATH_RE = re.compile(
    r"^/@(?P<username>[A-Za-z0-9._]{1,30})/(?P<kind>video|photo)/(?P<post_id>\d{15,22})/?$"
)
# ID-only paths: /v/ID, /video/ID, /photo/ID  (used by some share links)
_BARE_PATH_RE = re.compile(r"^/(?:v|video|photo)/(?P<post_id>\d{15,22})/?$")
# Short-link paths: /t/CODE (on tiktok.com) or /CODE (on vm./vt. hosts)
_SHORT_T_PATH_RE = re.compile(r"^/t/(?P<code>[A-Za-z0-9_-]{4,40})/?$")
_SHORT_ROOT_PATH_RE = re.compile(r"^/(?P<code>[A-Za-z0-9_-]{4,40})/?$")


class TikTokURLError(ValueError):
    """Raised when a URL is not a usable public TikTok post URL."""


@dataclass(frozen=True)
class ParsedTikTokURL:
    """A normalised reference to a TikTok post."""

    post_id: str
    username: str | None  # may be absent for short links until resolved
    kind: str  # "video" or "photo" -- the path form the URL used
    canonical_url: str  # always the /video/ form, which TikTok serves for both kinds
    input_url: str
    was_short_link: bool = False


def _clean_input(raw: str) -> str:
    url = (raw or "").strip()
    # Users often paste text such as:  "Check this out https://vm.tiktok.com/abc/ via TikTok"
    match = re.search(r"https?://\S+", url)
    if match:
        url = match.group(0).rstrip(".,;:!?)'\"")
    if not url:
        raise TikTokURLError("Please paste a TikTok URL.")
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", url):
        url = "https://" + url.lstrip("/")
    return url


def _strip_tracking(query: str) -> str:
    kept = [(k, v) for k, v in parse_qsl(query, keep_blank_values=False) if k not in TRACKING_PARAMS]
    return urlencode(kept)


def parse_tiktok_url(raw: str) -> ParsedTikTokURL:
    """Validate and normalise a TikTok post URL.

    Raises TikTokURLError for anything that is not a recognisable post URL. Short
    links are returned with ``post_id=""`` and must be resolved with
    :func:`resolve_short_link` before use.
    """
    url = _clean_input(raw)
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise TikTokURLError("Only http(s) TikTok URLs are supported.")
    host = (parts.hostname or "").lower()
    if host not in ALLOWED_HOSTS:
        raise TikTokURLError("That is not a TikTok URL. Supported hosts: tiktok.com, vm.tiktok.com, vt.tiktok.com, m.tiktok.com.")

    path = parts.path or "/"
    query = _strip_tracking(parts.query)

    # vm./vt. short links
    if host in SHORT_HOSTS:
        m = _SHORT_ROOT_PATH_RE.match(path)
        if not m:
            raise TikTokURLError("That short link does not look like a TikTok post link.")
        return ParsedTikTokURL(
            post_id="",
            username=None,
            kind="video",
            canonical_url="",
            input_url=urlunsplit((scheme, host, path, query, "")),
            was_short_link=True,
        )

    # tiktok.com/t/CODE short links
    m = _SHORT_T_PATH_RE.match(path)
    if m and host in SHORT_PATH_HOSTS:
        return ParsedTikTokURL(
            post_id="",
            username=None,
            kind="video",
            canonical_url="",
            input_url=urlunsplit((scheme, host, path, query, "")),
            was_short_link=True,
        )

    m = _CANONICAL_PATH_RE.match(path)
    if m:
        username = m.group("username")
        kind = m.group("kind")
        post_id = m.group("post_id")
        return ParsedTikTokURL(
            post_id=post_id,
            username=username,
            kind=kind,
            canonical_url=build_canonical_url(username, post_id),
            input_url=urlunsplit((scheme, host, path, query, "")),
        )

    m = _BARE_PATH_RE.match(path)
    if m:
        post_id = m.group("post_id")
        kind = "photo" if path.startswith("/photo/") else "video"
        return ParsedTikTokURL(
            post_id=post_id,
            username=None,
            kind=kind,
            canonical_url=build_canonical_url(None, post_id),
            input_url=urlunsplit((scheme, host, path, query, "")),
        )

    if path in ("", "/") or path.lower().startswith("/@") and re.match(r"^/@[^/]+/?$", path):
        raise TikTokURLError("That looks like a profile link. Paste a link to a specific video or photo post.")
    if path.lower().startswith(("/search", "/tag/", "/music/", "/discover", "/foryou", "/following", "/explore")):
        raise TikTokURLError("Only direct post links can be archived. Paste a link to a specific video or photo post.")
    raise TikTokURLError("Could not find a post ID in that TikTok URL.")


def build_canonical_url(username: str | None, post_id: str) -> str:
    """Return the canonical /video/ URL. TikTok serves photo posts on this path too."""
    if username:
        return f"https://www.tiktok.com/@{username}/video/{post_id}"
    return f"https://www.tiktok.com/video/{post_id}"


def is_short_link(parsed: ParsedTikTokURL) -> bool:
    return parsed.was_short_link and not parsed.post_id


def resolve_short_link(
    parsed: ParsedTikTokURL,
    *,
    user_agent: str = "TokVault/0.1 (+https://tokvault.example; preservation bot)",
    timeout: float = 15.0,
    transport: httpx.BaseTransport | None = None,
) -> ParsedTikTokURL:
    """Follow a short link (without following the redirect) and return the canonical post URL.

    ``transport`` lets tests inject a mock transport; production leaves it as None.
    """
    if not is_short_link(parsed):
        return parsed

    last_error: Exception | None = None
    for method in ("HEAD", "GET"):
        try:
            with httpx.Client(
                follow_redirects=False,
                timeout=timeout,
                transport=transport,
                headers={"User-Agent": user_agent, "Accept": "text/html,*/*"},
            ) as client:
                response = client.request(method, parsed.input_url)
            location = response.headers.get("location")
            if not location:
                if response.status_code in (301, 302, 303, 307, 308):
                    raise TikTokURLError("The short link did not point anywhere.")
                continue
            target = httpx.URL(parsed.input_url).join(location)
            resolved = parse_tiktok_url(str(target))
            if not resolved.post_id:
                # A short link that resolves to another short link: follow once more.
                resolved = resolve_short_link(resolved, user_agent=user_agent, timeout=timeout, transport=transport)
            if not resolved.post_id:
                raise TikTokURLError("The short link did not resolve to a post.")
            return ParsedTikTokURL(
                post_id=resolved.post_id,
                username=resolved.username,
                kind=resolved.kind,
                canonical_url=resolved.canonical_url,
                input_url=parsed.input_url,
                was_short_link=True,
            )
        except TikTokURLError:
            raise
        except httpx.HTTPError as exc:  # network-level failure, try the next method
            last_error = exc
            continue

    raise TikTokURLError(f"Could not resolve the short link{f': {last_error}' if last_error else '.'}")


def parse_username(raw: str) -> str:
    """Normalise a username (with or without @) or a profile URL to a bare username."""
    value = (raw or "").strip()
    if "tiktok.com" in value.lower():
        try:
            path = urlsplit(_clean_input(value)).path
        except TikTokURLError:
            path = ""
        m = re.match(r"^/@?([A-Za-z0-9._]{1,30})/?$", path)
        if m:
            return m.group(1)
        raise TikTokURLError("That is not a TikTok profile URL.")
    m = USERNAME_RE.match(value)
    if not m:
        raise TikTokURLError("Invalid TikTok username.")
    return m.group(1)
