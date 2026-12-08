"""Archive service: the logic behind "Archive this URL".

Responsibilities
----------------
* Validate and normalise the URL (short links are resolved).
* Decide between a fresh archive, a recapture, and a plain request-count bump.
* De-duplicate archive requests so the counter counts *people*, not refreshes.
* Create the job row and enqueue it on the right Celery queue.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .config import get_settings
from .models import (
    ArchiveJob,
    ArchiveRequest,
    JobPriority,
    JobStage,
    Post,
    PostSnapshot,
    User,
)
from .urls import ParsedTikTokURL, TikTokURLError, parse_tiktok_url, resolve_short_link

log = logging.getLogger(__name__)


class RateLimited(Exception):
    pass


class QueueUnavailable(Exception):
    """The job could not be handed to the worker queue."""


@dataclass
class ArchiveSubmission:
    job: ArchiveJob | None  # None when the post is already archived and no recapture was asked for
    post: Post | None
    snapshot: PostSnapshot | None
    already_archived: bool
    request_counted: bool
    message: str


def requester_key(user: User | None, ip: str | None) -> str:
    """Stable, non-reversible key for a requester: account id, or a hash of the IP."""
    if user is not None:
        return f"user:{user.id}"
    raw = (ip or "unknown").strip()
    return "ip:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _now() -> datetime:
    return datetime.now(timezone.utc)


class ArchiveService:
    def __init__(self, db: Session, settings=None) -> None:
        self.db = db
        self.settings = settings or get_settings()

    # -- URL handling --------------------------------------------------------

    def normalise(self, raw_url: str) -> ParsedTikTokURL:
        parsed = parse_tiktok_url(raw_url)
        if not parsed.post_id:
            parsed = resolve_short_link(parsed, user_agent=self.settings.extractor_user_agent)
        return parsed

    # -- lookups -------------------------------------------------------------

    def get_post(self, post_id: str) -> Post | None:
        return self.db.execute(select(Post).where(Post.post_id == post_id)).scalar_one_or_none()

    def latest_snapshot(self, post: Post) -> PostSnapshot | None:
        return self.db.execute(
            select(PostSnapshot)
            .where(PostSnapshot.post_id == post.id, PostSnapshot.is_hidden.is_(False))
            .order_by(PostSnapshot.captured_at.desc())
            .limit(1)
        ).scalar_one_or_none()

    def active_job(self, post_id: str) -> ArchiveJob | None:
        return self.db.execute(
            select(ArchiveJob)
            .where(
                ArchiveJob.post_id == post_id,
                ArchiveJob.status.notin_([JobStage.complete, JobStage.failed]),
            )
            .order_by(ArchiveJob.created_at.desc())
            .limit(1)
        ).scalar_one_or_none()

    # -- request counting ----------------------------------------------------

    def count_request(self, post_id: str, key: str, user: User | None, job_id: str | None) -> bool:
        """Record an archive request. Returns True if it incremented the counter.

        A requester is counted once per post per dedup window (default 24h), so
        repeated submissions by the same person do not inflate the number. The
        window is measured from the requester's *most recent* request of any kind:
        counting only "counted" rows would let a not-counted request shadow an
        expired one indefinitely, so a requester who kept re-submitting would never
        be counted again.
        """
        window_start = _now() - timedelta(hours=self.settings.archive_dedup_window_hours)
        recent = self.db.execute(
            select(ArchiveRequest).where(
                ArchiveRequest.post_id == post_id,
                ArchiveRequest.requester_key == key,
                ArchiveRequest.requested_at >= window_start,
            ).limit(1)
        ).scalar_one_or_none()
        counted = recent is None
        self.db.add(
            ArchiveRequest(
                post_id=post_id,
                requester_key=key,
                user_id=user.id if user else None,
                job_id=job_id,
                counted=counted,
                applied=False,
            )
        )
        self.db.flush()
        # If the post already exists the count is applied now; otherwise it is applied
        # by apply_pending_requests() as soon as the first snapshot creates the post.
        self.apply_pending_requests(post_id)
        return counted

    def apply_pending_requests(self, post_id: str) -> int:
        """Add every counted-but-unapplied request for a post to its counter.

        Called at submission time and again when a snapshot is created, so the first
        request for a new post is counted too.
        """
        post = self.get_post(post_id)
        if post is None:
            return 0
        pending = self.db.execute(
            select(ArchiveRequest).where(
                ArchiveRequest.post_id == post_id,
                ArchiveRequest.counted.is_(True),
                ArchiveRequest.applied.is_(False),
            )
        ).scalars().all()
        for request in pending:
            request.applied = True
        if pending:
            post.archive_request_count = (post.archive_request_count or 0) + len(pending)
            self.db.flush()
        return len(pending)

    # -- rate limiting -------------------------------------------------------

    def enforce_rate_limit(self, user: User | None, ip: str | None) -> None:
        if user is not None:
            return  # logged-in users are limited by the general API limiter
        window_start = _now() - timedelta(hours=1)
        key = requester_key(None, ip)
        recent = self.db.execute(
            select(func.count())
            .select_from(ArchiveRequest)
            .where(ArchiveRequest.requester_key == key, ArchiveRequest.requested_at >= window_start)
        ).scalar_one()
        if recent >= self.settings.anonymous_archive_rate_per_hour:
            raise RateLimited(
                f"Too many archive requests from this address. "
                f"Anonymous archiving is limited to {self.settings.anonymous_archive_rate_per_hour} per hour; "
                "sign in for a higher limit."
            )

    # -- submission ----------------------------------------------------------

    def submit(
        self,
        raw_url: str,
        *,
        user: User | None = None,
        ip: str | None = None,
        recapture: bool = False,
        mirror: bool | None = None,
        source: str = "manual",
        priority: JobPriority | None = None,
        enqueue: bool = True,
    ) -> ArchiveSubmission:
        """Handle one "Archive" submission.

        * Already archived, no recapture: bump the request counter, return the post.
        * Already archived, recapture: queue a new timestamped snapshot.
        * New: queue the first snapshot.
        """
        parsed = self.normalise(raw_url)
        post = self.get_post(parsed.post_id)
        key = requester_key(user, ip)

        # The anonymous limit covers every submission, including repeats of a post
        # that is already archived or in progress: otherwise hammering one URL would
        # never consume the budget.
        self.enforce_rate_limit(user, ip)

        if post is not None and not recapture:
            counted = self.count_request(parsed.post_id, key, user, None)
            self.db.commit()
            snapshot = self.latest_snapshot(post)
            return ArchiveSubmission(
                job=None,
                post=post,
                snapshot=snapshot,
                already_archived=True,
                request_counted=counted,
                message=(
                    "Already archived. Your request has been counted."
                    if counted
                    else "Already archived. You have already requested this recently, so the counter was not incremented."
                ),
            )

        existing_job = self.active_job(parsed.post_id)
        if existing_job is not None and not recapture:
            counted = self.count_request(parsed.post_id, key, user, existing_job.id)
            self.db.commit()
            return ArchiveSubmission(
                job=existing_job,
                post=post,
                snapshot=None,
                already_archived=False,
                request_counted=counted,
                message="An archive of this post is already in progress.",
            )

        # The post row itself is created by the first snapshot, not here.
        job = ArchiveJob(
            post_id=parsed.post_id,
            input_url=raw_url[:1000],
            canonical_url=parsed.canonical_url,
            requested_by_user_id=user.id if user else None,
            requester_ip=ip,
            requester_key=key,
            priority=priority or (JobPriority.recapture if recapture else JobPriority.manual),
            source=source,
            status=JobStage.queued,
            mirror_requested=self.settings.mirror_per_request_default if mirror is None else mirror,
            is_recapture=recapture,
            stage_history=[{"stage": JobStage.queued.value, "at": _now().isoformat(), "note": "queued"}],
        )
        self.db.add(job)
        self.db.flush()
        counted = self.count_request(parsed.post_id, key, user, job.id)
        self.db.commit()

        if enqueue:
            _enqueue(job)

        return ArchiveSubmission(
            job=job,
            post=post,
            snapshot=None,
            already_archived=False,
            request_counted=counted,
            message="Queued for archiving.",
        )

    def retry_components(
        self,
        job_id: str,
        components: list[str],
        *,
        user: User | None = None,
        ip: str | None = None,
        enqueue: bool = True,
    ) -> ArchiveJob:
        """Queue a per-component retry of an existing snapshot."""
        original = self.db.get(ArchiveJob, job_id)
        if original is None:
            raise ValueError("job not found")
        snapshot = None
        if original.snapshot_id:
            snapshot = self.db.get(PostSnapshot, original.snapshot_id)
        if snapshot is None:
            post = self.get_post(original.post_id)
            snapshot = self.latest_snapshot(post) if post else None
        if snapshot is None:
            raise ValueError("this job has no snapshot to retry; submit the URL again")

        job = ArchiveJob(
            post_id=original.post_id,
            input_url=original.input_url,
            canonical_url=original.canonical_url,
            requested_by_user_id=user.id if user else original.requested_by_user_id,
            requester_ip=ip or original.requester_ip,
            requester_key=requester_key(user, ip) if (user or ip) else original.requester_key,
            priority=JobPriority.manual,
            source="retry",
            status=JobStage.queued,
            is_recapture=False,
            retry_of_job_id=original.id,
            component_retry=",".join(components),
            snapshot_id=snapshot.id,
            stage_history=[{"stage": JobStage.queued.value, "at": _now().isoformat(), "note": f"retry {','.join(components)}"}],
        )
        self.db.add(job)
        self.db.commit()
        if enqueue:
            _enqueue(job)
        return job


def _enqueue(job: ArchiveJob) -> None:
    """Send the job to the queue for its priority class.

    The project's Celery app must be imported before the task module: ``shared_task``
    binds to whichever app is current, and without this import the web process would
    publish to Celery's default AMQP broker instead of the configured Redis one.
    """
    from .workers.celery_app import celery_app  # noqa: F401  (registers the app)
    from .workers.tasks import archive_post_task

    queue = "archive-auto" if job.priority is JobPriority.automated else "archive"
    try:
        archive_post_task.apply_async(args=[job.id], queue=queue)
    except Exception as exc:  # noqa: BLE001 - broker down, misconfigured, etc.
        log.exception("could not enqueue archive job %s", job.id)
        job.status = JobStage.failed
        job.error = f"The job queue is unavailable: {exc}"[:2000]
        job.finished_at = _now()
        raise QueueUnavailable(str(exc)) from exc


def _priority_value(priority: JobPriority) -> int:
    """Relative urgency, used for reporting. Queue selection is in :func:`_enqueue`."""
    return {JobPriority.manual: 9, JobPriority.recapture: 7, JobPriority.automated: 3}.get(priority, 5)


__all__ = ["ArchiveService", "ArchiveSubmission", "QueueUnavailable", "RateLimited", "TikTokURLError", "requester_key"]
