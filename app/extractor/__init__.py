"""Extraction layer.

The pipeline never talks to TikTok directly. It asks an :class:`Extractor` for a
normalised :class:`PostData`. The concrete implementation can be swapped when TikTok
changes its site (see ``app.extractor.tiktok_page`` and ``app.extractor.ytdlp``).
"""

from .base import (
    CommentData,
    CreatorData,
    Extractor,
    ExtractorError,
    MediaCandidate,
    PostData,
    PostNotFound,
    PostUnavailable,
    SoundData,
)

__all__ = [
    "CommentData",
    "CreatorData",
    "Extractor",
    "ExtractorError",
    "MediaCandidate",
    "PostData",
    "PostNotFound",
    "PostUnavailable",
    "SoundData",
]
