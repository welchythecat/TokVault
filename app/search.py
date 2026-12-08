"""Full-text search, backed by Meilisearch when available and PostgreSQL otherwise.

Meilisearch indexes usernames, display names, captions, transcripts, comments,
hashtags and sound names with typo tolerance. Every method degrades to a
PostgreSQL ``tsvector`` query so search keeps working if Meilisearch is down or
not configured.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import Select, func, or_, select, text
from sqlalchemy.orm import Session

from .config import get_settings
from .models import Comment, Creator, Post, PostSnapshot, Sound, Transcript

log = logging.getLogger(__name__)

INDEX = "tokvault_posts"

FILTERABLE = ["post_type", "original_status", "creator_username", "hashtags", "sound_id", "posted_at_ts", "archived_at_ts", "request_count"]
SORTABLE = ["posted_at_ts", "archived_at_ts", "request_count", "view_count"]


class SearchIndex:
    def __init__(self) -> None:
        self.settings = get_settings()
        self._client = None
        self._available: bool | None = None

    # -- client --------------------------------------------------------------

    @property
    def client(self):
        if self._client is None:
            try:
                import meilisearch

                self._client = meilisearch.Client(self.settings.meili_url, self.settings.meili_master_key, timeout=5)
            except Exception as exc:  # pragma: no cover
                log.warning("Meilisearch client unavailable: %s", exc)
                self._client = False
        return self._client or None

    def available(self) -> bool:
        if self._available is None:
            try:
                self.client.health()  # type: ignore[union-attr]
                self._available = True
            except Exception:
                self._available = False
        return bool(self._available)

    def ensure_index(self) -> None:
        if not self.available():
            return
        try:
            self.client.create_index(INDEX, {"primaryKey": "post_id"})  # type: ignore[union-attr]
        except Exception:
            pass  # already exists
        try:
            self.client.index(INDEX).update_settings(  # type: ignore[union-attr]
                {
                    "filterableAttributes": FILTERABLE,
                    "sortableAttributes": SORTABLE,
                    "searchableAttributes": [
                        "caption", "transcript", "comments", "creator_username", "creator_display_name",
                        "hashtags", "sound_title", "sound_author", "post_id",
                    ],
                    "rankingRules": ["words", "typo", "proximity", "attribute", "sort", "exactness"],
                }
            )
        except Exception as exc:
            log.warning("could not configure Meilisearch index: %s", exc)

    # -- documents -----------------------------------------------------------

    @staticmethod
    def build_document(
        post: Post,
        snapshot: PostSnapshot | None,
        creator: Creator | None,
        sound: Sound | None,
        transcripts: list[Transcript],
        comments: list[Comment],
    ) -> dict[str, Any]:
        return {
            "post_id": post.post_id,
            "post_type": post.post_type.value if hasattr(post.post_type, "value") else str(post.post_type),
            "original_status": post.original_status.value if hasattr(post.original_status, "value") else str(post.original_status),
            "caption": snapshot.description if snapshot else post.caption,
            "transcript": " ".join(t.text for t in transcripts),
            "comments": " ".join(c.text for c in comments if not c.is_hidden),
            "creator_username": creator.current_username if creator else None,
            "creator_display_name": creator.current_display_name if creator else None,
            "hashtags": [h.name for h in post.hashtags],
            "sound_id": sound.tiktok_sound_id if sound else None,
            "sound_title": sound.title if sound else None,
            "sound_author": sound.author_name if sound else None,
            "posted_at_ts": int(post.posted_at.timestamp()) if post.posted_at else 0,
            "archived_at_ts": int(post.first_archived_at.timestamp()) if post.first_archived_at else 0,
            "request_count": post.archive_request_count,
            "view_count": snapshot.view_count if snapshot else None,
        }

    def index_post(self, document: dict[str, Any]) -> bool:
        if not self.available():
            return False
        try:
            self.client.index(INDEX).add_documents([document])  # type: ignore[union-attr]
            return True
        except Exception as exc:
            log.warning("Meilisearch indexing failed for %s: %s", document.get("post_id"), exc)
            return False

    def delete_post(self, post_id: str) -> None:
        if not self.available():
            return
        try:
            self.client.index(INDEX).delete_document(post_id)  # type: ignore[union-attr]
        except Exception as exc:
            log.warning("Meilisearch delete failed for %s: %s", post_id, exc)

    # -- queries -------------------------------------------------------------

    def search(self, query: str, filters: dict[str, Any] | None = None, limit: int = 20, offset: int = 0) -> dict[str, Any] | None:
        """Return Meilisearch results, or None to signal the caller to use PostgreSQL."""
        if not self.available():
            return None
        filter_expr: list[str] = []
        for key, value in (filters or {}).items():
            if value in (None, "", []):
                continue
            if key == "date_from":
                filter_expr.append(f"posted_at_ts >= {int(value)}")
            elif key == "date_to":
                filter_expr.append(f"posted_at_ts <= {int(value)}")
            elif key == "hashtag":
                filter_expr.append(f'hashtags = "{str(value).lower()}"')
            elif key in ("post_type", "original_status", "creator_username", "sound_id"):
                filter_expr.append(f'{key} = "{value}"')
        try:
            result = self.client.index(INDEX).search(  # type: ignore[union-attr]
                query,
                {"filter": filter_expr, "limit": limit, "offset": offset, "attributesToHighlight": ["caption", "transcript"]},
            )
            return {
                "hits": result.get("hits", []),
                "total": (result.get("estimatedTotalHits") or 0),
                "engine": "meilisearch",
            }
        except Exception as exc:
            log.warning("Meilisearch query failed, falling back to PostgreSQL: %s", exc)
            return None


def postgres_search(db: Session, query: str, filters: dict[str, Any] | None = None, limit: int = 20, offset: int = 0) -> dict[str, Any]:
    """Fallback search over posts (caption + creator + sound + transcript + comments)."""
    filters = filters or {}
    q = query.strip()
    stmt: Select = select(Post).where(Post.is_hidden.is_(False))

    if q:
        like = f"%{q}%"
        conditions = [
            Post.caption.ilike(like),
            Post.post_id == q,
            Post.creator.has(Creator.current_username.ilike(like)),
            Post.creator.has(Creator.current_display_name.ilike(like)),
            Post.sound.has(Sound.title.ilike(like)),
            Post.snapshots.any(PostSnapshot.transcripts.any(Transcript.text.ilike(like))),
            Post.snapshots.any(PostSnapshot.comments.any(Comment.text.ilike(like))),
        ]
        # The tsvector match is PostgreSQL-only; other databases use the ILIKE clauses.
        if db.get_bind().dialect.name == "postgresql":
            conditions.insert(0, Post.search_vector.op("@@")(func.plainto_tsquery("simple", q)))
        stmt = stmt.where(or_(*conditions))
    if filters.get("post_type"):
        stmt = stmt.where(Post.post_type == filters["post_type"])
    if filters.get("original_status"):
        stmt = stmt.where(Post.original_status == filters["original_status"])
    if filters.get("creator"):
        stmt = stmt.where(Post.creator.has(Creator.current_username.ilike(filters["creator"])))
    if filters.get("hashtag"):
        stmt = stmt.where(Post.hashtags.any(name=filters["hashtag"].lower()))
    if filters.get("sound_id"):
        stmt = stmt.where(Post.sound.has(Sound.tiktok_sound_id == str(filters["sound_id"])))

    count_stmt = select(func.count()).select_from(stmt.subquery())
    total = db.execute(count_stmt).scalar_one()
    stmt = stmt.order_by(Post.last_archived_at.desc()).limit(limit).offset(offset)
    posts = list(db.execute(stmt).scalars())
    return {"posts": posts, "total": total, "engine": "postgres"}


def refresh_search_vector(db: Session, post: Post) -> None:
    """Keep the denormalised tsvector in sync. Called after a snapshot is written.

    The statement uses PostgreSQL's ``to_tsvector`` and weighted concatenation, so it
    is skipped on other databases (the SQLite used by the unit tests), where search
    falls back to ``ILIKE`` matching in :func:`postgres_search`.
    """
    if db.get_bind().dialect.name != "postgresql":
        return
    result = db.execute(
        text(
            """
            UPDATE posts p SET search_vector =
                setweight(to_tsvector('simple', coalesce(p.caption, '')), 'A') ||
                setweight(to_tsvector('simple', coalesce(c.current_username, '') || ' ' || coalesce(c.current_display_name, '')), 'B') ||
                setweight(to_tsvector('simple', coalesce(s.title, '') || ' ' || coalesce(s.author_name, '')), 'C')
            FROM creators c, sounds s
            WHERE p.id = :post_id AND c.id = p.creator_id AND s.id = p.sound_id
            """
        ),
        {"post_id": post.id},
    )
    # The statement above is an inner join, so it updates nothing when a post has no
    # creator or no sound yet. Fall back to caption-only indexing in that case.
    if result.rowcount == 0:
        db.execute(
            text("UPDATE posts SET search_vector = setweight(to_tsvector('simple', coalesce(caption, '')), 'A') WHERE id = :post_id"),
            {"post_id": post.id},
        )


search_index = SearchIndex()
