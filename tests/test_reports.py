"""Visitor reports of illegal or harmful archived content, and admin review."""

from __future__ import annotations

import pytest
from sqlalchemy import func, select

from app.models import ContentReport, Post, ReportCategory, ReportStatus, User

from .test_api import VIDEO_ID, app_client, archived  # noqa: F401  (fixtures)


def report(client, **overrides):
    data = {
        "post_id": VIDEO_ID,
        "category": "illegal",
        "details": "This looks unlawful.",
        "reporter_email": "",
        "snapshot_id": "",
        "page_url": f"http://testserver/v/{VIDEO_ID}",
        "website": "",
    }
    data.update(overrides)
    return client.post("/report", data=data, follow_redirects=False)


class TestReportPage:
    def test_page_renders_with_hotlines(self, app_client):
        response = app_client.get(f"/report?post={VIDEO_ID}")
        assert response.status_code == 200
        assert "Report archived content" in response.text
        assert "report.cybertip.org" in response.text
        assert "inhope.org" in response.text

    def test_archive_page_has_a_report_button(self, app_client, archived):
        text = app_client.get(f"/v/{VIDEO_ID}").text
        assert "Report this archive" in text
        assert f"/report?post={VIDEO_ID}" in text

    def test_every_page_links_to_the_report_form(self, app_client):
        assert 'href="/report"' in app_client.get("/").text


class TestSubmitting:
    def test_report_is_recorded_and_nothing_is_removed(self, app_client, archived):
        response = report(app_client)
        assert response.status_code == 303
        assert "submitted=true" in response.headers["location"]

        stored = app_client.session.execute(select(ContentReport)).scalar_one()
        assert stored.post_id == VIDEO_ID
        assert stored.category is ReportCategory.illegal
        assert stored.details == "This looks unlawful."
        assert stored.status is ReportStatus.pending
        assert stored.reporter_email is None  # anonymous
        assert stored.snapshot_id == archived.id or stored.snapshot_id is None
        # A report never hides content by itself.
        assert app_client.get(f"/v/{VIDEO_ID}").status_code == 200

    def test_snapshot_and_email_are_stored(self, app_client, archived):
        report(app_client, snapshot_id=archived.id, reporter_email="person@example.com")
        stored = app_client.session.execute(select(ContentReport)).scalar_one()
        assert stored.snapshot_id == archived.id
        assert stored.reporter_email == "person@example.com"

    def test_reporter_address_is_hashed_not_stored(self, app_client, archived):
        report(app_client)
        stored = app_client.session.execute(select(ContentReport)).scalar_one()
        assert stored.reporter_key and stored.reporter_key.startswith("ip:")
        assert "testclient" not in stored.reporter_key

    @pytest.mark.parametrize("category", [c.value for c in ReportCategory])
    def test_every_category_is_accepted(self, app_client, archived, category):
        assert report(app_client, category=category).status_code == 303
        stored = app_client.session.execute(select(ContentReport).order_by(ContentReport.created_at.desc())).scalars().first()
        assert stored.category.value == category

    def test_unknown_category_is_rejected(self, app_client, archived):
        assert report(app_client, category="whatever").status_code == 400
        assert app_client.session.execute(select(func.count()).select_from(ContentReport)).scalar_one() == 0

    def test_invalid_email_is_rejected(self, app_client, archived):
        assert report(app_client, reporter_email="not-an-email").status_code == 400

    def test_unknown_post_is_404(self, app_client):
        assert report(app_client, post_id="1234567890123456789").status_code == 404

    def test_honeypot_stores_nothing(self, app_client, archived):
        response = report(app_client, website="http://spam.example")
        assert response.status_code == 303  # looks successful to the bot
        assert app_client.session.execute(select(func.count()).select_from(ContentReport)).scalar_one() == 0

    def test_rate_limited(self, app_client, archived):
        from app import ratelimit

        ratelimit.reset()
        for _ in range(10):
            assert report(app_client).status_code == 303
        assert report(app_client).status_code == 429


class TestAdminReview:
    @pytest.fixture()
    def admin_client(self, app_client):
        app_client.post("/register", data={"email": "admin@example.com", "password": "longenoughpw"}, follow_redirects=False)
        user = app_client.session.execute(select(User).where(User.email == "admin@example.com")).scalar_one()
        user.is_admin = True
        app_client.session.commit()
        return app_client

    def test_queue_requires_admin(self, app_client, archived):
        app_client.post("/register", data={"email": "plain@example.com", "password": "longenoughpw"}, follow_redirects=False)
        report(app_client)
        assert app_client.get("/admin").status_code == 403
        stored = app_client.session.execute(select(ContentReport)).scalar_one()
        assert admin_client_cannot_resolve(app_client, stored) is True

    def test_admin_sees_the_report(self, admin_client, archived):
        report(admin_client, category="csam", details="details here")
        text = admin_client.get("/admin").text
        assert "Reported content" in text
        assert "csam" in text
        assert "details here" in text
        assert "report.cybertip.org" in text  # escalation guidance is shown

    def test_hide_removes_the_post(self, admin_client, archived):
        report(admin_client, category="illegal")
        stored = admin_client.session.execute(select(ContentReport)).scalar_one()
        response = admin_client.post(f"/admin/reports/{stored.id}/resolve", data={"decision": "hide", "note": "unlawful"}, follow_redirects=False)
        assert response.status_code == 303
        admin_client.session.refresh(stored)
        assert stored.status is ReportStatus.actioned
        assert stored.resolution_note == "unlawful"
        assert stored.resolved_at is not None
        post = admin_client.session.execute(select(Post)).scalar_one()
        assert post.is_hidden is True
        assert "illegal" in post.hidden_reason
        assert admin_client.get(f"/v/{VIDEO_ID}").status_code == 404
        assert admin_client.get(f"/api/post/{VIDEO_ID}").status_code == 404

    def test_dismiss_keeps_the_post(self, admin_client, archived):
        report(admin_client, category="spam")
        stored = admin_client.session.execute(select(ContentReport)).scalar_one()
        admin_client.post(f"/admin/reports/{stored.id}/resolve", data={"decision": "dismiss", "note": "not a violation"}, follow_redirects=False)
        admin_client.session.refresh(stored)
        assert stored.status is ReportStatus.dismissed
        assert admin_client.get(f"/v/{VIDEO_ID}").status_code == 200

    def test_invalid_decision_is_rejected(self, admin_client, archived):
        report(admin_client)
        stored = admin_client.session.execute(select(ContentReport)).scalar_one()
        assert admin_client.post(f"/admin/reports/{stored.id}/resolve", data={"decision": "delete"}).status_code == 400

    def test_unknown_report_is_404(self, admin_client):
        assert admin_client.post("/admin/reports/00000000-0000-0000-0000-000000000000/resolve", data={"decision": "hide"}).status_code == 404


def admin_client_cannot_resolve(client, stored) -> bool:
    """A non-admin cannot resolve a report."""
    response = client.post(f"/admin/reports/{stored.id}/resolve", data={"decision": "hide"}, follow_redirects=False)
    return response.status_code == 403
