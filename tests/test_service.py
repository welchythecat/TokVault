"""Archive service: submission routing, request counting, de-duplication, rate limits."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from app.models import ArchiveJob, ArchiveRequest, JobPriority, JobStage, Post, PostSnapshot, User
from app.service import ArchiveService, RateLimited, requester_key
from app.testing import make_test_settings
from app.urls import TikTokURLError

from .fakes import FakeExtractor, FakeMediaProcessor, FakeStorage, fake_http_client, make_video_post
from .test_pipeline import VIDEO_DOWNLOADS, VIDEO_ID, download_handler

URL = f"https://www.tiktok.com/@tiktok/video/{VIDEO_ID}"


@pytest.fixture()
def service(sqlite_session):
    return ArchiveService(sqlite_session, settings=make_test_settings())


@pytest.fixture()
def archived_post(sqlite_session, tmp_path):
    """A post with one snapshot, created by the real pipeline."""
    from app.manifest import SigningKey
    from app.pipeline import ArchivePipeline, build_context

    ctx = build_context(
        sqlite_session,
        FakeExtractor({VIDEO_ID: make_video_post()}),
        settings=make_test_settings(),
        storage=FakeStorage(),
        media=FakeMediaProcessor(),
        signing_key=SigningKey.load_or_create(tmp_path / "key.pem"),
        http_client=fake_http_client(download_handler(VIDEO_DOWNLOADS)),
        timestamp=False,
    )
    return ArchivePipeline(ctx).run(VIDEO_ID, "tiktok")


def count_requests(db, post_id: str) -> int:
    post = db.execute(select(Post).where(Post.post_id == post_id)).scalar_one_or_none()
    return post.archive_request_count if post else 0


class TestNewSubmission:
    def test_creates_a_queued_job(self, service, sqlite_session):
        result = service.submit(URL, ip="203.0.113.1", enqueue=False)
        assert result.already_archived is False
        assert result.job is not None
        assert result.job.post_id == VIDEO_ID
        assert result.job.status is JobStage.queued
        assert result.job.priority is JobPriority.manual
        assert result.job.canonical_url == URL
        assert result.job.is_recapture is False

    def test_short_link_is_resolved(self, service, monkeypatch):
        from app.urls import ParsedTikTokURL

        monkeypatch.setattr(
            "app.service.resolve_short_link",
            lambda parsed, **kwargs: ParsedTikTokURL(VIDEO_ID, "tiktok", "video", URL, parsed.input_url, True),
        )
        result = service.submit("https://vm.tiktok.com/ZMabc/", ip="203.0.113.1", enqueue=False)
        assert result.job.post_id == VIDEO_ID
        assert result.job.input_url == "https://vm.tiktok.com/ZMabc/"

    def test_invalid_url_is_rejected(self, service):
        with pytest.raises(TikTokURLError):
            service.submit("https://example.com/video/1", ip="203.0.113.1", enqueue=False)

    def test_mirror_preference_is_recorded(self, service):
        result = service.submit(URL, ip="203.0.113.1", mirror=True, enqueue=False)
        assert result.job.mirror_requested is True

    def test_first_request_is_counted_once_the_post_exists(self, service, sqlite_session, archived_post):
        # A request made before the post existed is applied when the snapshot is created.
        pending = sqlite_session.execute(
            select(ArchiveRequest).where(ArchiveRequest.post_id == VIDEO_ID)
        ).scalars().all()
        assert pending == []  # nothing was submitted in this test; the pipeline run had none
        # Now submit: the post exists, so the count is applied immediately.
        result = service.submit(URL, ip="203.0.113.1", enqueue=False)
        assert result.already_archived is True
        assert result.request_counted is True
        assert count_requests(sqlite_session, VIDEO_ID) == 1


class TestAlreadyArchived:
    def test_no_job_is_created(self, service, archived_post):
        result = service.submit(URL, ip="203.0.113.1", enqueue=False)
        assert result.already_archived is True
        assert result.job is None
        assert result.post.post_id == VIDEO_ID
        assert result.snapshot is not None

    def test_repeat_requests_from_the_same_ip_are_not_counted(self, service, sqlite_session, archived_post):
        assert service.submit(URL, ip="203.0.113.1", enqueue=False).request_counted is True
        for _ in range(5):
            result = service.submit(URL, ip="203.0.113.1", enqueue=False)
            assert result.request_counted is False
        assert count_requests(sqlite_session, VIDEO_ID) == 1
        # Every attempt is still logged, only the counter is de-duplicated.
        assert sqlite_session.execute(select(func.count()).select_from(ArchiveRequest)).scalar_one() == 6

    def test_different_ips_are_counted_separately(self, service, sqlite_session, archived_post):
        for ip in ("203.0.113.1", "203.0.113.2", "203.0.113.3"):
            assert service.submit(URL, ip=ip, enqueue=False).request_counted is True
        assert count_requests(sqlite_session, VIDEO_ID) == 3

    def test_account_and_ip_are_different_requesters(self, service, sqlite_session, archived_post):
        user = User(email="a@example.com")
        sqlite_session.add(user)
        sqlite_session.flush()
        assert service.submit(URL, ip="203.0.113.1", enqueue=False).request_counted is True
        assert service.submit(URL, user=user, ip="203.0.113.1", enqueue=False).request_counted is True
        assert service.submit(URL, user=user, ip="203.0.113.9", enqueue=False).request_counted is False
        assert count_requests(sqlite_session, VIDEO_ID) == 2

    def test_requests_outside_the_window_are_counted_again(self, service, sqlite_session, archived_post, monkeypatch):
        service.settings = make_test_settings(archive_dedup_window_hours=1)
        assert service.submit(URL, ip="203.0.113.1", enqueue=False).request_counted is True
        assert service.submit(URL, ip="203.0.113.1", enqueue=False).request_counted is False
        # Age every earlier request beyond the window. The window runs from the most
        # recent request, so a not-counted request must not keep blocking the counter.
        for request in sqlite_session.execute(select(ArchiveRequest)).scalars().all():
            request.requested_at = datetime.now(timezone.utc) - timedelta(hours=2)
        sqlite_session.commit()
        assert service.submit(URL, ip="203.0.113.1", enqueue=False).request_counted is True
        assert count_requests(sqlite_session, VIDEO_ID) == 2

    def test_continued_resubmitting_keeps_the_requester_deduplicated(self, service, sqlite_session, archived_post, monkeypatch):
        service.settings = make_test_settings(archive_dedup_window_hours=24)
        assert service.submit(URL, ip="203.0.113.1", enqueue=False).request_counted is True
        for _ in range(5):
            assert service.submit(URL, ip="203.0.113.1", enqueue=False).request_counted is False
        assert count_requests(sqlite_session, VIDEO_ID) == 1


class TestRecapture:
    def test_recapture_queues_a_new_snapshot(self, service, archived_post):
        result = service.submit(URL, ip="203.0.113.1", recapture=True, enqueue=False)
        assert result.already_archived is False
        assert result.job.is_recapture is True
        assert result.job.priority is JobPriority.recapture
        assert result.job.post_id == VIDEO_ID

    def test_recapture_does_not_inflate_the_counter(self, service, sqlite_session, archived_post):
        service.submit(URL, ip="203.0.113.1", enqueue=False)
        service.submit(URL, ip="203.0.113.1", recapture=True, enqueue=False)
        assert count_requests(sqlite_session, VIDEO_ID) == 1


class TestActiveJob:
    def test_submission_while_in_progress_returns_the_existing_job(self, service, sqlite_session):
        first = service.submit(URL, ip="203.0.113.1", enqueue=False)
        second = service.submit(URL, ip="203.0.113.2", enqueue=False)
        assert second.job.id == first.job.id
        assert "in progress" in second.message
        assert sqlite_session.execute(select(func.count()).select_from(ArchiveJob)).scalar_one() == 1

    def test_finished_jobs_do_not_block_new_submissions(self, service, sqlite_session):
        first = service.submit(URL, ip="203.0.113.1", enqueue=False)
        first.job.status = JobStage.failed
        sqlite_session.commit()
        second = service.submit(URL, ip="203.0.113.1", enqueue=False)
        assert second.job.id != first.job.id

    def test_recapture_is_allowed_while_a_job_is_active(self, service, sqlite_session):
        first = service.submit(URL, ip="203.0.113.1", enqueue=False)
        second = service.submit(URL, ip="203.0.113.1", recapture=True, enqueue=False)
        assert second.job.id != first.job.id
        assert second.job.is_recapture is True


class TestRateLimit:
    def test_anonymous_submissions_are_limited(self, service, sqlite_session, monkeypatch):
        service.settings = make_test_settings(anonymous_archive_rate_per_hour=3)
        for _ in range(3):
            service.submit(f"https://www.tiktok.com/@u/video/{7000000000000000000 + _}", ip="203.0.113.1", enqueue=False)
        with pytest.raises(RateLimited, match="Too many"):
            service.submit(f"https://www.tiktok.com/@u/video/{7000000000000000099}", ip="203.0.113.1", enqueue=False)

    def test_limit_is_per_address(self, service, monkeypatch):
        service.settings = make_test_settings(anonymous_archive_rate_per_hour=1)
        service.submit(f"https://www.tiktok.com/@u/video/{7000000000000000001}", ip="203.0.113.1", enqueue=False)
        service.submit(f"https://www.tiktok.com/@u/video/{7000000000000000002}", ip="203.0.113.2", enqueue=False)

    def test_signed_in_users_are_not_limited_here(self, service, sqlite_session, monkeypatch):
        service.settings = make_test_settings(anonymous_archive_rate_per_hour=1)
        user = User(email="a@example.com")
        sqlite_session.add(user)
        sqlite_session.flush()
        for index in range(5):
            service.submit(f"https://www.tiktok.com/@u/video/{7000000000000000000 + index}", user=user, ip="203.0.113.1", enqueue=False)

    def test_repeated_requests_for_one_post_consume_the_limit(self, service, archived_post, monkeypatch):
        # Repeating an already-archived URL must not be a way to avoid the limit.
        service.settings = make_test_settings(anonymous_archive_rate_per_hour=3)
        for _ in range(3):
            service.submit(URL, ip="203.0.113.1", enqueue=False)
        with pytest.raises(RateLimited):
            service.submit(URL, ip="203.0.113.1", enqueue=False)


class TestComponentRetry:
    def test_creates_a_retry_job_for_the_snapshot(self, service, archived_post, sqlite_session):
        # A job row only exists for a submission that queued work; create one directly.
        original = ArchiveJob(
            post_id=VIDEO_ID,
            input_url=URL,
            canonical_url=URL,
            priority=JobPriority.manual,
            source="manual",
            status=JobStage.complete,
            snapshot_id=archived_post.id,
        )
        sqlite_session.add(original)
        sqlite_session.commit()
        retry = service.retry_components(original.id, ["media", "audio"], ip="203.0.113.1", enqueue=False)
        assert retry.retry_of_job_id == original.id
        assert retry.component_retry == "media,audio"
        assert retry.snapshot_id == archived_post.id
        assert retry.is_recapture is False
        assert retry.source == "retry"

    def test_unknown_job_is_rejected(self, service):
        with pytest.raises(ValueError, match="job not found"):
            service.retry_components("00000000-0000-0000-0000-000000000000", ["media"], enqueue=False)

    def test_job_without_a_snapshot_is_rejected(self, service):
        result = service.submit(URL, ip="203.0.113.1", enqueue=False)
        with pytest.raises(ValueError, match="no snapshot"):
            service.retry_components(result.job.id, ["media"], enqueue=False)


class TestRequesterKey:
    def test_ip_is_hashed_not_stored(self):
        key = requester_key(None, "203.0.113.1")
        assert key.startswith("ip:")
        assert "203.0.113.1" not in key
        assert key == requester_key(None, "203.0.113.1")
        assert key != requester_key(None, "203.0.113.2")

    def test_account_key_uses_the_user_id(self):
        user = User(email="a@example.com", id="user-1")
        assert requester_key(user, "203.0.113.1") == "user:user-1"
