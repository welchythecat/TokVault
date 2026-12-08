"""Celery tasks. Each task owns its database session and never leaves it open."""

from __future__ import annotations

import base64
import logging
from datetime import datetime, timedelta, timezone

from celery import shared_task
from sqlalchemy import select

from ..config import get_settings
from ..db import SessionLocal
from ..extractor.browser import BrowserExtractor
from ..extractor.composite import CompositeExtractor
from ..extractor.tiktok_page import TikTokPageExtractor
from ..extractor.ytdlp import YtDlpExtractor
from ..manifest import inspect_ots_proof, upgrade_ots_proof
from ..models import (
    ArchiveJob,
    Creator,
    JobStage,
    Manifest,
    MediaFile,
    Mirror,
    Post,
    PostSnapshot,
    SnapshotMedia,
    StorageTier,
    Tracker,
    Watch,
)
from ..pipeline import ArchivePipeline, PipelineError, build_context
from ..search import search_index
from ..storage import Storage

log = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(timezone.utc)


_extractor = None


def get_extractor() -> CompositeExtractor:
    """Process-wide extractor. The HTTP client (and its visitor cookie) is reused across jobs."""
    global _extractor
    if _extractor is None:
        settings = get_settings()
        page = TikTokPageExtractor(
            user_agent=settings.extractor_user_agent,
            timeout=settings.extractor_timeout_seconds,
            max_retries=settings.extractor_max_retries,
        )
        sources = [page, YtDlpExtractor(binary=settings.ytdlp_bin)]
        if settings.enable_browser_extractor:
            sources.append(BrowserExtractor(enabled=True))
        _extractor = CompositeExtractor(sources)
    return _extractor


def _set_stage(db, job: ArchiveJob, stage: JobStage, progress: int, note: str = "") -> None:
    job.status = stage
    job.progress = progress
    job.stage_history = list(job.stage_history or []) + [
        {"stage": stage.value, "at": _now().isoformat(), "note": note}
    ]
    if job.started_at is None:
        job.started_at = _now()
    db.commit()


def _index_snapshot(db, snapshot: PostSnapshot) -> None:
    post = snapshot.post
    try:
        document = search_index.build_document(
            post,
            snapshot,
            post.creator,
            post.sound,
            list(snapshot.transcripts),
            [c for c in snapshot.comments if not c.is_hidden],
        )
        search_index.index_post(document)
    except Exception as exc:  # indexing must never fail an archive
        log.warning("search indexing failed for %s: %s", post.post_id, exc)


# --------------------------------------------------------------------------- archive


@shared_task(name="tokvault.archive_post", bind=True, max_retries=0)
def archive_post_task(self, job_id: str) -> dict:
    db = SessionLocal()
    try:
        job = db.get(ArchiveJob, job_id)
        if job is None:
            return {"status": "error", "error": "job not found"}
        if job.status in (JobStage.complete, JobStage.failed):
            return {"status": "skipped", "reason": f"job already {job.status.value}"}

        settings = get_settings()
        extractor = get_extractor()
        storage = Storage(settings)
        only_stages = None
        if job.component_retry:
            only_stages = [JobStage(s) for s in job.component_retry.split(",") if s in JobStage._value2member_map_]

        def on_progress(stage: JobStage, percent: int, note: str) -> None:
            _set_stage(db, job, stage, percent, note)

        ctx = build_context(
            db,
            extractor,
            settings=settings,
            storage=storage,
            job_id=job.id,
            source=job.source,
            captured_by_user_id=job.requested_by_user_id,
            on_progress=on_progress,
        )
        pipeline = ArchivePipeline(ctx)
        username = None
        if job.canonical_url and "/@" in job.canonical_url:
            username = job.canonical_url.split("/@", 1)[1].split("/", 1)[0]

        try:
            snapshot = pipeline.run(
                job.post_id,
                username,
                input_url=job.input_url,
                snapshot_id=job.snapshot_id if (job.component_retry or job.retry_of_job_id) else None,
                only_stages=only_stages,
            )
        except PipelineError as exc:
            job.status = JobStage.failed
            job.error = str(exc)[:2000]
            job.finished_at = _now()
            job.stage_history = list(job.stage_history or []) + [
                {"stage": JobStage.failed.value, "at": _now().isoformat(), "note": str(exc)[:300]}
            ]
            # A post that no longer exists is itself a finding: record it.
            post = db.execute(select(Post).where(Post.post_id == job.post_id)).scalar_one_or_none()
            if post is not None and exc.status in ("deleted", "private"):
                post.original_status = exc.status
                post.original_status_changed_at = _now()
                post.original_status_checked_at = _now()
            db.commit()
            return {"status": "failed", "error": str(exc), "job_id": job.id}

        job.snapshot_id = snapshot.id
        job.status = JobStage.complete
        job.progress = 100
        job.finished_at = _now()
        job.stage_history = list(job.stage_history or []) + [
            {"stage": JobStage.complete.value, "at": _now().isoformat(), "note": "complete"}
        ]
        db.commit()

        _index_snapshot(db, snapshot)

        # Follow-up work is queued, never run inline.
        transcribe_snapshot.apply_async(args=[snapshot.id], queue="transcribe")
        if job.mirror_requested and settings.mirror_enabled:
            mirror_snapshot.apply_async(args=[snapshot.id], queue="mirror")
        return {"status": "complete", "job_id": job.id, "snapshot_id": snapshot.id}
    except Exception as exc:  # noqa: BLE001
        log.exception("archive job %s crashed", job_id)
        try:
            job = db.get(ArchiveJob, job_id)
            if job is not None:
                job.status = JobStage.failed
                job.error = f"{type(exc).__name__}: {exc}"[:2000]
                job.finished_at = _now()
                db.commit()
        except Exception:
            db.rollback()
        return {"status": "failed", "error": str(exc), "job_id": job_id}
    finally:
        db.close()


# --------------------------------------------------------------------------- transcription


@shared_task(name="tokvault.transcribe_snapshot", bind=True, max_retries=1)
def transcribe_snapshot(self, snapshot_id: str) -> dict:
    """Whisper transcription for a snapshot that has audio but no transcript."""
    db = SessionLocal()
    try:
        snapshot = db.get(PostSnapshot, snapshot_id)
        if snapshot is None:
            return {"status": "skipped", "reason": "snapshot not found"}
        if snapshot.transcripts:
            return {"status": "skipped", "reason": "transcript already exists"}

        audio = db.execute(
            select(MediaFile)
            .join(SnapshotMedia, SnapshotMedia.media_file_id == MediaFile.id)
            .where(SnapshotMedia.snapshot_id == snapshot.id, SnapshotMedia.role == "audio")
        ).scalars().first()
        if audio is None:
            return {"status": "skipped", "reason": "no audio"}

        settings = get_settings()
        if audio.storage_tier is not StorageTier.hot:
            Storage(settings).restore_to_hot(audio.object_key)
            audio.storage_tier = StorageTier.hot
            audio.bucket = settings.s3_bucket_hot
            audio.cold_key = audio.object_key
            audio.restored_at = _now()
            db.commit()

        data = Storage(settings).get_bytes(audio.object_key, audio.bucket)
        from ..transcribe import TranscriptionError, transcribe_bytes

        try:
            result = transcribe_bytes(data, suffix=".mp3")
        except TranscriptionError as exc:
            stages = dict(snapshot.stages or {})
            stages["transcript"] = {"status": "failed", "note": str(exc)[:400], "at": _now().isoformat()}
            snapshot.stages = stages
            missing = list(snapshot.missing_components or [])
            if "transcript" not in missing:
                missing.append("transcript")
            snapshot.missing_components = missing
            db.commit()
            return {"status": "failed", "error": str(exc)}

        if not result.segments:
            stages = dict(snapshot.stages or {})
            stages["transcript"] = {"status": "ok", "note": "no speech detected", "at": _now().isoformat()}
            snapshot.stages = stages
            snapshot.missing_components = [m for m in (snapshot.missing_components or []) if m != "transcript"]
            db.commit()
            return {"status": "complete", "note": "no speech detected"}

        from ..pipeline import ArchivePipeline, PipelineContext
        import tempfile
        from pathlib import Path
        from ..media import MediaProcessor
        from ..manifest import SigningKey

        ctx = PipelineContext(
            db=db,
            settings=settings,
            extractor=get_extractor(),
            storage=Storage(settings),
            media=MediaProcessor(settings),
            signing_key=SigningKey.load_or_create(settings.signing_key_path),
        )
        pipeline = ArchivePipeline(ctx)
        with tempfile.TemporaryDirectory(prefix="tokvault-transcribe-") as tmp:
            pipeline.workdir = Path(tmp)
            pipeline._current_stage = "transcript"
            pipeline.save_transcript(snapshot, result)
        stages = dict(snapshot.stages or {})
        stages["transcript"] = {"status": "ok", "note": f"Whisper ({result.model})", "at": _now().isoformat()}
        snapshot.stages = stages
        snapshot.missing_components = [m for m in (snapshot.missing_components or []) if m != "transcript"]
        db.commit()
        _index_snapshot(db, snapshot)
        return {"status": "complete", "segments": len(result.segments)}
    finally:
        db.close()


@shared_task(name="tokvault.reap_stale_jobs")
def reap_stale_jobs(queued_minutes: int = 10, running_minutes: int = 120) -> dict:
    """Recover jobs that were never picked up, and fail ones that stopped reporting.

    A job can be left ``queued`` when its enqueue failed (broker outage) or when the
    message was lost. While it sits there the API treats the post as "already in
    progress" and refuses new submissions, so it must be recovered automatically.
    """
    db = SessionLocal()
    try:
        now = _now()
        requeued = failed = 0

        stale_queued = db.execute(
            select(ArchiveJob).where(
                ArchiveJob.status == JobStage.queued,
                ArchiveJob.created_at < now - timedelta(minutes=queued_minutes),
            )
        ).scalars().all()
        for job in stale_queued:
            queue = "archive-auto" if job.priority == "automated" else "archive"
            try:
                archive_post_task.apply_async(args=[job.id], queue=queue)
                job.stage_history = list(job.stage_history or []) + [
                    {"stage": "queued", "at": now.isoformat(), "note": "re-enqueued by reaper"}
                ]
                requeued += 1
            except Exception as exc:  # noqa: BLE001
                job.status = JobStage.failed
                job.error = f"Could not be re-enqueued: {exc}"[:2000]
                job.finished_at = now
                failed += 1
            db.commit()

        abandoned = db.execute(
            select(ArchiveJob).where(
                ArchiveJob.status.notin_([JobStage.queued, JobStage.complete, JobStage.failed]),
                ArchiveJob.started_at.is_not(None),
                ArchiveJob.started_at < now - timedelta(minutes=running_minutes),
            )
        ).scalars().all()
        for job in abandoned:
            job.status = JobStage.failed
            job.error = "The worker stopped reporting progress; the job was abandoned."
            job.finished_at = now
            failed += 1
            db.commit()

        return {"requeued": requeued, "failed": failed}
    finally:
        db.close()


# --------------------------------------------------------------------------- polling


@shared_task(name="tokvault.poll_watches")
def poll_watches() -> dict:
    """Check watched creators for new posts and archive them.

    TikTok does not expose a creator's post list to anonymous visitors. When the
    listing comes back empty the watch records that it was checked and why nothing
    could be discovered -- it does not pretend the creator has not posted.
    """
    db = SessionLocal()
    queued = 0
    checked = 0
    try:
        now = _now()
        watches = db.execute(
            select(Watch).where(Watch.enabled.is_(True), (Watch.next_check_at.is_(None)) | (Watch.next_check_at <= now))
        ).scalars().all()
        extractor = get_extractor()
        for watch in watches:
            creator = db.get(Creator, watch.creator_id)
            if creator is None:
                continue
            checked += 1
            interval = max(watch.poll_interval_minutes, get_settings().watch_poll_min_minutes)
            watch.last_checked_at = now
            watch.next_check_at = now + timedelta(minutes=interval)
            try:
                post_ids = extractor.list_creator_posts(creator.current_username, limit=20)
                if not post_ids:
                    watch.last_error = (
                        "TikTok did not return this creator's post list to an anonymous visitor, "
                        "so new posts could not be discovered automatically."
                    )
                else:
                    watch.last_error = None
                    for post_id in post_ids:
                        post = db.execute(select(Post).where(Post.post_id == post_id)).scalar_one_or_none()
                        if post is not None:
                            continue
                        job = ArchiveJob(
                            post_id=post_id,
                            input_url=f"https://www.tiktok.com/@{creator.current_username}/video/{post_id}",
                            canonical_url=f"https://www.tiktok.com/@{creator.current_username}/video/{post_id}",
                            requested_by_user_id=watch.user_id,
                            priority="automated",
                            source="watch",
                            status=JobStage.queued,
                            stage_history=[{"stage": "queued", "at": now.isoformat(), "note": "watch"}],
                        )
                        db.add(job)
                        db.flush()
                        watch.posts_auto_archived = (watch.posts_auto_archived or 0) + 1
                        archive_post_task.apply_async(args=[job.id], queue="archive-auto")
                        queued += 1
            except Exception as exc:  # noqa: BLE001
                watch.last_error = str(exc)[:500]
            db.commit()
        return {"checked": checked, "queued": queued}
    finally:
        db.close()


@shared_task(name="tokvault.poll_trackers")
def poll_trackers() -> dict:
    db = SessionLocal()
    queued = 0
    try:
        now = _now()
        trackers = db.execute(
            select(Tracker).where(Tracker.enabled.is_(True), (Tracker.next_check_at.is_(None)) | (Tracker.next_check_at <= now))
        ).scalars().all()
        extractor = get_extractor()
        today = now.date().isoformat()
        for tracker in trackers:
            if tracker.starts_at and now < tracker.starts_at:
                continue
            if tracker.ends_at and now > tracker.ends_at:
                tracker.enabled = False
                db.commit()
                continue
            if tracker.archived_today_date != today:
                tracker.archived_today_date = today
                tracker.archived_today = 0
            tracker.last_checked_at = now
            tracker.next_check_at = now + timedelta(minutes=120)
            try:
                if tracker.kind.value == "hashtag":
                    post_ids = extractor.list_hashtag_posts(tracker.value, sort=tracker.sort, limit=30)
                else:
                    post_ids = extractor.list_sound_posts(tracker.value, limit=30)
                if not post_ids:
                    tracker.last_error = "TikTok did not return posts for this tracker to an anonymous visitor."
                else:
                    tracker.last_error = None
                for post_id in post_ids:
                    if tracker.archived_today >= tracker.max_posts_per_day:
                        break
                    if db.execute(select(Post).where(Post.post_id == post_id)).scalar_one_or_none():
                        continue
                    url = f"https://www.tiktok.com/video/{post_id}"
                    job = ArchiveJob(
                        post_id=post_id,
                        input_url=url,
                        canonical_url=url,
                        requested_by_user_id=tracker.user_id,
                        priority="automated",
                        source="tracker",
                        status=JobStage.queued,
                        stage_history=[{"stage": "queued", "at": now.isoformat(), "note": f"{tracker.kind.value}:{tracker.value}"}],
                    )
                    db.add(job)
                    db.flush()
                    tracker.archived_today += 1
                    tracker.posts_archived = (tracker.posts_archived or 0) + 1
                    archive_post_task.apply_async(args=[job.id], queue="archive-auto")
                    queued += 1
            except Exception as exc:  # noqa: BLE001
                tracker.last_error = str(exc)[:500]
            db.commit()
        return {"queued": queued}
    finally:
        db.close()


@shared_task(name="tokvault.check_original_status")
def check_original_status(batch_size: int = 200) -> dict:
    """Re-check whether originals are still available. Prioritises posts not checked recently."""
    db = SessionLocal()
    try:
        now = _now()
        posts = db.execute(
            select(Post)
            .where(Post.is_hidden.is_(False))
            .order_by(Post.original_status_checked_at.asc().nulls_first())
            .limit(batch_size)
        ).scalars().all()
        extractor = get_extractor()
        changes = 0
        for post in posts:
            username = post.creator.current_username if post.creator else None
            status = extractor.check_post_status(post.post_id, username)
            post.original_status_checked_at = now
            if status != post.original_status.value:
                post.original_status = status
                post.original_status_changed_at = now
                changes += 1
            db.commit()
        return {"checked": len(posts), "changed": changes}
    finally:
        db.close()


@shared_task(name="tokvault.upgrade_ots_proofs")
def upgrade_ots_proofs(batch_size: int = 100) -> dict:
    """Ask the calendars whether pending proofs have been anchored in Bitcoin yet."""
    db = SessionLocal()
    try:
        manifests = db.execute(
            select(Manifest).where(Manifest.ots_status.in_(["calendar", "pending"])).limit(batch_size)
        ).scalars().all()
        upgraded = 0
        for manifest in manifests:
            if not manifest.ots_proof_b64:
                continue
            proof = base64.b64decode(manifest.ots_proof_b64)
            try:
                new_proof, info = upgrade_ots_proof(proof)
            except Exception as exc:  # noqa: BLE001
                log.info("OTS upgrade failed for %s: %s", manifest.id, exc)
                continue
            if info["status"] == "bitcoin":
                manifest.ots_proof_b64 = base64.b64encode(new_proof).decode("ascii")
                manifest.ots_status = "bitcoin"
                manifest.bitcoin_block_height = info["bitcoin"]["block_height"]
                manifest.upgraded_at = _now()
                snapshot = db.get(PostSnapshot, manifest.snapshot_id)
                if snapshot is not None:
                    snapshot.ots_status = "bitcoin"
                upgraded += 1
            db.commit()
        return {"checked": len(manifests), "upgraded": upgraded}
    finally:
        db.close()


# --------------------------------------------------------------------------- mirroring / tiering


@shared_task(name="tokvault.mirror_snapshot", bind=True, max_retries=2)
def mirror_snapshot(self, snapshot_id: str) -> dict:
    """Upload a snapshot (media + metadata + manifest) to archive.org and Save Page Now."""
    db = SessionLocal()
    try:
        settings = get_settings()
        if not settings.mirror_enabled or not settings.ia_access_key:
            return {"status": "skipped", "reason": "mirroring is not configured"}
        snapshot = db.get(PostSnapshot, snapshot_id)
        if snapshot is None:
            return {"status": "skipped", "reason": "snapshot not found"}
        post = snapshot.post

        mirror = db.execute(select(Mirror).where(Mirror.snapshot_id == snapshot.id)).scalars().first()
        if mirror is None:
            mirror = Mirror(snapshot_id=snapshot.id, target="archive.org", status="pending")
            db.add(mirror)
            db.flush()

        from ..mirror import ArchiveOrgMirror

        client = ArchiveOrgMirror(settings)
        stamp = snapshot.captured_at.strftime("%Y%m%d%H%M%S")
        identifier = f"tokvault-{post.post_id}-{stamp}"
        mirror.status = "uploading"
        mirror.identifier = identifier
        db.commit()

        result = client.upload_snapshot(db, snapshot, identifier)
        mirror.status = "done"
        mirror.item_url = result.get("item_url")
        mirror.wayback_url = result.get("wayback_url")
        mirror.files = result.get("files", [])
        db.commit()
        return {"status": "done", "item_url": mirror.item_url, "wayback_url": mirror.wayback_url}
    except Exception as exc:  # noqa: BLE001
        log.exception("mirror failed for snapshot %s", snapshot_id)
        try:
            mirror = db.execute(select(Mirror).where(Mirror.snapshot_id == snapshot_id)).scalars().first()
            if mirror is not None:
                mirror.status = "failed"
                mirror.error = str(exc)[:1000]
                db.commit()
        except Exception:
            db.rollback()
        return {"status": "failed", "error": str(exc)}
    finally:
        db.close()


@shared_task(name="tokvault.tier_storage")
def tier_storage(batch_size: int = 500) -> dict:
    """Move media that nobody has viewed for ``cold_after_days`` to the cold tier.

    Thumbnails, covers, avatars and transcripts always stay hot so pages load instantly.
    """
    db = SessionLocal()
    try:
        settings = get_settings()
        storage = Storage(settings)
        cutoff = _now() - timedelta(days=settings.cold_after_days)
        always_hot = {"thumbnail", "cover", "sound_cover", "avatar", "comment_avatar",
                      "transcript_txt", "transcript_srt", "transcript_vtt", "manifest", "ots_proof", "subtitle"}
        candidates = db.execute(
            select(MediaFile)
            .where(
                MediaFile.storage_tier == StorageTier.hot,
                MediaFile.kind.notin_(always_hot),
                MediaFile.created_at < cutoff,
                (MediaFile.last_viewed_at.is_(None)) | (MediaFile.last_viewed_at < cutoff),
            )
            .limit(batch_size)
        ).scalars().all()
        moved = 0
        for media in candidates:
            try:
                storage.move_to_cold(media.object_key)
                media.storage_tier = StorageTier.cold
                media.bucket = settings.s3_bucket_cold
                media.cold_key = media.object_key
                media.moved_to_cold_at = _now()
                moved += 1
                db.commit()
            except Exception as exc:  # noqa: BLE001
                log.warning("tiering failed for %s: %s", media.sha256, exc)
                db.rollback()
        return {"moved": moved, "candidates": len(candidates)}
    finally:
        db.close()


@shared_task(name="tokvault.sweep_unreferenced_media")
def sweep_unreferenced_media(min_age_hours: int = 48) -> dict:
    """Delete media files no snapshot, creator or comment references any more.

    Retries remove links but keep the (shared, content-addressed) files; this task
    reclaims the ones that ended up with no references at all.
    """
    db = SessionLocal()
    try:
        cutoff = _now() - timedelta(hours=min_age_hours)
        storage = Storage(get_settings())
        referenced = set(
            row[0] for row in db.execute(select(SnapshotMedia.media_file_id).distinct())
        )
        removed = 0
        files = db.execute(select(MediaFile).where(MediaFile.created_at < cutoff)).scalars().all()
        for media in files:
            if media.id in referenced:
                continue
            if db.execute(select(PostSnapshot).where(PostSnapshot.thumbnail_media_id == media.id).limit(1)).scalars().first():
                continue
            if db.execute(select(Post).where(Post.thumbnail_media_id == media.id).limit(1)).scalars().first():
                continue
            if db.execute(select(Creator).where(Creator.avatar_media_id == media.id).limit(1)).scalars().first():
                continue
            try:
                storage.delete(media.object_key, media.bucket)
            except Exception as exc:  # noqa: BLE001
                log.warning("could not delete %s: %s", media.object_key, exc)
                continue
            db.delete(media)
            removed += 1
            db.commit()
        return {"removed": removed}
    finally:
        db.close()
