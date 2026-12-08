"""The archive pipeline: turns a public TikTok post into a timestamped, verifiable snapshot.

Stages (each one is recorded independently so a failure never loses the others):

    metadata -> media -> audio -> creator -> comments -> transcript -> timestamp

Graceful partial failure is the rule: whatever succeeded is saved, the snapshot's
``stages`` map records what failed and why, and ``missing_components`` lists it for
the UI. Per-component retries re-run a single stage against an existing snapshot.
"""

from __future__ import annotations

import base64
import logging
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import httpx
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from . import media as media_utils
from . import textproc
from .config import Settings, get_settings
from .extractor.base import (
    CommentData,
    CreatorData,
    Extractor,
    ExtractorError,
    PostData,
    PostNotFound,
    PostUnavailable,
)
from .manifest import ManifestFile, SigningKey, build_manifest, seal_manifest
from .models import (
    Comment,
    Creator,
    CreatorSnapshot,
    Hashtag,
    JobStage,
    Manifest,
    MediaFile,
    MediaKind,
    OriginalStatus,
    Post,
    PostHashtag,
    PostImage,
    PostSnapshot,
    PostType,
    SnapshotCreatorSnapshot,
    SnapshotMedia,
    Sound,
    StorageTier,
    Transcript,
    TranscriptSource,
)
from .storage import Storage, content_type_for
from .transcribe import TranscriptionError, transcribe_file

log = logging.getLogger(__name__)

STAGE_ORDER = [
    JobStage.metadata,
    JobStage.media,
    JobStage.audio,
    JobStage.creator,
    JobStage.comments,
    JobStage.transcript,
    JobStage.timestamp,
]


class PipelineError(RuntimeError):
    """Fatal: the post could not be archived at all."""

    def __init__(self, message: str, *, status: str = "failed") -> None:
        super().__init__(message)
        self.status = status


@dataclass
class StageOutcome:
    status: str  # "ok" | "skipped" | "failed" | "unavailable"
    note: str = ""

    def to_dict(self) -> dict:
        return {"status": self.status, "note": self.note, "at": datetime.now(timezone.utc).isoformat()}


@dataclass
class PipelineContext:
    db: Session
    settings: Settings
    extractor: Extractor
    storage: Storage
    media: media_utils.MediaProcessor
    signing_key: SigningKey
    job_id: str | None = None
    source: str = "manual"
    captured_by_user_id: str | None = None
    on_progress: Callable[[JobStage, int, str], None] | None = None
    # Downloads must reuse the extractor's HTTP client: TikTok's media CDN refuses
    # requests that do not carry the anonymous visitor cookie the post page issued.
    http_client: httpx.Client | None = None
    # Submit the manifest hash to OpenTimestamps calendars. Always on in production;
    # unit tests switch it off so they neither depend on nor wait for the network.
    timestamp: bool = True


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class ArchivePipeline:
    def __init__(self, ctx: PipelineContext) -> None:
        self.ctx = ctx
        self.db = ctx.db
        self.settings = ctx.settings
        self.stages: dict[str, dict] = {}
        self.sub_missing: list[str] = []
        self._current_stage: str = ""
        self.workdir: Path | None = None
        self.current_post_id: str = ""
        # Path of the downloaded original within this job's work directory, if any.
        # The audio and transcript stages reuse it instead of reading back from storage.
        self._local_original: Path | None = None
        self._owns_http = ctx.http_client is None
        self._http = ctx.http_client or httpx.Client(
            timeout=ctx.settings.extractor_timeout_seconds * 2,
            follow_redirects=True,
            headers={"User-Agent": ctx.settings.extractor_user_agent},
        )

    # -- helpers -------------------------------------------------------------

    def _progress(self, stage: JobStage, percent: int, note: str = "") -> None:
        if self.ctx.on_progress:
            self.ctx.on_progress(stage, percent, note)

    def _record(self, stage: JobStage, outcome: StageOutcome) -> None:
        self.stages[stage.value] = outcome.to_dict()

    def _download(self, url: str, dest: Path, *, referer: str | None = None) -> Path:
        headers = {"Referer": referer} if referer else {}
        last: Exception | None = None
        for _ in range(self.ctx.settings.extractor_max_retries + 1):
            try:
                response = self._http.get(url, headers=headers)
                if response.status_code >= 400:
                    last = ExtractorError(f"HTTP {response.status_code}")
                    continue
                dest.write_bytes(response.content)
                if dest.stat().st_size == 0:
                    last = ExtractorError("empty response")
                    continue
                return dest
            except httpx.HTTPError as exc:
                last = exc
        raise ExtractorError(f"download failed: {last}")

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def _store(
        self,
        path: Path,
        *,
        kind: MediaKind,
        content_type: str | None = None,
        filename: str | None = None,
        source_url: str | None = None,
        probe: media_utils.ProbeResult | None = None,
        position: int = 0,
        label: str | None = None,
        snapshot: PostSnapshot | None = None,
    ) -> MediaFile:
        """Content-address a local file, upload it once, and link it to the snapshot."""
        digest = media_utils.sha256_file(path)
        existing = self.db.execute(select(MediaFile).where(MediaFile.sha256 == digest)).scalar_one_or_none()
        if existing is None:
            name = filename or path.name
            key = Storage.key_for(digest, name)
            ctype = content_type or content_type_for(name)
            self.ctx.storage.put_file(str(path), key, ctype)
            existing = MediaFile(
                sha256=digest,
                kind=kind,
                content_type=ctype,
                size_bytes=path.stat().st_size,
                storage_tier=StorageTier.hot,
                bucket=self.ctx.storage.hot,
                object_key=key,
                width=probe.width if probe else None,
                height=probe.height if probe else None,
                duration_seconds=probe.duration_seconds if probe else None,
                video_codec=probe.video_codec if probe else None,
                audio_codec=probe.audio_codec if probe else None,
                bitrate=probe.bitrate if probe else None,
                original_filename=name,
                source_url=source_url,
            )
            self.db.add(existing)
            self.db.flush()
        if snapshot is not None:
            self.db.add(
                SnapshotMedia(
                    snapshot_id=snapshot.id,
                    media_file_id=existing.id,
                    role=kind,
                    position=position,
                    label=label,
                    extra={"stage": self._current_stage},
                )
            )
            self.db.flush()
        return existing

    # -- entry point ---------------------------------------------------------

    def run(
        self,
        post_id: str,
        username: str | None = None,
        *,
        input_url: str | None = None,
        snapshot_id: str | None = None,
        only_stages: list[JobStage] | None = None,
    ) -> PostSnapshot:
        """Archive a post.

        With ``snapshot_id`` the run *repairs* that snapshot instead of creating a new
        one; ``only_stages`` limits which stages re-run. The manifest is always
        regenerated on a repair because the set of archived files may have changed.
        """
        self.current_post_id = post_id
        self._progress(JobStage.metadata, 5, "Fetching post metadata")
        try:
            post_data = self.ctx.extractor.fetch_post(post_id, username)
        except PostNotFound as exc:
            raise PipelineError(f"Post not found on TikTok: {exc}", status="deleted") from exc
        except PostUnavailable as exc:
            raise PipelineError(f"Post is not publicly available: {exc}", status="private") from exc
        except ExtractorError as exc:
            raise PipelineError(f"Could not read the post from TikTok: {exc}") from exc

        try:
            with tempfile.TemporaryDirectory(prefix="tokvault-") as tmp:
                self.workdir = Path(tmp)
                return self._archive(
                    post_data,
                    input_url or post_data.original_url,
                    snapshot_id=snapshot_id,
                    only_stages=only_stages,
                )
        finally:
            self.close()

    # -- stages --------------------------------------------------------------

    def _archive(
        self,
        data: PostData,
        input_url: str,
        *,
        snapshot_id: str | None = None,
        only_stages: list[JobStage] | None = None,
    ) -> PostSnapshot:
        self._record(JobStage.metadata, StageOutcome("ok"))
        post = self._upsert_post(data)
        if snapshot_id:
            snapshot = self.db.get(PostSnapshot, snapshot_id)
            if snapshot is None or snapshot.post_id != post.id:
                raise PipelineError("The snapshot to retry does not belong to this post.")
            self._resume(snapshot, only_stages)
        else:
            snapshot = self._create_snapshot(post, data)
        self.db.flush()

        # Each stage is isolated: an exception in one never aborts the others.
        plan: list[tuple[JobStage, int, Callable[[], StageOutcome]]] = [
            (JobStage.media, 15, lambda: self._stage_media(snapshot, data)),
            (JobStage.audio, 40, lambda: self._stage_audio(snapshot, data)),
            (JobStage.creator, 50, lambda: self._stage_creator(snapshot, data)),
            (JobStage.comments, 60, lambda: self._stage_comments(snapshot, data)),
            (JobStage.transcript, 70, lambda: self._stage_transcript(snapshot, data)),
        ]
        requested = set(only_stages) if only_stages else None
        for stage, percent, fn in plan:
            if requested is not None and stage not in requested:
                continue
            self._safe(stage, percent, fn)

        snapshot.stages = dict(self.stages)
        snapshot.missing_components = self._missing_components()
        self._compute_diff(post, snapshot)
        self.db.flush()

        self._safe(JobStage.timestamp, 85, lambda: self._stage_timestamp(snapshot, data))
        # Assign fresh containers rather than mutating in place, so the final state --
        # including the timestamp stage that just ran -- is always what gets persisted.
        snapshot.stages = dict(self.stages)
        snapshot.missing_components = self._missing_components()

        self._finalise(post, snapshot, data)
        self.db.commit()
        self._progress(JobStage.complete, 100, "Archived")
        return snapshot

    def _safe(self, stage: JobStage, percent: int, fn: Callable[[], StageOutcome]) -> None:
        self._progress(stage, percent, stage.value)
        self._current_stage = stage.value
        try:
            # Each stage runs inside a savepoint. A database error in one stage is
            # rolled back on its own, so earlier stages stay saved and the session is
            # still usable for the stages that follow.
            with self.db.begin_nested():
                outcome = fn()
                self.db.flush()
        except Exception as exc:  # noqa: BLE001 - any stage failure must be contained
            log.exception("stage %s failed for post %s", stage.value, self.current_post_id)
            outcome = StageOutcome("failed", str(exc)[:500])
        self._record(stage, outcome)

    # -- retries -------------------------------------------------------------

    # Sub-component markers (e.g. "thumbnail") and which stage owns them.
    _STAGE_SUBMISSING: dict[JobStage, tuple[str, ...]] = {
        JobStage.media: ("web_mp4", "thumbnail", "cover"),
        JobStage.audio: ("slideshow_video",),
        JobStage.creator: ("avatar",),
        JobStage.timestamp: ("ots_proof",),
    }

    # The media roles each stage is responsible for. Deleting by role (rather than by
    # a tag written at store time) keeps retries correct for rows written by any
    # earlier version of the pipeline.
    _STAGE_ROLES: dict[JobStage, tuple[MediaKind, ...]] = {
        JobStage.media: (
            MediaKind.original,
            MediaKind.web_mp4,
            MediaKind.thumbnail,
            MediaKind.cover,
            MediaKind.image,
        ),
        JobStage.audio: (MediaKind.audio, MediaKind.slideshow_video, MediaKind.sound_cover),
        JobStage.transcript: (
            MediaKind.transcript_txt,
            MediaKind.transcript_srt,
            MediaKind.transcript_vtt,
        ),
    }

    def _missing_components(self) -> list[str]:
        failed = [name for name, rec in self.stages.items() if rec.get("status") in ("failed", "unavailable")]
        return list(dict.fromkeys(failed + self.sub_missing))

    def _delete_rows(self, model, *criteria) -> int:
        """ORM-level delete so the session's identity map stays consistent."""
        rows = self.db.execute(select(model).where(*criteria)).scalars().all()
        for row in rows:
            self.db.delete(row)
        self.db.flush()
        return len(rows)

    def _delete_snapshot_media(self, snapshot: PostSnapshot, stage: JobStage) -> int:
        roles = self._STAGE_ROLES.get(stage, ())
        if not roles:
            return 0
        return self._delete_rows(
            SnapshotMedia, SnapshotMedia.snapshot_id == snapshot.id, SnapshotMedia.role.in_(roles)
        )

    def _clear_stage(self, snapshot: PostSnapshot, stage: JobStage) -> None:
        """Forget a stage's previous outcome and remove what it stored, so it can re-run cleanly.

        Media files themselves are content-addressed and shared, so only the links
        from this snapshot are removed; unreferenced files are swept up by the
        maintenance worker.

        The cleanup runs in its own savepoint and is committed before any stage
        executes. Without that, a later stage's rollback would also undo these
        deletes in the session while the database kept the rows -- and the re-run
        would then collide with data it believed it had removed.
        """
        self.stages.pop(stage.value, None)
        prefixes = self._STAGE_SUBMISSING.get(stage, ())
        self.sub_missing = [
            m for m in self.sub_missing if not any(m == p or m.startswith(p + ":") for p in prefixes)
        ]

        with self.db.begin_nested():
            if stage is JobStage.media:
                self._delete_rows(PostImage, PostImage.snapshot_id == snapshot.id)
                self._delete_snapshot_media(snapshot, JobStage.media)
                snapshot.media_sha256 = None
                snapshot.width = None
                snapshot.height = None
                snapshot.duration_seconds = None
                snapshot.file_size_bytes = None
                snapshot.video_codec = None
                snapshot.audio_codec = None
                snapshot.watermarked = None
                snapshot.image_count = 0
            elif stage is JobStage.audio:
                self._delete_snapshot_media(snapshot, JobStage.audio)
            elif stage is JobStage.comments:
                self._delete_rows(Comment, Comment.snapshot_id == snapshot.id)
            elif stage is JobStage.transcript:
                self._delete_rows(Transcript, Transcript.snapshot_id == snapshot.id)
                self._delete_snapshot_media(snapshot, JobStage.transcript)
            elif stage is JobStage.timestamp:
                self._delete_rows(Manifest, Manifest.snapshot_id == snapshot.id)
                snapshot.manifest_id = None
            self.db.flush()
        # Make the cleanup durable now, so no later rollback can resurrect it.
        self.db.commit()
        self.db.refresh(snapshot)

    def _resume(self, snapshot: PostSnapshot, only_stages: list[JobStage] | None) -> None:
        """Prepare an existing snapshot for a (partial) retry.

        The snapshot's captured text and stats are deliberately *not* refreshed: a
        snapshot is a record of what was visible at ``captured_at``. If the post has
        changed since, the caller should take a new snapshot ("Capture again") so the
        difference is visible in the timeline.
        """
        self.stages = {k: dict(v) for k, v in (snapshot.stages or {}).items()}
        self.sub_missing = [m for m in (snapshot.missing_components or []) if m not in self.stages]
        requested = list(only_stages) if only_stages else [s for s in STAGE_ORDER if s is not JobStage.timestamp]
        # A repair always re-seals the manifest, even when the caller asked for a single
        # component: any change to the archived files invalidates the previous manifest.
        if JobStage.timestamp not in requested:
            requested.append(JobStage.timestamp)
        for stage in requested:
            self._clear_stage(snapshot, stage)
        log_entries = list(snapshot.retry_log or [])
        log_entries.append(
            {
                "at": _utcnow().isoformat(),
                "stages": [s.value for s in (only_stages or STAGE_ORDER)],
                "job_id": self.ctx.job_id,
                "extractor": self.ctx.extractor.name,
            }
        )
        snapshot.retry_log = log_entries
        self.db.flush()

    # -- persistence ---------------------------------------------------------

    def _upsert_post(self, data: PostData) -> Post:
        post = self.db.execute(select(Post).where(Post.post_id == data.post_id)).scalar_one_or_none()
        now = _utcnow()
        if post is None:
            post = Post(
                post_id=data.post_id,
                post_type=PostType.photo if data.post_type == "photo" else PostType.video,
                original_url=data.original_url,
                posted_at=data.posted_at,
                first_archived_at=now,
                last_archived_at=now,
            )
            self.db.add(post)
            self.db.flush()
        else:
            post.last_archived_at = now
            post.post_type = PostType.photo if data.post_type == "photo" else PostType.video
            if data.posted_at and not post.posted_at:
                post.posted_at = data.posted_at
        post.caption = data.description

        # Sound
        if data.sound and data.sound.sound_id:
            sound = self.db.execute(select(Sound).where(Sound.tiktok_sound_id == data.sound.sound_id)).scalar_one_or_none()
            if sound is None:
                sound = Sound(
                    tiktok_sound_id=data.sound.sound_id,
                    title=data.sound.title or "",
                    author_name=data.sound.author_name,
                    is_original=data.sound.is_original,
                    original_creator_username=data.sound.original_creator_username,
                    original_creator_user_id=data.sound.original_creator_user_id,
                    original_url=data.sound.original_url,
                    duration_seconds=data.sound.duration_seconds,
                )
                self.db.add(sound)
                self.db.flush()
            else:
                sound.title = data.sound.title or sound.title
                sound.author_name = data.sound.author_name or sound.author_name
                sound.is_original = data.sound.is_original
                sound.duration_seconds = data.sound.duration_seconds or sound.duration_seconds
                sound.last_archived_at = now
            post.sound_id = sound.id

        # Hashtags (from TikTok's own parse, falling back to the caption)
        names = [h["name"] for h in data.hashtags if h.get("name")] or textproc.parse_hashtags(data.description)
        for name in dict.fromkeys(n.lower() for n in names):
            tag = self.db.execute(select(Hashtag).where(Hashtag.name == name)).scalar_one_or_none()
            if tag is None:
                tag = Hashtag(name=name)
                self.db.add(tag)
                self.db.flush()
            if not self.db.get(PostHashtag, (post.id, tag.id)):
                self.db.add(PostHashtag(post_id=post.id, hashtag_id=tag.id))
                tag.post_count = (tag.post_count or 0) + 1
        return post

    def _create_snapshot(self, post: Post, data: PostData) -> PostSnapshot:
        previous = self.db.execute(
            select(PostSnapshot).where(PostSnapshot.post_id == post.id).order_by(PostSnapshot.captured_at.desc()).limit(1)
        ).scalar_one_or_none()
        snapshot = PostSnapshot(
            post_id=post.id,
            captured_at=_utcnow(),
            captured_by_user_id=self.ctx.captured_by_user_id,
            source=self.ctx.source,
            archive_job_id=self.ctx.job_id,
            description=data.description,
            hashtags=[{"name": h["name"], "id": h.get("id")} for h in data.hashtags if h.get("name")],
            mentions=data.mentions,
            region=data.region,
            language=data.language,
            content_labels=data.content_labels,
            is_ad=data.is_ad,
            is_aigc=data.is_aigc,
            music_title=data.sound.title if data.sound else None,
            music_author=data.sound.author_name if data.sound else None,
            music_is_original=data.sound.is_original if data.sound else None,
            view_count=data.view_count,
            like_count=data.like_count,
            comment_count=data.comment_count,
            share_count=data.share_count,
            save_count=data.save_count,
            repost_count=data.repost_count,
            image_count=len(data.images),
            previous_snapshot_id=previous.id if previous else None,
        )
        self.db.add(snapshot)
        self.db.flush()
        return snapshot

    # -- stage: media --------------------------------------------------------

    def _stage_media(self, snapshot: PostSnapshot, data: PostData) -> StageOutcome:
        assert self.workdir is not None
        if data.post_type == "photo":
            return self._stage_photo_media(snapshot, data)
        return self._stage_video_media(snapshot, data)

    def _stage_video_media(self, snapshot: PostSnapshot, data: PostData) -> StageOutcome:
        assert self.workdir is not None
        candidates = []
        best = data.best_video
        if best:
            candidates.append(best)
        fallback = data.watermarked_fallback
        if fallback and fallback is not best:
            candidates.append(fallback)

        errors: list[str] = []
        original: media_utils.ProbeResult | None = None
        watermarked = False
        source_path: Path | None = None
        chosen = None
        for candidate in candidates:
            target = self.workdir / f"original_{candidate.format_id or 'source'}.mp4"
            try:
                self._download(candidate.url, target, referer="https://www.tiktok.com/")
                probe = self.ctx.media.probe(target)
                if not probe.has_video:
                    raise ExtractorError("downloaded file has no video stream")
                source_path, original, chosen = target, probe, candidate
                watermarked = candidate.watermarked
                break
            except Exception as exc:  # try the next rendition
                errors.append(f"{candidate.format_id or 'source'}: {exc}")
                target.unlink(missing_ok=True)

        if source_path is None or original is None or chosen is None:
            raise ExtractorError("no video rendition could be downloaded -- " + "; ".join(errors))
        self._local_original = source_path

        original_media = self._store(
            source_path,
            kind=MediaKind.original,
            content_type="video/mp4",
            filename=f"{data.post_id}.mp4",
            source_url=chosen.url,
            probe=original,
            snapshot=snapshot,
            label="Original file (unmodified)",
        )
        snapshot.media_sha256 = original_media.sha256
        snapshot.width = original.width
        snapshot.height = original.height
        snapshot.duration_seconds = original.duration_seconds
        snapshot.file_size_bytes = original_media.size_bytes
        snapshot.video_codec = original.video_codec
        snapshot.audio_codec = original.audio_codec
        snapshot.watermarked = watermarked

        # Web-optimised H.264/AAC copy. The original is never modified.
        web_path = self.workdir / "web.mp4"
        try:
            self.ctx.media.to_web_mp4(str(source_path), str(web_path))
            web_probe = self.ctx.media.probe(web_path)
            self._store(
                web_path,
                kind=MediaKind.web_mp4,
                content_type="video/mp4",
                filename=f"{data.post_id}_web.mp4",
                probe=web_probe,
                snapshot=snapshot,
                label="Web-optimised MP4 (H.264/AAC)",
            )
        except media_utils.MediaError as exc:
            log.warning("web transcode failed for %s: %s", data.post_id, exc)
            self.sub_missing.append("web_mp4")

        # Thumbnail + original cover
        thumb_path = self.workdir / "thumb.jpg"
        try:
            at = min(1.0, (original.duration_seconds or 0) / 2)
            self.ctx.media.thumbnail(str(source_path), str(thumb_path), at_seconds=at)
            thumb = self._store(thumb_path, kind=MediaKind.thumbnail, content_type="image/jpeg", filename="thumb.jpg", snapshot=snapshot)
            snapshot.post.thumbnail_media_id = thumb.id
        except media_utils.MediaError as exc:
            log.warning("thumbnail failed for %s: %s", data.post_id, exc)
            self.sub_missing.append("thumbnail")

        cover_url = data.origin_cover_url or data.cover_url
        if cover_url:
            cover_path = self.workdir / "cover.jpg"
            try:
                self._download(cover_url, cover_path)
                self._store(
                    cover_path,
                    kind=MediaKind.cover,
                    content_type=content_type_for(cover_url.split("?")[0], "image/jpeg"),
                    filename="cover.jpg",
                    source_url=cover_url,
                    snapshot=snapshot,
                    label="Original cover image",
                )
            except Exception as exc:
                log.warning("cover download failed for %s: %s", data.post_id, exc)
                self.sub_missing.append("cover")

        note = "watermarked source (no clean rendition was available)" if watermarked else "clean source"
        return StageOutcome("ok", note)

    def _stage_photo_media(self, snapshot: PostSnapshot, data: PostData) -> StageOutcome:
        assert self.workdir is not None
        images = data.images[: self.settings.max_carousel_images]
        if not images:
            raise ExtractorError("photo post has no images")

        stored: list[PostImage] = []
        failures = 0
        image_paths: list[Path] = []
        for position, image in enumerate(images):
            target = self.workdir / f"image_{position:03d}.jpg"
            try:
                self._download(image.url, target)
                media_file = self._store(
                    target,
                    kind=MediaKind.image,
                    content_type=content_type_for(image.url.split("?")[0], "image/jpeg"),
                    filename=f"{data.post_id}_{position + 1:02d}.jpg",
                    source_url=image.url,
                    position=position,
                    snapshot=snapshot,
                    label=f"Slide {position + 1}",
                )
                stored.append(
                    PostImage(
                        post_id=snapshot.post_id,
                        snapshot_id=snapshot.id,
                        position=position,
                        media_file_id=media_file.id,
                        width=image.width,
                        height=image.height,
                        source_url=image.url,
                        sha256=media_file.sha256,
                    )
                )
                image_paths.append(target)
            except Exception as exc:
                failures += 1
                log.warning("carousel image %s failed for %s: %s", position, data.post_id, exc)
        for row in stored:
            self.db.add(row)
        self.db.flush()

        if not stored:
            raise ExtractorError("no carousel image could be downloaded")

        # A stable hash for the set of images, so media changes between snapshots are detectable.
        import hashlib

        digest = hashlib.sha256()
        for row in stored:
            digest.update((row.sha256 or "").encode("ascii"))
        snapshot.media_sha256 = digest.hexdigest()
        snapshot.width = stored[0].width
        snapshot.height = stored[0].height
        snapshot.image_count = len(stored)
        snapshot.file_size_bytes = sum(
            self.db.get(MediaFile, row.media_file_id).size_bytes for row in stored if row.media_file_id
        )

        # Poster frame for listings
        try:
            thumb_path = self.workdir / "thumb.jpg"
            self.ctx.media.image_thumbnail(str(image_paths[0]), str(thumb_path))
            thumb = self._store(thumb_path, kind=MediaKind.thumbnail, content_type="image/jpeg", filename="thumb.jpg", snapshot=snapshot)
            snapshot.post.thumbnail_media_id = thumb.id
        except media_utils.MediaError as exc:
            log.warning("photo thumbnail failed: %s", exc)
            self.sub_missing.append("thumbnail")

        cover_url = data.image_cover_url or data.origin_cover_url or data.cover_url
        if cover_url:
            cover_path = self.workdir / "cover.jpg"
            try:
                self._download(cover_url, cover_path)
                self._store(cover_path, kind=MediaKind.cover, content_type="image/jpeg", filename="cover.jpg", source_url=cover_url, snapshot=snapshot)
            except Exception as exc:
                log.warning("photo cover failed: %s", exc)
                self.sub_missing.append("cover")

        note = f"{len(stored)} of {len(images)} images"
        if failures:
            note += f" ({failures} failed)"
            self.sub_missing.append(f"images:{failures}")
        return StageOutcome("ok" if failures == 0 else "partial", note)

    # -- stage: audio --------------------------------------------------------

    def _stage_audio(self, snapshot: PostSnapshot, data: PostData) -> StageOutcome:
        assert self.workdir is not None
        source: Path | None = None
        # Prefer the post's own audio track; for photo posts use the attached music.
        original = self.db.execute(
            select(MediaFile)
            .join(SnapshotMedia, SnapshotMedia.media_file_id == MediaFile.id)
            .where(SnapshotMedia.snapshot_id == snapshot.id, SnapshotMedia.role == MediaKind.original)
        ).scalar_one_or_none()

        if original is not None:
            # The media stage already downloaded the original into this job's work
            # directory. Reuse that copy: reading it back from object storage would be
            # a pointless round trip, and on a component retry the file is not there.
            local = self._local_original
            if local is not None and local.exists():
                source = local
            else:
                source = self.workdir / "audio_src.mp4"
                source.write_bytes(self.ctx.storage.get_bytes(original.object_key, original.bucket))
        elif data.sound and data.sound.play_url:
            source = self.workdir / "audio_src.m4a"
            self._download(data.sound.play_url, source)

        if source is None:
            return StageOutcome("skipped", "post has no audio")

        mp3_path = self.workdir / "audio.mp3"
        try:
            self.ctx.media.extract_audio(str(source), str(mp3_path), fmt="mp3")
            probe = self.ctx.media.probe(mp3_path)
            self._store(
                mp3_path,
                kind=MediaKind.audio,
                content_type="audio/mpeg",
                filename=f"{data.post_id}.mp3",
                source_url=data.sound.play_url if data.sound else None,
                probe=probe,
                snapshot=snapshot,
                label="Audio (MP3)",
            )
        except media_utils.MediaError as exc:
            raise ExtractorError(f"audio extraction failed: {exc}") from exc

        # Sound cover art
        if data.sound and data.sound.cover_url:
            cover_path = self.workdir / "sound_cover.jpg"
            try:
                self._download(data.sound.cover_url, cover_path)
                cover = self._store(cover_path, kind=MediaKind.sound_cover, content_type="image/jpeg", filename="sound_cover.jpg", snapshot=snapshot, label="Sound cover")
                if snapshot.post.sound_id:
                    sound = self.db.get(Sound, snapshot.post.sound_id)
                    if sound and not sound.cover_media_id:
                        sound.cover_media_id = cover.id
            except Exception as exc:
                log.info("sound cover failed: %s", exc)

        # Optional slideshow render for photo posts
        if data.post_type == "photo" and self.settings.render_slideshow_video:
            images = self.db.execute(
                select(MediaFile)
                .join(PostImage, PostImage.media_file_id == MediaFile.id)
                .where(PostImage.snapshot_id == snapshot.id)
                .order_by(PostImage.position)
            ).scalars().all()
            if images:
                local_images = []
                for index, image in enumerate(images):
                    target = self.workdir / f"slide_{index:03d}.jpg"
                    target.write_bytes(self.ctx.storage.get_bytes(image.object_key, image.bucket))
                    local_images.append(str(target))
                slide_path = self.workdir / "slideshow.mp4"
                try:
                    self.ctx.media.render_slideshow(local_images, str(mp3_path), str(slide_path))
                    self._store(
                        slide_path,
                        kind=MediaKind.slideshow_video,
                        content_type="video/mp4",
                        filename=f"{data.post_id}_slideshow.mp4",
                        probe=self.ctx.media.probe(slide_path),
                        snapshot=snapshot,
                        label="Rendered slideshow (images + audio)",
                    )
                except media_utils.MediaError as exc:
                    log.warning("slideshow render failed for %s: %s", data.post_id, exc)
                    self.sub_missing.append("slideshow_video")

        return StageOutcome("ok")

    # -- stage: creator ------------------------------------------------------

    def _stage_creator(self, snapshot: PostSnapshot, data: PostData) -> StageOutcome:
        creator_data: CreatorData | None = data.creator
        if creator_data is None or not creator_data.user_id:
            return StageOutcome("failed", "post data did not include a creator id")
        if self._existing_creator_snapshot(snapshot) is not None:
            return StageOutcome("ok", "creator profile already captured for this snapshot")

        creator = self.db.execute(select(Creator).where(Creator.tiktok_user_id == creator_data.user_id)).scalar_one_or_none()
        now = _utcnow()
        if creator is None:
            creator = Creator(
                tiktok_user_id=creator_data.user_id,
                sec_uid=creator_data.sec_uid,
                current_username=creator_data.username,
                current_display_name=creator_data.display_name,
                is_verified=creator_data.is_verified,
                is_private=creator_data.is_private,
                first_archived_at=now,
                last_archived_at=now,
            )
            self.db.add(creator)
            self.db.flush()
        else:
            creator.current_username = creator_data.username or creator.current_username
            creator.current_display_name = creator_data.display_name or creator.current_display_name
            creator.is_verified = creator_data.is_verified
            creator.is_private = creator_data.is_private
            creator.sec_uid = creator_data.sec_uid or creator.sec_uid
            creator.last_archived_at = now

        avatar_sha = None
        if creator_data.avatar_url and self.workdir is not None:
            avatar_path = self.workdir / "avatar.jpg"
            try:
                self._download(creator_data.avatar_url, avatar_path)
                avatar = self._store(
                    avatar_path,
                    kind=MediaKind.avatar,
                    content_type="image/jpeg",
                    filename="avatar.jpg",
                    source_url=creator_data.avatar_url,
                )
                creator.avatar_media_id = avatar.id
                avatar_sha = avatar.sha256
            except Exception as exc:
                log.warning("avatar download failed for %s: %s", creator_data.username, exc)
                self.sub_missing.append("avatar")

        creator_snapshot = CreatorSnapshot(
            creator_id=creator.id,
            captured_at=now,
            username=creator_data.username,
            display_name=creator_data.display_name,
            bio=creator_data.bio,
            bio_link=creator_data.bio_link,
            is_verified=creator_data.is_verified,
            is_private=creator_data.is_private,
            follower_count=creator_data.follower_count,
            following_count=creator_data.following_count,
            heart_count=creator_data.heart_count,
            video_count=creator_data.video_count,
            avatar_media_id=creator.avatar_media_id,
            avatar_sha256=avatar_sha,
            raw={"sec_uid": creator_data.sec_uid},
        )
        self.db.add(creator_snapshot)
        self.db.flush()
        self.db.add(SnapshotCreatorSnapshot(snapshot_id=snapshot.id, creator_snapshot_id=creator_snapshot.id))
        snapshot.post.creator_id = creator.id
        self.db.flush()
        return StageOutcome("ok")

    def _existing_creator_snapshot(self, snapshot: PostSnapshot) -> CreatorSnapshot | None:
        link = self.db.execute(
            select(SnapshotCreatorSnapshot).where(SnapshotCreatorSnapshot.snapshot_id == snapshot.id)
        ).scalars().first()
        return self.db.get(CreatorSnapshot, link.creator_snapshot_id) if link else None

    # -- stage: comments -----------------------------------------------------

    def _stage_comments(self, snapshot: PostSnapshot, data: PostData) -> StageOutcome:
        if not data.comments_available:
            return StageOutcome("unavailable", data.comments_unavailable_reason or "comments were not available")

        comments = sorted(data.comments, key=lambda c: c.like_count, reverse=True)
        top = [c for c in comments if not c.parent_comment_id][: self.settings.max_comments]
        top_ids = {c.comment_id for c in top}
        replies = [c for c in comments if c.parent_comment_id and c.parent_comment_id in top_ids]
        # All replies from the creator are kept, even when the parent is not in the top N.
        creator_replies = [c for c in comments if c.is_creator and c.parent_comment_id and c not in replies]
        selected = top + replies[: self.settings.max_comment_replies] + creator_replies

        for comment in selected:
            avatar_id = None
            if comment.avatar_url and self.workdir is not None:
                avatar_path = self.workdir / f"comment_avatar_{comment.comment_id}.jpg"
                try:
                    self._download(comment.avatar_url, avatar_path)
                    avatar = self._store(avatar_path, kind=MediaKind.comment_avatar, content_type="image/jpeg", filename="comment_avatar.jpg", source_url=comment.avatar_url)
                    avatar_id = avatar.id
                except Exception:
                    pass  # an avatar is never worth failing a comment over
            self.db.add(
                Comment(
                    snapshot_id=snapshot.id,
                    tiktok_comment_id=comment.comment_id,
                    parent_comment_id=comment.parent_comment_id,
                    text=comment.text,
                    user_id=comment.user_id,
                    username=comment.username,
                    display_name=comment.display_name,
                    avatar_media_id=avatar_id,
                    like_count=comment.like_count,
                    reply_count=comment.reply_count,
                    is_creator=comment.is_creator,
                    commented_at=comment.commented_at,
                )
            )
        self.db.flush()
        return StageOutcome("ok", f"{len(selected)} comments saved")

    # -- stage: transcript ---------------------------------------------------

    def _stage_transcript(self, snapshot: PostSnapshot, data: PostData) -> StageOutcome:
        assert self.workdir is not None
        # 1. TikTok's own captions, when the post exposes them.
        for track in data.subtitles:
            target = self.workdir / f"caption_{track.language or 'und'}.{track.format}"
            try:
                self._download(track.url, target)
                segments = textproc.parse_webvtt(target.read_text(encoding="utf-8", errors="replace"))
                if not segments:
                    continue
                self.db.add(
                    Transcript(
                        snapshot_id=snapshot.id,
                        language=track.language,
                        source=TranscriptSource.creator if track.source == "creator" else TranscriptSource.tiktok_auto,
                        is_machine_generated=track.source != "creator",
                        text=textproc.segments_to_text(segments),
                        segments=segments,
                        model=None,
                    )
                )
                self.db.flush()
                self._store_transcript_files(snapshot, segments, "tiktok")
                return StageOutcome("ok", f"TikTok captions ({track.language or 'unknown language'})")
            except Exception as exc:
                log.info("caption track failed for %s: %s", data.post_id, exc)

        # 2. Whisper, run in this worker only when configured; otherwise queued separately.
        if not self.settings.transcribe_inline:
            return StageOutcome("skipped", "queued for the transcription worker")

        audio = self.db.execute(
            select(MediaFile)
            .join(SnapshotMedia, SnapshotMedia.media_file_id == MediaFile.id)
            .where(SnapshotMedia.snapshot_id == snapshot.id, SnapshotMedia.role == MediaKind.audio)
        ).scalar_one_or_none()
        if audio is None:
            return StageOutcome("skipped", "no audio to transcribe")

        path = self.workdir / "transcribe.mp3"
        path.write_bytes(self.ctx.storage.get_bytes(audio.object_key, audio.bucket))
        try:
            result = transcribe_file(path)
        except TranscriptionError as exc:
            raise ExtractorError(str(exc)) from exc
        if not result.segments:
            return StageOutcome("ok", "no speech detected")
        self.save_transcript(snapshot, result)
        return StageOutcome("ok", f"Whisper ({result.model})")

    def save_transcript(self, snapshot: PostSnapshot, result) -> Transcript:
        """Persist a transcript and its downloadable files. Used by the transcription worker too."""
        transcript = Transcript(
            snapshot_id=snapshot.id,
            language=result.language,
            source=TranscriptSource.whisper,
            is_machine_generated=True,
            text=result.text,
            segments=result.segments,
            model=result.model,
        )
        self.db.add(transcript)
        self.db.flush()
        self._store_transcript_files(snapshot, result.segments, "whisper")
        return transcript

    def _store_transcript_files(self, snapshot: PostSnapshot, segments: list[dict], prefix: str) -> None:
        assert self.workdir is not None
        files = {
            MediaKind.transcript_txt: (textproc.segments_to_text(segments), "text/plain; charset=utf-8", "txt"),
            MediaKind.transcript_srt: (textproc.segments_to_srt(segments), "application/x-subrip", "srt"),
            MediaKind.transcript_vtt: (textproc.segments_to_vtt(segments), "text/vtt; charset=utf-8", "vtt"),
        }
        for kind, (content, ctype, ext) in files.items():
            path = self.workdir / f"transcript_{prefix}.{ext}"
            path.write_text(content, encoding="utf-8")
            self._store(
                path,
                kind=kind,
                content_type=ctype,
                filename=f"{snapshot.post.post_id}_transcript.{ext}",
                snapshot=snapshot,
                label=f"Transcript ({ext.upper()})",
            )

    # -- diff ----------------------------------------------------------------

    def _compute_diff(self, post: Post, snapshot: PostSnapshot) -> None:
        previous = None
        if snapshot.previous_snapshot_id:
            previous = self.db.get(PostSnapshot, snapshot.previous_snapshot_id)
        if previous is None:
            snapshot.has_text_diff = False
            snapshot.has_media_diff = False
            return

        current = {
            "description": snapshot.description,
            "hashtags": [h["name"] for h in (snapshot.hashtags or [])],
            "mentions": [m.get("username", "") for m in (snapshot.mentions or [])],
            "content_labels": list(snapshot.content_labels or []),
            "region": snapshot.region,
            "language": snapshot.language,
            "sound_title": snapshot.music_title,
            "sound_author": snapshot.music_author,
        }
        old = {
            "description": previous.description,
            "hashtags": [h["name"] for h in (previous.hashtags or [])],
            "mentions": [m.get("username", "") for m in (previous.mentions or [])],
            "content_labels": list(previous.content_labels or []),
            "region": previous.region,
            "language": previous.language,
            "sound_title": previous.music_title,
            "sound_author": previous.music_author,
        }
        diff = textproc.build_snapshot_diff(old, current)
        snapshot.text_diff = diff
        snapshot.has_text_diff = bool(diff["changed"])
        snapshot.has_media_diff = bool(snapshot.media_sha256 and previous.media_sha256 and snapshot.media_sha256 != previous.media_sha256)

        if snapshot.has_text_diff or snapshot.has_media_diff:
            post.edited_since_first_archive = post.edited_since_first_archive or snapshot.has_text_diff
            post.media_changed_since_first_archive = post.media_changed_since_first_archive or snapshot.has_media_diff

    # -- stage: timestamp ----------------------------------------------------

    def _stage_timestamp(self, snapshot: PostSnapshot, data: PostData) -> StageOutcome:
        files: list[ManifestFile] = []
        for link in self.db.execute(select(SnapshotMedia).where(SnapshotMedia.snapshot_id == snapshot.id)).scalars():
            media_file = self.db.get(MediaFile, link.media_file_id)
            if media_file is None:
                continue
            files.append(
                ManifestFile(
                    role=link.role.value if hasattr(link.role, "value") else str(link.role),
                    sha256=media_file.sha256,
                    size_bytes=media_file.size_bytes,
                    content_type=media_file.content_type,
                    position=link.position,
                    label=link.label,
                )
            )

        metadata = {
            "post_id": data.post_id,
            "post_type": data.post_type,
            "original_url": data.original_url,
            "description": snapshot.description,
            "hashtags": snapshot.hashtags,
            "mentions": snapshot.mentions,
            "posted_at": snapshot.post.posted_at,
            "region": snapshot.region,
            "language": snapshot.language,
            "content_labels": snapshot.content_labels,
            "stats": {
                "views": snapshot.view_count,
                "likes": snapshot.like_count,
                "comments": snapshot.comment_count,
                "shares": snapshot.share_count,
                "saves": snapshot.save_count,
                "reposts": snapshot.repost_count,
            },
            "media": {
                "sha256": snapshot.media_sha256,
                "width": snapshot.width,
                "height": snapshot.height,
                "duration_seconds": snapshot.duration_seconds,
                "video_codec": snapshot.video_codec,
                "audio_codec": snapshot.audio_codec,
                "watermarked": snapshot.watermarked,
                "image_count": snapshot.image_count,
            },
            "sound": {
                "id": data.sound.sound_id if data.sound else None,
                "title": snapshot.music_title,
                "author": snapshot.music_author,
                "is_original": snapshot.music_is_original,
            },
            "creator": {
                "user_id": data.creator.user_id if data.creator else None,
                "username": data.creator.username if data.creator else None,
            },
            "stages": snapshot.stages,
            "missing_components": snapshot.missing_components,
            "retry_log": snapshot.retry_log,
        }
        manifest = build_manifest(
            snapshot_id=snapshot.id,
            post_id=data.post_id,
            captured_at=snapshot.captured_at,
            original_url=data.original_url,
            metadata=metadata,
            files=files,
            extractor={"name": data.extractor_name, "version": data.extractor_version},
        )
        sealed = seal_manifest(manifest, self.ctx.signing_key, timestamp=self.ctx.timestamp)

        row = Manifest(
            snapshot_id=snapshot.id,
            canonical_json=sealed.canonical,
            manifest_sha256=sealed.manifest_sha256,
            signature_b64=sealed.signature_b64,
            signing_key_id=sealed.signing_key_id,
            public_key_b64=sealed.public_key_b64,
            ots_proof_b64=base64.b64encode(sealed.ots_proof).decode("ascii") if sealed.ots_proof else None,
            ots_status=sealed.ots_status,
        )
        self.db.add(row)
        self.db.flush()
        snapshot.manifest_id = row.id
        snapshot.ots_status = sealed.ots_status
        if sealed.ots_status == "failed":
            self.sub_missing.append("ots_proof")
            return StageOutcome("partial", "manifest signed; OpenTimestamps calendars were unreachable")
        if sealed.ots_status == "pending":
            return StageOutcome("ok", f"manifest {sealed.manifest_sha256[:12]}… signed (timestamping disabled)")
        return StageOutcome("ok", f"manifest {sealed.manifest_sha256[:12]}… signed and submitted")

    # -- finalise ------------------------------------------------------------

    def _finalise(self, post: Post, snapshot: PostSnapshot, data: PostData) -> None:
        post.latest_snapshot_id = snapshot.id
        post.snapshot_count = self.db.execute(
            select(func.count()).select_from(PostSnapshot).where(PostSnapshot.post_id == post.id)
        ).scalar_one()
        post.original_status = OriginalStatus.live
        post.original_status_checked_at = _utcnow()
        if post.original_status_changed_at is None:
            post.original_status_changed_at = _utcnow()
        self.db.flush()
        # Keeps the PostgreSQL tsvector current for the fallback search path.
        try:
            from .search import refresh_search_vector

            refresh_search_vector(self.db, post)
        except Exception as exc:  # noqa: BLE001 - search indexing is never worth failing an archive
            log.warning("search vector refresh failed for %s: %s", post.post_id, exc)
        # The first request for a post arrives before the post exists; count it now.
        try:
            from .service import ArchiveService

            ArchiveService(self.db).apply_pending_requests(post.post_id)
        except Exception as exc:  # noqa: BLE001
            log.warning("could not apply pending archive requests for %s: %s", post.post_id, exc)
        self.db.flush()


def build_context(
    db: Session,
    extractor: Extractor,
    *,
    settings: Settings | None = None,
    storage: Storage | None = None,
    media: media_utils.MediaProcessor | None = None,
    signing_key: SigningKey | None = None,
    **kwargs,
) -> PipelineContext:
    settings = settings or get_settings()
    return PipelineContext(
        db=db,
        settings=settings,
        extractor=extractor,
        storage=storage or Storage(settings),
        media=media or media_utils.MediaProcessor(settings),
        signing_key=signing_key or SigningKey.load_or_create(settings.signing_key_path),
        http_client=kwargs.pop("http_client", None) or getattr(extractor, "http_client", None),
        **kwargs,
    )
