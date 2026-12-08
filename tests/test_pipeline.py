"""Archive pipeline: video posts, photo carousels, graceful failure, retries, and diffs.

These tests run the real pipeline against an in-memory database with a scripted
extractor, an in-memory object store and a stub media processor, so no network,
ffmpeg or S3 is needed.
"""

from __future__ import annotations

import base64
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, select

from app.manifest import SigningKey, verify_manifest
from app.media import MediaError
from app.models import (
    Comment,
    Creator,
    CreatorSnapshot,
    Hashtag,
    JobStage,
    Manifest,
    MediaFile,
    MediaKind,
    Post,
    PostImage,
    PostSnapshot,
    SnapshotMedia,
    Sound,
    Transcript,
    TranscriptSource,
)
from app.pipeline import ArchivePipeline, PipelineError, build_context
from app.testing import make_test_settings

from .fakes import (
    FakeExtractor,
    FakeMediaProcessor,
    FakeStorage,
    fake_http_client,
    make_photo_post,
    make_video_post,
)

VIDEO_ID = "7106594312292453675"
PHOTO_ID = "7467226363544554770"


def _as_utc(value: datetime) -> datetime:
    """SQLite drops time zone information; treat naive values as UTC for comparisons."""
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def download_handler(available: dict[str, bytes] | None = None, fail: set[str] | None = None):
    """Serve bytes for known URLs; 403 for anything in ``fail``; 404 otherwise."""
    available = available or {}
    fail = fail or set()

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if any(bad in url for bad in fail):
            return httpx.Response(403, text="Access Denied")
        for fragment, body in available.items():
            if fragment in url:
                return httpx.Response(200, content=body, headers={"Content-Type": "application/octet-stream"})
        return httpx.Response(404, text="not found")

    return handler


VIDEO_DOWNLOADS = {
    "1080.mp4": b"clean-1080p-video-bytes" * 64,
    "540.mp4": b"clean-540p-video-bytes" * 32,
    "wm.mp4": b"watermarked-video-bytes" * 64,
    "cover.jpg": b"cover-image-bytes",
    "origin_cover.jpg": b"origin-cover-image-bytes",
    "avatar.jpg": b"avatar-image-bytes",
    "music.m4a": b"music-audio-bytes" * 16,
    "sound_cover.jpg": b"sound-cover-bytes",
}


@pytest.fixture()
def signing_key(tmp_path):
    return SigningKey.load_or_create(tmp_path / "signing_key.pem")


@pytest.fixture()
def pipeline_factory(sqlite_session, signing_key):
    """Build a pipeline wired to fakes. The returned factory takes the extractor.

    Every pipeline built by one factory shares the same in-memory object store, so a
    retry can read files that the first attempt uploaded -- as it can with real S3.
    """
    storage = FakeStorage()

    def factory(extractor, *, media=None, downloads=None, fail_downloads=None, settings=None):
        ctx = build_context(
            sqlite_session,
            extractor,
            settings=settings or make_test_settings(),
            storage=storage,
            media=media or FakeMediaProcessor(),
            signing_key=signing_key,
            http_client=fake_http_client(download_handler(downloads or VIDEO_DOWNLOADS, fail_downloads)),
            # No OpenTimestamps calls in unit tests: no network, no 10-second waits.
            timestamp=False,
        )
        return ArchivePipeline(ctx)

    factory.storage = storage
    return factory


def roles(db, snapshot) -> dict[str, int]:
    rows = db.execute(select(SnapshotMedia).where(SnapshotMedia.snapshot_id == snapshot.id)).scalars().all()
    out: dict[str, int] = {}
    for row in rows:
        out[row.role.value] = out.get(row.role.value, 0) + 1
    return out


class TestVideoArchive:
    @pytest.fixture()
    def result(self, pipeline_factory):
        pipeline = pipeline_factory(FakeExtractor({VIDEO_ID: make_video_post()}))
        return pipeline.run(VIDEO_ID, "tiktok")

    def test_creates_one_post_and_one_snapshot(self, sqlite_session, result):
        assert sqlite_session.execute(select(func.count()).select_from(Post)).scalar_one() == 1
        assert sqlite_session.execute(select(func.count()).select_from(PostSnapshot)).scalar_one() == 1
        post = sqlite_session.execute(select(Post)).scalar_one()
        assert post.post_id == VIDEO_ID
        assert post.post_type.value == "video"
        assert post.snapshot_count == 1
        assert post.latest_snapshot_id == result.id
        assert post.original_status.value == "live"

    def test_snapshot_records_metadata_and_stats(self, result):
        assert result.description.startswith("how many frogs")
        assert result.hashtags == [{"name": "minecraft", "id": "7654"}]
        assert result.mentions[0]["username"] == "gorilloyt"
        assert (result.view_count, result.like_count, result.comment_count) == (599100, 99000, 1270)
        assert result.region == "US" and result.language == "en"
        assert result.music_title == "original sound"

    def test_stores_original_web_mp4_thumbnail_cover_and_audio(self, sqlite_session, result):
        assert roles(sqlite_session, result) == {
            "original": 1, "web_mp4": 1, "thumbnail": 1, "cover": 1, "audio": 1, "sound_cover": 1,
        }

    def test_original_is_the_clean_highest_resolution_file(self, sqlite_session, result):
        original = sqlite_session.execute(
            select(MediaFile).join(SnapshotMedia).where(SnapshotMedia.snapshot_id == result.id, SnapshotMedia.role == MediaKind.original)
        ).scalar_one()
        assert original.original_filename == f"{VIDEO_ID}.mp4"
        assert original.video_codec == "hevc"  # from ffprobe, not from TikTok's gear name
        assert (original.width, original.height) == (1080, 1920)
        assert result.watermarked is False
        assert result.media_sha256 == original.sha256
        assert result.file_size_bytes == original.size_bytes

    def test_web_mp4_is_h264(self, sqlite_session, result):
        web = sqlite_session.execute(
            select(MediaFile).join(SnapshotMedia).where(SnapshotMedia.snapshot_id == result.id, SnapshotMedia.role == MediaKind.web_mp4)
        ).scalar_one()
        assert web.video_codec == "h264"

    def test_media_is_content_addressed_and_uploaded_once(self, sqlite_session, result):
        files = sqlite_session.execute(select(MediaFile)).scalars().all()
        assert len({f.sha256 for f in files}) == len(files)
        for media in files:
            assert media.object_key.startswith("media/")
            assert media.sha256 in media.object_key
            assert media.bucket == "hot-bucket"

    def test_creator_profile_snapshot(self, sqlite_session, result):
        creator = sqlite_session.execute(select(Creator)).scalar_one()
        assert creator.tiktok_user_id == "107955"
        assert creator.current_username == "tiktok"
        assert creator.is_verified is True
        assert creator.avatar_media_id is not None
        snap = sqlite_session.execute(select(CreatorSnapshot)).scalar_one()
        assert snap.follower_count == 97_500_000
        assert snap.bio == "Your next discovery is waiting on TikTok."
        assert snap.avatar_sha256 is not None
        assert result.post.creator_id == creator.id

    def test_sound_is_stored_with_original_creator(self, sqlite_session, result):
        sound = sqlite_session.execute(select(Sound)).scalar_one()
        assert sound.tiktok_sound_id == "7106594280055130923"
        assert sound.is_original is True
        assert sound.original_creator_username == "TikTok"
        assert sound.original_creator_user_id == "107955"
        assert sound.cover_media_id is not None
        assert result.post.sound_id == sound.id

    def test_hashtags_are_linked(self, sqlite_session, result):
        post = sqlite_session.execute(select(Post)).scalar_one()
        assert [h.name for h in post.hashtags] == ["minecraft"]
        tag = sqlite_session.execute(select(Hashtag)).scalar_one()
        assert tag.post_count == 1

    def test_comments_login_wall_is_recorded_as_missing(self, result):
        assert result.stages["comments"]["status"] == "unavailable"
        assert "login" in result.stages["comments"]["note"].lower()
        assert "comments" in result.missing_components
        assert result.comment_count == 1270  # total at capture time is still recorded

    def test_manifest_lists_every_file_and_is_signed(self, sqlite_session, result, signing_key):
        manifest = sqlite_session.execute(select(Manifest)).scalar_one()
        import json

        document = json.loads(manifest.canonical_json)
        assert document["snapshot_id"] == result.id
        assert document["post_id"] == VIDEO_ID
        assert document["captured_at"] == result.captured_at.isoformat().replace("+00:00", "Z")
        assert len(document["files"]) == 6
        assert {f["role"] for f in document["files"]} == {"original", "web_mp4", "thumbnail", "cover", "audio", "sound_cover"}
        assert document["metadata"]["stats"]["views"] == 599100
        assert document["metadata"]["media"]["sha256"] == result.media_sha256
        check = verify_manifest(manifest.canonical_json, manifest.signature_b64, manifest.public_key_b64)
        assert check["signature_valid"] is True
        assert check["manifest_sha256"] == manifest.manifest_sha256
        assert result.manifest_id == manifest.id

    def test_every_stage_ran(self, result):
        assert {name: record["status"] for name, record in result.stages.items()} == {
            "metadata": "ok", "media": "ok", "audio": "ok", "creator": "ok",
            "comments": "unavailable", "transcript": "skipped", "timestamp": "ok",
        }


class TestSlideshowArchive:
    @pytest.fixture()
    def result(self, pipeline_factory):
        downloads = dict(VIDEO_DOWNLOADS)
        downloads.update({f"slide{i}.jpg": f"slide-{i}-bytes".encode() * 8 for i in range(6)})
        downloads.update({"p_cover.jpg": b"p-cover", "p_avatar.jpg": b"p-avatar", "p_music.m4a": b"p-music" * 32, "p_sound_cover.jpg": b"p-sound-cover"})
        pipeline = pipeline_factory(FakeExtractor({PHOTO_ID: make_photo_post()}), downloads=downloads)
        return pipeline.run(PHOTO_ID, "photoshoot.dating")

    def test_post_type_is_photo(self, sqlite_session, result):
        post = sqlite_session.execute(select(Post)).scalar_one()
        assert post.post_type.value == "photo"
        assert result.image_count == 6

    def test_every_image_is_stored_in_order(self, sqlite_session, result):
        images = sqlite_session.execute(select(PostImage).where(PostImage.snapshot_id == result.id).order_by(PostImage.position)).scalars().all()
        assert [i.position for i in images] == list(range(6))
        assert all(i.media_file_id and i.sha256 for i in images)
        assert all((i.width, i.height) == (1080, 1920) for i in images)
        assert len({i.sha256 for i in images}) == 6

    def test_no_video_roles_for_a_photo_post(self, sqlite_session, result):
        stored = roles(sqlite_session, result)
        assert "original" not in stored and "web_mp4" not in stored
        assert stored["image"] == 6

    def test_attached_music_is_archived(self, sqlite_session, result):
        audio = sqlite_session.execute(
            select(MediaFile).join(SnapshotMedia).where(SnapshotMedia.snapshot_id == result.id, SnapshotMedia.role == MediaKind.audio)
        ).scalar_one()
        assert audio.content_type == "audio/mpeg"
        assert audio.audio_codec == "mp3"
        sound = sqlite_session.execute(select(Sound)).scalar_one()
        assert sound.title == "you not the same"
        assert sound.is_original is False

    def test_slideshow_video_is_rendered(self, sqlite_session, result):
        assert "slideshow_video" in roles(sqlite_session, result)

    def test_media_hash_covers_the_image_set(self, result):
        assert result.media_sha256 and len(result.media_sha256) == 64

    def test_thumbnail_and_cover(self, sqlite_session, result):
        stored = roles(sqlite_session, result)
        assert stored["thumbnail"] == 1 and stored["cover"] == 1
        assert result.post.thumbnail_media_id is not None

    def test_all_stages_ok(self, result):
        assert result.stages["media"]["status"] == "ok"
        assert result.stages["audio"]["status"] == "ok"
        assert result.stages["comments"]["status"] == "ok"
        assert result.missing_components == []


class TestGracefulPartialFailure:
    def test_media_failure_saves_everything_else(self, pipeline_factory, sqlite_session):
        pipeline = pipeline_factory(FakeExtractor({VIDEO_ID: make_video_post()}), fail_downloads={".mp4"})
        snapshot = pipeline.run(VIDEO_ID, "tiktok")
        assert snapshot.stages["media"]["status"] == "failed"
        assert "media" in snapshot.missing_components
        # Audio comes from TikTok's music URL, the creator profile and the manifest still succeed.
        assert snapshot.stages["audio"]["status"] == "ok"
        assert snapshot.stages["creator"]["status"] == "ok"
        assert snapshot.stages["timestamp"]["status"] == "ok"
        assert sqlite_session.execute(select(func.count()).select_from(CreatorSnapshot)).scalar_one() == 1
        assert sqlite_session.execute(select(func.count()).select_from(Manifest)).scalar_one() == 1

    def test_watermarked_fallback_is_used_when_clean_sources_fail(self, pipeline_factory, sqlite_session):
        pipeline = pipeline_factory(FakeExtractor({VIDEO_ID: make_video_post()}), fail_downloads={"1080.mp4", "540.mp4"})
        snapshot = pipeline.run(VIDEO_ID, "tiktok")
        assert snapshot.stages["media"]["status"] == "ok"
        assert snapshot.watermarked is True
        assert "watermarked" in snapshot.stages["media"]["note"]

    def test_web_transcode_failure_keeps_the_original(self, pipeline_factory, sqlite_session):
        pipeline = pipeline_factory(FakeExtractor({VIDEO_ID: make_video_post()}), media=FakeMediaProcessor(fail={"to_web_mp4"}))
        snapshot = pipeline.run(VIDEO_ID, "tiktok")
        assert snapshot.stages["media"]["status"] == "ok"
        assert "web_mp4" in snapshot.missing_components
        assert "original" in roles(sqlite_session, snapshot)

    def test_thumbnail_failure_does_not_fail_the_snapshot(self, pipeline_factory):
        pipeline = pipeline_factory(FakeExtractor({VIDEO_ID: make_video_post()}), media=FakeMediaProcessor(fail={"thumbnail"}))
        snapshot = pipeline.run(VIDEO_ID, "tiktok")
        assert snapshot.stages["media"]["status"] == "ok"
        assert "thumbnail" in snapshot.missing_components

    def test_audio_failure_is_isolated(self, pipeline_factory, sqlite_session):
        pipeline = pipeline_factory(FakeExtractor({VIDEO_ID: make_video_post()}), media=FakeMediaProcessor(fail={"extract_audio"}))
        snapshot = pipeline.run(VIDEO_ID, "tiktok")
        assert snapshot.stages["audio"]["status"] == "failed"
        assert snapshot.stages["media"]["status"] == "ok"
        assert snapshot.stages["timestamp"]["status"] == "ok"

    def test_partial_carousel_download(self, pipeline_factory, sqlite_session):
        downloads = dict(VIDEO_DOWNLOADS)
        downloads.update({f"slide{i}.jpg": f"slide-{i}".encode() for i in range(6)})
        downloads.update({"p_cover.jpg": b"c", "p_avatar.jpg": b"a", "p_music.m4a": b"m", "p_sound_cover.jpg": b"s"})
        pipeline = pipeline_factory(FakeExtractor({PHOTO_ID: make_photo_post()}), downloads=downloads, fail_downloads={"slide3.jpg"})
        snapshot = pipeline.run(PHOTO_ID, "u")
        assert snapshot.stages["media"]["status"] == "partial"
        assert snapshot.image_count == 5
        assert "images:1" in snapshot.missing_components

    def test_post_not_found_raises_and_writes_nothing(self, pipeline_factory, sqlite_session):
        pipeline = pipeline_factory(FakeExtractor({}))
        with pytest.raises(PipelineError) as exc:
            pipeline.run("1", "u")
        assert exc.value.status == "deleted"
        assert sqlite_session.execute(select(func.count()).select_from(PostSnapshot)).scalar_one() == 0

    def test_extractor_error_is_fatal(self, pipeline_factory):
        from app.extractor.base import ExtractorError

        pipeline = pipeline_factory(FakeExtractor(error=ExtractorError("TikTok returned HTTP 503")))
        with pytest.raises(PipelineError, match="503"):
            pipeline.run(VIDEO_ID, "tiktok")


class TestComments:
    def test_top_comments_and_creator_replies_are_saved(self, pipeline_factory, sqlite_session):
        from app.extractor.base import CommentData

        comments = [
            CommentData(comment_id=f"c{i}", text=f"comment {i}", username=f"user{i}", user_id=str(100 + i), like_count=i * 10, avatar_url=f"https://cdn.example/cav{i}.jpg")
            for i in range(60)
        ]
        comments.append(CommentData(comment_id="r1", text="creator reply", username="tiktok", user_id="107955", parent_comment_id="c59", is_creator=True, like_count=5))
        post = make_video_post(comments=comments, comments_available=True, comments_unavailable_reason=None)
        downloads = dict(VIDEO_DOWNLOADS)
        downloads.update({f"cav{i}.jpg": f"avatar-{i}".encode() for i in range(60)})
        pipeline = pipeline_factory(FakeExtractor({VIDEO_ID: post}), downloads=downloads)
        snapshot = pipeline.run(VIDEO_ID, "tiktok")

        rows = sqlite_session.execute(select(Comment).where(Comment.snapshot_id == snapshot.id)).scalars().all()
        top_level = [c for c in rows if not c.parent_comment_id]
        assert len(top_level) == 50  # configured maximum
        assert {c.tiktok_comment_id for c in top_level} == {f"c{i}" for i in range(10, 60)}  # the 50 most liked
        reply = next(c for c in rows if c.parent_comment_id)
        assert reply.is_creator is True
        assert reply.text == "creator reply"
        assert snapshot.stages["comments"]["status"] == "ok"
        assert snapshot.stages["comments"]["note"] == "51 comments saved"
        # Every comment that had an avatar URL has a stored avatar; the creator's
        # scripted reply has none, so it is legitimately stored without one.
        assert all(c.avatar_media_id for c in rows if c.tiktok_comment_id != "r1")

    def test_comment_avatars_are_stored_not_hotlinked(self, pipeline_factory, sqlite_session):
        from app.extractor.base import CommentData

        post = make_video_post(
            comments=[CommentData(comment_id="c1", text="hi", username="a", user_id="1", avatar_url="https://cdn.example/cav0.jpg")],
            comments_available=True,
            comments_unavailable_reason=None,
        )
        downloads = dict(VIDEO_DOWNLOADS, **{"cav0.jpg": b"avatar-bytes"})
        snapshot = pipeline_factory(FakeExtractor({VIDEO_ID: post}), downloads=downloads).run(VIDEO_ID, "tiktok")
        comment = sqlite_session.execute(select(Comment)).scalar_one()
        assert comment.avatar_media is not None
        assert comment.avatar_media.kind is MediaKind.comment_avatar


class TestTranscripts:
    def test_tiktok_captions_are_preferred(self, pipeline_factory, sqlite_session):
        from app.extractor.base import SubtitleTrack

        vtt = "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nHello there\n\n00:00:02.000 --> 00:00:04.000\nSecond line\n"
        post = make_video_post(subtitles=[SubtitleTrack(url="https://cdn.example/captions.vtt", language="eng", source="tiktok_auto")])
        downloads = dict(VIDEO_DOWNLOADS, **{"captions.vtt": vtt.encode()})
        snapshot = pipeline_factory(FakeExtractor({VIDEO_ID: post}), downloads=downloads).run(VIDEO_ID, "tiktok")

        transcript = sqlite_session.execute(select(Transcript)).scalar_one()
        assert transcript.source is TranscriptSource.tiktok_auto
        assert transcript.is_machine_generated is True
        assert transcript.language == "eng"
        assert transcript.segments == [
            {"start": 0.0, "end": 2.0, "text": "Hello there"},
            {"start": 2.0, "end": 4.0, "text": "Second line"},
        ]
        assert snapshot.stages["transcript"]["status"] == "ok"
        stored = roles(sqlite_session, snapshot)
        assert stored["transcript_txt"] == stored["transcript_srt"] == stored["transcript_vtt"] == 1

    def test_creator_subtitles_are_not_labelled_machine_generated(self, pipeline_factory, sqlite_session):
        from app.extractor.base import SubtitleTrack

        vtt = "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nCreator text\n"
        post = make_video_post(subtitles=[SubtitleTrack(url="https://cdn.example/captions.vtt", language="eng", source="creator")])
        downloads = dict(VIDEO_DOWNLOADS, **{"captions.vtt": vtt.encode()})
        snapshot = pipeline_factory(FakeExtractor({VIDEO_ID: post}), downloads=downloads).run(VIDEO_ID, "tiktok")
        transcript = sqlite_session.execute(select(Transcript)).scalar_one()
        assert transcript.source is TranscriptSource.creator
        assert transcript.is_machine_generated is False

    def test_whisper_result_is_saved_and_labelled(self, pipeline_factory, sqlite_session):
        from app.transcribe import TranscriptResult

        pipeline = pipeline_factory(FakeExtractor({VIDEO_ID: make_video_post()}))
        snapshot = pipeline.run(VIDEO_ID, "tiktok")
        # The transcription worker calls save_transcript with its own work directory.
        pipeline.workdir = Path(tempfile.mkdtemp(prefix="tokvault-test-"))
        pipeline._current_stage = "transcript"
        result = TranscriptResult(
            text="And so my fellow Americans",
            segments=[{"start": 0.0, "end": 2.0, "text": "And so my fellow Americans"}],
            language="en",
            model="base",
        )
        pipeline.save_transcript(snapshot, result)
        sqlite_session.commit()

        transcript = sqlite_session.execute(select(Transcript)).scalar_one()
        assert transcript.source is TranscriptSource.whisper
        assert transcript.is_machine_generated is True
        assert transcript.model == "base"
        assert transcript.segments[0]["text"] == "And so my fellow Americans"
        assert roles(sqlite_session, snapshot)["transcript_srt"] == 1


class TestEditTracking:
    def test_first_snapshot_has_no_diff(self, pipeline_factory):
        snapshot = pipeline_factory(FakeExtractor({VIDEO_ID: make_video_post()})).run(VIDEO_ID, "tiktok")
        assert snapshot.has_text_diff is False
        assert snapshot.has_media_diff is False
        assert snapshot.text_diff is None
        assert snapshot.previous_snapshot_id is None

    def test_second_snapshot_records_description_diff(self, pipeline_factory, sqlite_session):
        extractor = FakeExtractor({VIDEO_ID: make_video_post()})
        pipeline = pipeline_factory(extractor)
        first = pipeline.run(VIDEO_ID, "tiktok")

        extractor.posts[VIDEO_ID] = make_video_post(description="how many frogs did you find? 🐸 #Minecraft @Gorillo and more")
        second = pipeline.run(VIDEO_ID, "tiktok")

        assert second.previous_snapshot_id == first.id
        assert second.has_text_diff is True
        assert second.text_diff["fields"]["description"]["changed"] is True
        assert second.text_diff["fields"]["description"]["added"] == 2
        assert second.has_media_diff is False  # same bytes
        post = sqlite_session.execute(select(Post)).scalar_one()
        assert post.edited_since_first_archive is True
        assert post.snapshot_count == 2

    def test_hashtag_changes_are_tracked(self, pipeline_factory):
        extractor = FakeExtractor({VIDEO_ID: make_video_post()})
        pipeline = pipeline_factory(extractor)
        pipeline.run(VIDEO_ID, "tiktok")
        extractor.posts[VIDEO_ID] = make_video_post(hashtags=[{"name": "minecraft", "id": "7654"}, {"name": "fyp", "id": None}])
        second = pipeline.run(VIDEO_ID, "tiktok")
        assert second.text_diff["fields"]["hashtags"] == {"added": ["fyp"], "removed": [], "changed": True}

    def test_media_change_is_flagged(self, pipeline_factory, sqlite_session):
        extractor = FakeExtractor({VIDEO_ID: make_video_post()})
        pipeline = pipeline_factory(extractor)
        pipeline.run(VIDEO_ID, "tiktok")

        # Same metadata, different video bytes.
        changed = make_video_post()
        changed.video_candidates[0].url = "https://cdn.example/recut.mp4"
        extractor.posts[VIDEO_ID] = changed
        second = pipeline_factory(extractor, downloads=dict(VIDEO_DOWNLOADS, **{"recut.mp4": b"a-different-video" * 64})).run(VIDEO_ID, "tiktok")

        assert second.has_media_diff is True
        assert second.has_text_diff is False
        post = sqlite_session.execute(select(Post)).scalar_one()
        assert post.media_changed_since_first_archive is True
        assert post.edited_since_first_archive is False

    def test_snapshots_are_never_overwritten(self, pipeline_factory, sqlite_session):
        extractor = FakeExtractor({VIDEO_ID: make_video_post()})
        pipeline = pipeline_factory(extractor)
        first = pipeline.run(VIDEO_ID, "tiktok")
        extractor.posts[VIDEO_ID] = make_video_post(description="changed")
        second = pipeline.run(VIDEO_ID, "tiktok")
        sqlite_session.refresh(first)
        assert first.description.startswith("how many frogs")
        assert second.description == "changed"
        # SQLite returns naive datetimes; compare the instants rather than the objects.
        assert _as_utc(first.captured_at) < _as_utc(second.captured_at)
        assert sqlite_session.execute(select(func.count()).select_from(PostSnapshot)).scalar_one() == 2

    def test_creator_history_accumulates(self, pipeline_factory, sqlite_session):
        extractor = FakeExtractor({VIDEO_ID: make_video_post()})
        pipeline = pipeline_factory(extractor)
        pipeline.run(VIDEO_ID, "tiktok")
        changed = make_video_post()
        changed.creator.username = "tiktokrenamed"
        changed.creator.follower_count = 98_000_000
        extractor.posts[VIDEO_ID] = changed
        pipeline.run(VIDEO_ID, "tiktok")

        history = sqlite_session.execute(select(CreatorSnapshot).order_by(CreatorSnapshot.captured_at)).scalars().all()
        assert [h.username for h in history] == ["tiktok", "tiktokrenamed"]
        assert [h.follower_count for h in history] == [97_500_000, 98_000_000]
        creator = sqlite_session.execute(select(Creator)).scalar_one()
        assert creator.tiktok_user_id == "107955"  # keyed by permanent id
        assert creator.current_username == "tiktokrenamed"


class TestRetries:
    def test_retry_repairs_the_same_snapshot(self, pipeline_factory, sqlite_session):
        extractor = FakeExtractor({VIDEO_ID: make_video_post()})
        # First attempt: the CDN refuses the video.
        broken = pipeline_factory(extractor, fail_downloads={".mp4"})
        first = broken.run(VIDEO_ID, "tiktok")
        assert "media" in first.missing_components

        # Retry with the CDN working again.
        fixed = pipeline_factory(extractor)
        repaired = fixed.run(VIDEO_ID, "tiktok", snapshot_id=first.id)

        assert repaired.id == first.id
        assert sqlite_session.execute(select(func.count()).select_from(PostSnapshot)).scalar_one() == 1
        assert repaired.stages["media"]["status"] == "ok"
        assert "media" not in repaired.missing_components
        assert repaired.media_sha256 is not None
        assert len(repaired.retry_log) == 1
        # One manifest only, and it is the new one.
        manifests = sqlite_session.execute(select(Manifest)).scalars().all()
        assert len(manifests) == 1
        assert manifests[0].id == repaired.manifest_id

    def test_retry_keeps_the_original_captured_text(self, pipeline_factory):
        extractor = FakeExtractor({VIDEO_ID: make_video_post()})
        pipeline = pipeline_factory(extractor, fail_downloads={".mp4"})
        first = pipeline.run(VIDEO_ID, "tiktok")
        extractor.posts[VIDEO_ID] = make_video_post(description="edited after capture")
        repaired = pipeline_factory(extractor).run(VIDEO_ID, "tiktok", snapshot_id=first.id)
        # A repair is not a new capture: the snapshot still shows what was visible at captured_at.
        assert repaired.description == first.description
        assert repaired.captured_at == first.captured_at

    def test_component_retry_only_reruns_requested_stages(self, pipeline_factory, sqlite_session):
        extractor = FakeExtractor({VIDEO_ID: make_video_post()})
        pipeline = pipeline_factory(extractor, media=FakeMediaProcessor(fail={"extract_audio"}))
        first = pipeline.run(VIDEO_ID, "tiktok")
        assert first.stages["audio"]["status"] == "failed"
        original_media = first.media_sha256

        fixed = pipeline_factory(extractor)
        repaired = fixed.run(VIDEO_ID, "tiktok", snapshot_id=first.id, only_stages=[JobStage.audio])

        assert repaired.stages["audio"]["status"] == "ok"
        assert "audio" in roles(sqlite_session, repaired)
        assert repaired.media_sha256 == original_media
        assert repaired.stages["creator"]["status"] == "ok"  # untouched stage keeps its record
        assert len(sqlite_session.execute(select(Manifest)).scalars().all()) == 1  # manifest re-sealed

    def test_retry_of_wrong_post_is_rejected(self, pipeline_factory):
        extractor = FakeExtractor({VIDEO_ID: make_video_post(), PHOTO_ID: make_photo_post()})
        pipeline = pipeline_factory(extractor)
        first = pipeline.run(VIDEO_ID, "tiktok")
        with pytest.raises(PipelineError, match="does not belong"):
            pipeline.run(PHOTO_ID, "u", snapshot_id=first.id)

    def test_retry_does_not_duplicate_creator_snapshots(self, pipeline_factory, sqlite_session):
        extractor = FakeExtractor({VIDEO_ID: make_video_post()})
        pipeline = pipeline_factory(extractor, fail_downloads={".mp4"})
        first = pipeline.run(VIDEO_ID, "tiktok")
        pipeline_factory(extractor).run(VIDEO_ID, "tiktok", snapshot_id=first.id)
        assert sqlite_session.execute(select(func.count()).select_from(CreatorSnapshot)).scalar_one() == 1

    def test_retry_clears_stale_missing_markers(self, pipeline_factory):
        extractor = FakeExtractor({VIDEO_ID: make_video_post()})
        pipeline = pipeline_factory(extractor, media=FakeMediaProcessor(fail={"to_web_mp4", "thumbnail"}))
        first = pipeline.run(VIDEO_ID, "tiktok")
        assert "web_mp4" in first.missing_components and "thumbnail" in first.missing_components
        repaired = pipeline_factory(extractor).run(VIDEO_ID, "tiktok", snapshot_id=first.id)
        assert "web_mp4" not in repaired.missing_components
        assert "thumbnail" not in repaired.missing_components


class TestDeduplication:
    def test_identical_files_across_snapshots_are_stored_once(self, pipeline_factory, sqlite_session):
        extractor = FakeExtractor({VIDEO_ID: make_video_post()})
        pipeline = pipeline_factory(extractor)
        pipeline.run(VIDEO_ID, "tiktok")
        pipeline.run(VIDEO_ID, "tiktok")
        assert sqlite_session.execute(select(func.count()).select_from(PostSnapshot)).scalar_one() == 2
        # Unchanged media is content-addressed: the same bytes mean one row, referenced twice.
        assert sqlite_session.execute(select(func.count()).select_from(MediaFile)).scalar_one() == 6
        originals = sqlite_session.execute(select(SnapshotMedia).where(SnapshotMedia.role == MediaKind.original)).scalars().all()
        assert len(originals) == 2
        assert originals[0].media_file_id == originals[1].media_file_id


class TestProgress:
    def test_progress_callback_reports_each_stage(self, pipeline_factory):
        seen = []
        extractor = FakeExtractor({VIDEO_ID: make_video_post()})
        ctx_pipeline = pipeline_factory(extractor)
        ctx_pipeline.ctx.on_progress = lambda stage, percent, note: seen.append((stage.value, percent))
        ctx_pipeline.run(VIDEO_ID, "tiktok")
        stages = [s for s, _ in seen]
        assert stages == ["metadata", "media", "audio", "creator", "comments", "transcript", "timestamp", "complete"]
        assert [p for _, p in seen] == sorted(p for _, p in seen)
