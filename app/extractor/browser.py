"""Headless-browser extractor, used only for routes TikTok refuses to serve to a plain
HTTP client but does render for a normal browser with no login: sound pages.

It drives a real Chromium through Playwright, lets the page's own JavaScript issue
its (signed) requests, and reads the JSON responses. No account is ever logged in.

If Playwright or its browser binary is missing, every method degrades to "unavailable"
and the caller records that as a missing component instead of failing the archive.
"""

from __future__ import annotations

import json
import logging

from .base import Extractor, ExtractorError

log = logging.getLogger(__name__)


class BrowserExtractor(Extractor):
    name = "browser"
    version = "1"

    def __init__(self, *, enabled: bool = True, user_agent: str | None = None, timeout_ms: int = 45_000) -> None:
        self.enabled = enabled
        self.user_agent = user_agent
        self.timeout_ms = timeout_ms

    # -- availability --------------------------------------------------------

    def available(self) -> bool:
        if not self.enabled:
            return False
        try:
            from playwright.sync_api import sync_playwright  # noqa: F401
        except Exception:  # pragma: no cover - depends on the environment
            return False
        return True

    # -- generic page driver -------------------------------------------------

    def _collect(self, url: str, url_fragments: tuple[str, ...], wait_ms: int = 12_000, scrolls: int = 0):
        """Open ``url`` and return the JSON bodies of responses whose URL contains a fragment."""
        from playwright.sync_api import sync_playwright

        collected: list[dict] = []
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                context = browser.new_context(
                    user_agent=self.user_agent or None,
                    locale="en-US",
                    viewport={"width": 1280, "height": 900},
                )
                page = context.new_page()

                def on_response(response):
                    if any(fragment in response.url for fragment in url_fragments):
                        try:
                            collected.append(response.json())
                        except Exception:
                            pass

                page.on("response", on_response)
                page.goto(url, wait_until="domcontentloaded", timeout=self.timeout_ms)
                page.wait_for_timeout(wait_ms)
                for _ in range(scrolls):
                    page.mouse.wheel(0, 2500)
                    page.wait_for_timeout(2500)
            finally:
                browser.close()
        return collected

    # -- listing routes ------------------------------------------------------

    def list_sound_posts(self, sound_id: str, limit: int = 30) -> list[str]:
        if not self.available():
            return []
        try:
            payloads = self._collect(
                f"https://www.tiktok.com/music/-{sound_id}",
                ("/api/music/item_list",),
                scrolls=2,
            )
        except Exception as exc:  # browser failures must never break a job
            log.warning("browser sound listing failed: %s", exc)
            return []
        ids: list[str] = []
        for payload in payloads:
            for item in payload.get("itemList") or []:
                item_id = str(item.get("id") or "")
                if item_id and item_id not in ids:
                    ids.append(item_id)
                if len(ids) >= limit:
                    return ids
        return ids

    def list_creator_posts(self, username: str, limit: int = 20) -> list[str]:
        """Creator grids are not served to anonymous visitors; returns [] when refused."""
        if not self.available():
            return []
        try:
            payloads = self._collect(
                f"https://www.tiktok.com/@{username}",
                ("/api/post/item_list",),
                scrolls=2,
            )
        except Exception as exc:
            log.warning("browser creator listing failed: %s", exc)
            return []
        ids: list[str] = []
        for payload in payloads:
            for item in payload.get("itemList") or []:
                item_id = str(item.get("id") or "")
                if item_id and item_id not in ids:
                    ids.append(item_id)
                if len(ids) >= limit:
                    return ids
        return ids

    def list_hashtag_posts(self, hashtag: str, sort: str = "newest", limit: int = 30) -> list[str]:
        if not self.available():
            return []
        try:
            payloads = self._collect(
                f"https://www.tiktok.com/tag/{hashtag}",
                ("/api/challenge/item_list",),
                scrolls=2,
            )
        except Exception as exc:
            log.warning("browser hashtag listing failed: %s", exc)
            return []
        ids: list[str] = []
        for payload in payloads:
            for item in payload.get("itemList") or []:
                item_id = str(item.get("id") or "")
                if item_id and item_id not in ids:
                    ids.append(item_id)
                if len(ids) >= limit:
                    return ids
        return ids

    def fetch_post(self, post_id: str, username: str | None = None):
        raise ExtractorError("BrowserExtractor is a listing-only source; use TikTokPageExtractor for posts.")
