"""Composite extractor: tries each configured source in order and reports which one worked."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from .base import Extractor, ExtractorError, PostData, PostNotFound, PostUnavailable

log = logging.getLogger(__name__)


@dataclass
class FetchResult:
    post: PostData
    attempts: list[dict]  # [{extractor, status, error}]


class CompositeExtractor(Extractor):
    """Primary source first; falls back on transient errors only.

    A definitive answer from the primary source (post not found / not public) is
    returned as-is: a second source saying otherwise would be a contradiction, and
    re-asking TikTok only adds load.
    """

    name = "composite"

    def __init__(self, sources: list[Extractor]) -> None:
        if not sources:
            raise ValueError("CompositeExtractor needs at least one source")
        self.sources = sources

    @property
    def http_client(self):
        """The first source's HTTP client, so downloads reuse its visitor cookie."""
        for source in self.sources:
            client = getattr(source, "http_client", None)
            if client is not None:
                return client
        return None

    def fetch_post_with_report(self, post_id: str, username: str | None = None) -> FetchResult:
        attempts: list[dict] = []
        transient: ExtractorError | None = None
        for source in self.sources:
            try:
                post = source.fetch_post(post_id, username)
                attempts.append({"extractor": source.name, "status": "ok"})
                return FetchResult(post=post, attempts=attempts)
            except (PostNotFound, PostUnavailable):
                raise
            except ExtractorError as exc:
                attempts.append({"extractor": source.name, "status": "error", "error": str(exc)[:400]})
                transient = exc
                log.warning("extractor %s failed for %s: %s", source.name, post_id, exc)
        raise ExtractorError(str(transient) if transient else "No extractor configured.")

    def fetch_post(self, post_id: str, username: str | None = None) -> PostData:
        return self.fetch_post_with_report(post_id, username).post

    def fetch_creator(self, username: str):
        last: ExtractorError | None = None
        for source in self.sources:
            try:
                return source.fetch_creator(username)
            except NotImplementedError:
                continue
            except ExtractorError as exc:
                last = exc
        raise ExtractorError(str(last) if last else "No source could read that profile.")

    def _first_listing(self, method: str, *args, **kwargs) -> list[str]:
        for source in self.sources:
            fn = getattr(source, method, None)
            if fn is None:
                continue
            try:
                result = fn(*args, **kwargs)
            except NotImplementedError:
                continue
            except Exception as exc:  # listing is best-effort
                log.warning("%s.%s failed: %s", source.name, method, exc)
                continue
            if result:
                return result
        return []

    def list_creator_posts(self, username: str, limit: int = 20) -> list[str]:
        return self._first_listing("list_creator_posts", username, limit=limit)

    def list_sound_posts(self, sound_id: str, limit: int = 30) -> list[str]:
        return self._first_listing("list_sound_posts", sound_id, limit=limit)

    def list_hashtag_posts(self, hashtag: str, sort: str = "newest", limit: int = 30) -> list[str]:
        return self._first_listing("list_hashtag_posts", hashtag, sort=sort, limit=limit)
