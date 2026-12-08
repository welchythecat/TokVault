"""Fallback extractor: yt-dlp.

Used when the page extractor cannot read a post (layout change, transient block).
yt-dlp is a maintained extractor with its own anti-breakage work, so it is the natural
second source. It covers video posts only; photo carousels are handled by the page
extractor, which is the only source that exposes the full-resolution images.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime, timezone

from .base import (
    CreatorData,
    Extractor,
    ExtractorError,
    MediaCandidate,
    PostData,
    PostNotFound,
    SoundData,
)


def _int(value: object) -> int | None:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


class YtDlpExtractor(Extractor):
    name = "yt_dlp"
    version = "1"

    def __init__(self, *, binary: str = "yt-dlp", timeout: float = 90.0) -> None:
        self.binary = binary
        self.timeout = timeout

    def available(self) -> bool:
        return shutil.which(self.binary) is not None

    def fetch_post(self, post_id: str, username: str | None = None) -> PostData:
        if not self.available():
            raise ExtractorError("yt-dlp is not installed.")
        url = f"https://www.tiktok.com/@{username}/video/{post_id}" if username else f"https://www.tiktok.com/video/{post_id}"
        try:
            proc = subprocess.run(
                [self.binary, "--skip-download", "--dump-single-json", "--no-warnings", "--no-playlist", url],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=self.timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise ExtractorError("yt-dlp timed out.") from exc
        if proc.returncode != 0 or not proc.stdout.strip():
            stderr = (proc.stderr or "").lower()
            if "video is unavailable" in stderr or "not available" in stderr or "removed" in stderr:
                raise PostNotFound("yt-dlp reports the video is unavailable.")
            raise ExtractorError(f"yt-dlp failed: {(proc.stderr or '').strip()[:300]}")

        try:
            info = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise ExtractorError("yt-dlp returned invalid JSON.") from exc

        return self.parse_info(info, post_id, url)

    @staticmethod
    def parse_info(info: dict, post_id: str, url: str) -> PostData:
        description = info.get("description") or info.get("title") or ""
        creator = CreatorData(
            user_id=str(info.get("channel_id") or ""),
            username=info.get("uploader") or info.get("channel") or "",
            display_name=info.get("artist") or info.get("channel"),
            sec_uid=info.get("channel_id") or None,
            avatar_url=None,
            is_verified=False,
            raw={"uploader_url": info.get("uploader_url")},
        )
        sound = None
        if info.get("track"):
            sound = SoundData(
                sound_id="",
                title=info.get("track") or "",
                author_name=info.get("artist"),
                is_original=(info.get("track") or "").lower().startswith("original sound"),
            )

        candidates: list[MediaCandidate] = []
        for fmt in info.get("formats") or []:
            fmt_url = fmt.get("url")
            if not fmt_url or fmt.get("vcodec") in (None, "none"):
                continue
            note = (fmt.get("format_note") or "").lower()
            candidates.append(
                MediaCandidate(
                    url=fmt_url,
                    width=_int(fmt.get("width")),
                    height=_int(fmt.get("height")),
                    bitrate=_int(fmt.get("tbr")),
                    codec=fmt.get("vcodec"),
                    watermarked="watermark" in note,
                    size_bytes=_int(fmt.get("filesize")),
                    format_id=fmt.get("format_id"),
                )
            )

        timestamp = _int(info.get("timestamp"))
        return PostData(
            post_id=str(info.get("id") or post_id),
            post_type="video",
            original_url=info.get("webpage_url") or url,
            description=description,
            posted_at=datetime.fromtimestamp(timestamp, tz=timezone.utc) if timestamp else None,
            creator=creator,
            sound=sound,
            hashtags=[{"name": t, "id": None} for t in _extract_hashtags(description)],
            mentions=[{"username": m, "user_id": None, "sec_uid": None} for m in _extract_mentions(description)],
            view_count=_int(info.get("view_count")),
            like_count=_int(info.get("like_count")),
            comment_count=_int(info.get("comment_count")),
            share_count=_int(info.get("repost_count")),
            save_count=_int(info.get("save_count")),
            video_candidates=candidates,
            duration_seconds=_int(info.get("duration")),
            cover_url=info.get("thumbnail"),
            extractor_name=YtDlpExtractor.name,
            extractor_version=YtDlpExtractor.version,
            raw={"format_id": info.get("format_id"), "resolution": info.get("resolution")},
        )


def _extract_hashtags(text: str) -> list[str]:
    import re

    return list(dict.fromkeys(re.findall(r"#([\wÀ-￿]+)", text)))


def _extract_mentions(text: str) -> list[str]:
    import re

    return list(dict.fromkeys(re.findall(r"@([A-Za-z0-9._]{2,30})", text)))
