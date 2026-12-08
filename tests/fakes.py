"""Test doubles for the archive pipeline: a scripted extractor and an in-memory object store."""

from __future__ import annotations

import io
from datetime import datetime, timezone
from typing import Callable

import httpx

from app.extractor.base import (
    CommentData,
    CreatorData,
    Extractor,
    ExtractorError,
    ImageData,
    MediaCandidate,
    PostData,
    PostNotFound,
    SoundData,
    SubtitleTrack,
)
from app.storage import ObjectNotFound, StorageError


def make_video_post(post_id: str = "7106594312292453675", **overrides) -> PostData:
    """A video post with two renditions (clean 1080p + watermarked) and full metadata."""
    data = PostData(
        post_id=post_id,
        post_type="video",
        original_url=f"https://www.tiktok.com/@tiktok/video/{post_id}",
        description="how many frogs did you find? 🐸 #Minecraft @Gorillo",
        posted_at=datetime(2022, 6, 7, 20, 15, tzinfo=timezone.utc),
        creator=CreatorData(
            user_id="107955",
            username="tiktok",
            display_name="TikTok",
            sec_uid="MS4wLjABAAAA",
            bio="Your next discovery is waiting on TikTok.",
            avatar_url="https://cdn.example/avatar.jpg",
            is_verified=True,
            follower_count=97_500_000,
            following_count=2,
            heart_count=471_500_000,
            video_count=1523,
        ),
        sound=SoundData(
            sound_id="7106594280055130923",
            title="original sound",
            author_name="TikTok",
            is_original=True,
            duration_seconds=24.451,
            play_url="https://cdn.example/music.m4a",
            cover_url="https://cdn.example/sound_cover.jpg",
            original_creator_username="TikTok",
            original_creator_user_id="107955",
            original_url="https://www.tiktok.com/music/original-sound-7106594280055130923",
        ),
        hashtags=[{"name": "minecraft", "id": "7654"}],
        mentions=[{"username": "gorilloyt", "user_id": "6821528796420703237", "sec_uid": None}],
        region="US",
        language="en",
        content_labels=["Video Games"],
        view_count=599100,
        like_count=99000,
        comment_count=1270,
        share_count=520,
        save_count=59198,
        video_candidates=[
            MediaCandidate(url="https://cdn.example/1080.mp4", width=1080, height=1920, bitrate=1_094_429, size_bytes=3_360_445, format_id="1080"),
            MediaCandidate(url="https://cdn.example/540.mp4", width=576, height=1024, bitrate=377_700, size_bytes=1_159_730, format_id="540"),
            MediaCandidate(url="https://cdn.example/wm.mp4", width=1080, height=1920, watermarked=True, format_id="download"),
        ],
        duration_seconds=24,
        cover_url="https://cdn.example/cover.jpg",
        origin_cover_url="https://cdn.example/origin_cover.jpg",
        comments_available=False,
        comments_unavailable_reason="login wall",
        total_comments_at_capture=1270,
        extractor_name="fake",
        extractor_version="1",
    )
    for key, value in overrides.items():
        setattr(data, key, value)
    return data


def make_photo_post(post_id: str = "7467226363544554770", image_count: int = 6, **overrides) -> PostData:
    """A photo carousel with music and no video renditions."""
    data = PostData(
        post_id=post_id,
        post_type="photo",
        original_url=f"https://www.tiktok.com/@user/photo/{post_id}",
        description="#founderstory #datingapps",
        posted_at=datetime(2025, 2, 3, 12, 0, tzinfo=timezone.utc),
        creator=CreatorData(
            user_id="7347734546924930049",
            username="photoshoot.dating",
            display_name="photoshoot.dating",
            avatar_url="https://cdn.example/p_avatar.jpg",
            follower_count=1200,
        ),
        sound=SoundData(
            sound_id="6936242947046246402",
            title="you not the same",
            author_name="tilekid",
            is_original=False,
            duration_seconds=60.0,
            play_url="https://cdn.example/p_music.m4a",
            cover_url="https://cdn.example/p_sound_cover.jpg",
        ),
        hashtags=[{"name": "founderstory", "id": None}, {"name": "datingapps", "id": None}],
        images=[ImageData(url=f"https://cdn.example/slide{i}.jpg", width=1080, height=1920) for i in range(image_count)],
        image_cover_url="https://cdn.example/p_cover.jpg",
        cover_url="https://cdn.example/p_cover.jpg",
        view_count=26800,
        like_count=20,
        comment_count=0,
        share_count=1,
        save_count=4,
        comments_available=True,
        comments_unavailable_reason="Post has no comments.",
        extractor_name="fake",
        extractor_version="1",
    )
    for key, value in overrides.items():
        setattr(data, key, value)
    return data


class FakeExtractor(Extractor):
    """Returns scripted posts and records what was asked for."""

    name = "fake"
    version = "1"

    def __init__(self, posts: dict[str, PostData] | None = None, error: Exception | None = None) -> None:
        self.posts = posts or {}
        self.error = error
        self.calls: list[tuple[str, str | None]] = []

    def fetch_post(self, post_id: str, username: str | None = None) -> PostData:
        self.calls.append((post_id, username))
        if self.error is not None:
            raise self.error
        if post_id not in self.posts:
            raise PostNotFound("item doesn't exist")
        return self.posts[post_id]


class FakeStorage:
    """In-memory stand-in for :class:`app.storage.Storage`."""

    hot = "hot-bucket"
    cold = "cold-bucket"

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}
        self.content_types: dict[tuple[str, str], str] = {}
        self.put_calls = 0

    @staticmethod
    def key_for(sha256: str, filename: str) -> str:
        suffix = "." + filename.rsplit(".", 1)[1].lower() if "." in filename else ""
        return f"media/{sha256[:2]}/{sha256[2:4]}/{sha256}{suffix}"

    def put_bytes(self, data: bytes, key: str, content_type: str, bucket: str | None = None) -> None:
        self.objects[(bucket or self.hot, key)] = data
        self.content_types[(bucket or self.hot, key)] = content_type

    def put_file(self, path: str, key: str, content_type: str, bucket: str | None = None) -> None:
        with open(path, "rb") as fh:
            self.put_bytes(fh.read(), key, content_type, bucket)

    def get_bytes(self, key: str, bucket: str | None = None) -> bytes:
        try:
            return self.objects[(bucket or self.hot, key)]
        except KeyError as exc:
            raise ObjectNotFound(key) from exc

    def exists(self, key: str, bucket: str | None = None) -> bool:
        return (bucket or self.hot, key) in self.objects

    def delete(self, key: str, bucket: str | None = None) -> None:
        self.objects.pop((bucket or self.hot, key), None)

    def copy(self, src_bucket: str, src_key: str, dst_bucket: str, dst_key: str) -> None:
        self.objects[(dst_bucket, dst_key)] = self.objects[(src_bucket, src_key)]

    def move_to_cold(self, key: str) -> None:
        self.copy(self.hot, key, self.cold, key)
        self.delete(key, self.hot)

    def restore_to_hot(self, key: str) -> None:
        self.copy(self.cold, key, self.hot, key)
        self.delete(key, self.cold)

    def open_range(self, key: str, bucket: str | None = None, start: int = 0, end: int | None = None):
        data = self.get_bytes(key, bucket)
        stop = len(data) if end is None else end + 1
        return {"Body": io.BytesIO(data[start:stop]), "ContentRange": f"bytes {start}-{stop - 1}/{len(data)}"}


class FakeMediaProcessor:
    """Writes small placeholder files instead of running ffmpeg, but records every call."""

    def __init__(self, fail: set[str] | None = None) -> None:
        self.fail = fail or set()
        self.calls: list[str] = []

    def _maybe_fail(self, name: str) -> None:
        self.calls.append(name)
        if name in self.fail:
            from app.media import MediaError

            raise MediaError(f"{name} failed (scripted)")

    @staticmethod
    def _write(path: str, content: bytes) -> str:
        with open(path, "wb") as fh:
            fh.write(content)
        return path

    def probe(self, path):
        from app.media import ProbeResult

        import os

        name = os.path.basename(path)
        result = ProbeResult(size_bytes=os.path.getsize(path), has_video=True, has_audio=True)
        if name.endswith(".mp3"):
            result.has_video, result.has_audio = False, True
            result.audio_codec = "mp3"
            result.duration_seconds = 24.4
        elif name.endswith(".m4a"):
            result.has_video, result.has_audio = False, True
            result.audio_codec = "aac"
            result.duration_seconds = 60.0
        elif name.endswith((".jpg", ".jpeg", ".png")):
            result.has_video, result.has_audio = False, False
            result.width, result.height = 1080, 1920
        else:
            result.width, result.height = 1080, 1920
            result.video_codec = "hevc" if "original" in name or "1080" in name else "h264"
            result.audio_codec = "aac"
            result.duration_seconds = 24.4
            result.bitrate = 1_100_000
        return result

    def to_web_mp4(self, src, dst, **kwargs):
        self._maybe_fail("to_web_mp4")
        return self._write(str(dst), b"web-mp4:" + open(src, "rb").read())

    def extract_audio(self, src, dst, fmt="mp3"):
        self._maybe_fail("extract_audio")
        return self._write(str(dst), f"audio-{fmt}:".encode() + open(src, "rb").read()[:32])

    def thumbnail(self, src, dst, **kwargs):
        self._maybe_fail("thumbnail")
        return self._write(str(dst), b"thumb:" + open(src, "rb").read()[:16])

    def image_thumbnail(self, src, dst, **kwargs):
        self._maybe_fail("image_thumbnail")
        return self._write(str(dst), b"imgthumb:" + open(src, "rb").read()[:16])

    def render_slideshow(self, images, audio, dst, **kwargs):
        self._maybe_fail("render_slideshow")
        return self._write(str(dst), b"slideshow:" + b"|".join(open(i, "rb").read()[:8] for i in images))


def fake_http_client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.Client:
    """An httpx client whose responses come from ``handler``."""
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
