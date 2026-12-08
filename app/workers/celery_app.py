"""Celery application: queues per worker pool and per priority class.

    archive      download + metadata + manifest -- manual submissions and recaptures
    archive-auto the same work for automated captures (watches, trackers)
    transcribe   Whisper, one job at a time
    poll         watched creators, trackers, original-status checks, OTS upgrades
    mirror       archive.org uploads and storage tiering

Priority is expressed with *separate queues* rather than Celery message priorities.
The Redis broker's priority support depends on ``priority_steps``/``sep`` matching the
Celery version in use; with the wrong combination, prioritised messages are published
to a key no worker consumes and are silently lost. Separate queues are unambiguous and
are consumed in a fixed order (``archive`` before ``archive-auto``), so a manual
archive request is never delayed behind automated work.
"""

from __future__ import annotations

from celery import Celery
from celery.schedules import crontab

from ..config import get_settings

settings = get_settings()

celery_app = Celery("tokvault", broker=settings.redis_url, backend=settings.redis_url, include=["app.workers.tasks"])

# Queues in the order workers should drain them: manual work first.
ARCHIVE_QUEUES = ("archive", "archive-auto")

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    task_track_started=True,
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    task_default_queue="archive",
    task_routes={
        "tokvault.archive_post": {"queue": "archive"},
        "tokvault.transcribe_snapshot": {"queue": "transcribe"},
        "tokvault.poll_watches": {"queue": "poll"},
        "tokvault.poll_trackers": {"queue": "poll"},
        "tokvault.check_original_status": {"queue": "poll"},
        "tokvault.reap_stale_jobs": {"queue": "poll"},
        "tokvault.upgrade_ots_proofs": {"queue": "poll"},
        "tokvault.mirror_snapshot": {"queue": "mirror"},
        "tokvault.tier_storage": {"queue": "mirror"},
        "tokvault.sweep_unreferenced_media": {"queue": "mirror"},
    },
    beat_schedule={
        "poll-watched-creators": {"task": "tokvault.poll_watches", "schedule": crontab(minute="*/10")},
        "poll-trackers": {"task": "tokvault.poll_trackers", "schedule": crontab(minute="*/15")},
        "check-original-status": {"task": "tokvault.check_original_status", "schedule": crontab(hour="*/6", minute=20)},
        "reap-stale-jobs": {"task": "tokvault.reap_stale_jobs", "schedule": crontab(minute="*/5")},
        "upgrade-ots-proofs": {"task": "tokvault.upgrade_ots_proofs", "schedule": crontab(hour="*/4", minute=40)},
        "tier-storage": {"task": "tokvault.tier_storage", "schedule": crontab(hour=3, minute=10)},
        "sweep-unreferenced-media": {"task": "tokvault.sweep_unreferenced_media", "schedule": crontab(hour=4, minute=25)},
    },
)
