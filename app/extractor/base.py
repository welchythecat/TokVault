"""Extractor abstraction: the contract between TokVault and any TikTok data source."""

from __future__ import annotations

import abc
from dataclasses import dataclass, field
from datetime import datetime


class ExtractorError(RuntimeError):
    """Base class for extraction failures."""


class PostNotFound(ExtractorError):
    """TikTok reports that the post does not exist (deleted, never existed, wrong ID)."""


class PostUnavailable(ExtractorError):
    """The post exists but cannot be read without logging in (private account, region lock)."""


@dataclass
class MediaCandidate:
    """A downloadable rendition of the post's primary media."""

    url: str
    width: int | None = None
    height: int | None = None
    bitrate: int | None = None
    codec: str | None = None  # "h264" | "h265" | ...
    watermarked: bool = False
    size_bytes: int | None = None
    format_id: str | None = None

    @property
    def pixels(self) -> int:
        return (self.width or 0) * (self.height or 0)


@dataclass
class ImageData:
    url: str
    width: int | None = None
    height: int | None = None


@dataclass
class SoundData:
    sound_id: str
    title: str
    author_name: str | None = None
    is_original: bool = False
    duration_seconds: float | None = None
    play_url: str | None = None
    cover_url: str | None = None
    original_creator_username: str | None = None
    original_creator_user_id: str | None = None
    original_url: str | None = None


@dataclass
class CreatorData:
    user_id: str
    username: str
    display_name: str | None = None
    sec_uid: str | None = None
    bio: str | None = None
    bio_link: str | None = None
    avatar_url: str | None = None
    is_verified: bool = False
    is_private: bool = False
    follower_count: int | None = None
    following_count: int | None = None
    heart_count: int | None = None
    video_count: int | None = None
    created_at: datetime | None = None
    raw: dict = field(default_factory=dict)


@dataclass
class CommentData:
    comment_id: str
    text: str
    username: str | None = None
    display_name: str | None = None
    user_id: str | None = None
    avatar_url: str | None = None
    like_count: int = 0
    reply_count: int = 0
    is_creator: bool = False
    parent_comment_id: str | None = None
    commented_at: datetime | None = None


@dataclass
class SubtitleTrack:
    url: str
    language: str | None = None
    source: str = "tiktok_auto"  # tiktok_auto | creator
    format: str = "vtt"


@dataclass
class PostData:
    post_id: str
    post_type: str  # "video" | "photo"
    original_url: str
    description: str = ""
    posted_at: datetime | None = None
    creator: CreatorData | None = None
    sound: SoundData | None = None

    hashtags: list[dict] = field(default_factory=list)  # [{name, id}]
    mentions: list[dict] = field(default_factory=list)  # [{username, user_id, sec_uid}]
    region: str | None = None
    language: str | None = None
    content_labels: list[str] = field(default_factory=list)
    is_ad: bool = False
    is_aigc: bool = False

    view_count: int | None = None
    like_count: int | None = None
    comment_count: int | None = None
    share_count: int | None = None
    save_count: int | None = None
    repost_count: int | None = None

    # Video posts
    video_candidates: list[MediaCandidate] = field(default_factory=list)
    duration_seconds: float | None = None

    # Photo posts
    images: list[ImageData] = field(default_factory=list)
    image_cover_url: str | None = None

    cover_url: str | None = None
    origin_cover_url: str | None = None
    dynamic_cover_url: str | None = None
    subtitles: list[SubtitleTrack] = field(default_factory=list)

    comments: list[CommentData] = field(default_factory=list)
    comments_available: bool = False
    comments_unavailable_reason: str | None = None
    total_comments_at_capture: int | None = None

    extractor_name: str = ""
    extractor_version: str = ""
    raw: dict = field(default_factory=dict)

    @property
    def best_video(self) -> MediaCandidate | None:
        """Highest resolution; clean (non-watermarked) sources win ties."""
        if not self.video_candidates:
            return None
        return max(self.video_candidates, key=lambda c: (c.pixels, not c.watermarked, c.bitrate or 0))

    @property
    def watermarked_fallback(self) -> MediaCandidate | None:
        return next((c for c in self.video_candidates if c.watermarked), None)


class Extractor(abc.ABC):
    """Interface every data source implements."""

    name: str = "base"
    version: str = "0"

    @abc.abstractmethod
    def fetch_post(self, post_id: str, username: str | None = None) -> PostData:
        """Return everything publicly visible about a post. Raises PostNotFound / PostUnavailable."""

    def fetch_creator(self, username: str) -> CreatorData:
        """Return a creator profile. Default: derived from a post fetch."""
        raise NotImplementedError

    def list_creator_posts(self, username: str, limit: int = 20) -> list[str]:
        """Return recent post IDs for a creator. May return [] when the platform refuses."""
        return []

    def list_sound_posts(self, sound_id: str, limit: int = 30) -> list[str]:
        return []

    def list_hashtag_posts(self, hashtag: str, sort: str = "newest", limit: int = 30) -> list[str]:
        return []

    def check_post_status(self, post_id: str, username: str | None = None) -> str:
        """Return 'live' | 'deleted' | 'private' | 'banned' | 'unknown'."""
        try:
            self.fetch_post(post_id, username)
            return "live"
        except PostNotFound:
            return "deleted"
        except PostUnavailable:
            return "private"
        except ExtractorError:
            return "unknown"
