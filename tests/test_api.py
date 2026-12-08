"""HTTP API and HTML pages, exercised through the real FastAPI application.

The database is an in-memory SQLite instance; the object store, extractor and media
processor are fakes, so these tests need no external services.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.manifest import SigningKey
from app.models import ApiKey, Collection, CollectionItem, Comment, Post, PostSnapshot, TakedownRequest, User, Visibility
from app.pipeline import ArchivePipeline, build_context
from app.testing import make_test_settings

from .fakes import FakeExtractor, FakeMediaProcessor, FakeStorage, fake_http_client, make_photo_post, make_video_post
from .test_pipeline import VIDEO_DOWNLOADS, VIDEO_ID, download_handler

PHOTO_ID = "7467226363544554770"


def solve(challenge: str, difficulty: int) -> str:
    cid = challenge.split(":")[0]
    full, rem = difficulty // 8, difficulty % 8
    mask = (0xFF << (8 - rem)) & 0xFF if rem else 0
    nonce = 0
    while True:
        digest = hashlib.sha256(f"{cid}:{nonce}".encode()).digest()
        if all(b == 0 for b in digest[:full]) and (not rem or (digest[full] & mask) == 0):
            return str(nonce)
        nonce += 1


@pytest.fixture()
def app_client(sqlite_session, tmp_path, monkeypatch):
    """The real app, with its dependencies redirected to test doubles."""
    import app.main as main
    from app import auth, ratelimit, storage as storage_module
    from app.extractor.tiktok_page import TikTokPageExtractor

    settings = make_test_settings()
    fake_storage = FakeStorage()
    extractor = FakeExtractor({VIDEO_ID: make_video_post()})

    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    monkeypatch.setattr(main, "SessionLocal", lambda: sqlite_session)
    monkeypatch.setattr("app.db.get_db", lambda: sqlite_session)
    monkeypatch.setattr("app.service.get_settings", lambda: settings)
    monkeypatch.setattr("app.auth.get_settings", lambda: settings)
    monkeypatch.setattr("app.ratelimit._get_redis", lambda: None)
    ratelimit.reset()
    monkeypatch.setattr(storage_module, "Storage", lambda *a, **k: fake_storage)
    monkeypatch.setattr(main, "Storage", lambda *a, **k: fake_storage)
    monkeypatch.setattr(main, "SigningKey", SigningKey.load_or_create(tmp_path / "key.pem"))

    # A no-op search index so the API does not try to reach Meilisearch.
    class NoSearch:
        def available(self):
            return False

        def ensure_index(self):
            return None

        def index_post(self, document):
            return False

        def delete_post(self, post_id):
            return None

        def search(self, *args, **kwargs):
            return None

        def build_document(self, *args, **kwargs):
            return {}

    monkeypatch.setattr(main, "search_index", NoSearch())
    # The archive endpoint must not publish to a real broker.
    monkeypatch.setattr("app.service._enqueue", lambda job: None)

    def override_get_db():
        # A generator, as FastAPI expects; the session is owned by the fixture.
        yield sqlite_session

    main.app.dependency_overrides[main.get_db] = override_get_db
    # raise_server_exceptions=True so an unexpected error shows its traceback in the
    # test output instead of being flattened into a bare 500.
    with TestClient(main.app, raise_server_exceptions=True) as client:
        client.storage = fake_storage
        client.extractor = extractor
        client.settings = settings
        client.session = sqlite_session
        yield client
    main.app.dependency_overrides.clear()


@pytest.fixture()
def archived(app_client, tmp_path):
    """One archived video post, created by the real pipeline."""
    ctx = build_context(
        app_client.session,
        app_client.extractor,
        settings=app_client.settings,
        storage=app_client.storage,
        media=FakeMediaProcessor(),
        signing_key=SigningKey.load_or_create(tmp_path / "pipeline_key.pem"),
        http_client=fake_http_client(download_handler(VIDEO_DOWNLOADS)),
        timestamp=False,
    )
    snapshot = ArchivePipeline(ctx).run(VIDEO_ID, "tiktok")
    return snapshot


def submit(client, url: str, **extra):
    challenge = client.get("/api/archive/challenge").json()
    payload = {
        "url": url,
        "pow_challenge": challenge["challenge"],
        "pow_nonce": solve(challenge["challenge"], challenge["difficulty"]),
        **extra,
    }
    return client.post("/api/archive", json=payload)


class TestHealthAndPwa:
    def test_healthz(self, app_client):
        assert app_client.get("/healthz").json() == {"status": "ok"}

    def test_webmanifest_declares_share_target(self, app_client):
        manifest = app_client.get("/manifest.webmanifest").json()
        assert manifest["name"] == "TokVault"
        assert manifest["display"] == "standalone"
        assert manifest["share_target"]["action"] == "/share"
        assert manifest["share_target"]["method"] == "POST"

    def test_service_worker_is_javascript(self, app_client):
        response = app_client.get("/sw.js")
        assert response.status_code == 200
        assert "javascript" in response.headers["content-type"]
        assert "addEventListener" in response.text


class TestArchiveEndpoint:
    def test_challenge_is_issued(self, app_client):
        data = app_client.get("/api/archive/challenge").json()
        assert data["difficulty"] >= 1
        assert len(data["challenge"].split(":")) == 4

    def test_anonymous_submission_is_accepted(self, app_client):
        response = submit(app_client, f"https://www.tiktok.com/@tiktok/video/{VIDEO_ID}")
        assert response.status_code == 200
        data = response.json()
        assert data["ok"] is True
        assert data["already_archived"] is False
        assert data["post_id"] == VIDEO_ID
        assert data["job_id"] and data["status_url"] == f"/status/{data['job_id']}"

    def test_missing_proof_of_work_is_rejected(self, app_client):
        response = app_client.post("/api/archive", json={"url": f"https://www.tiktok.com/@u/video/{VIDEO_ID}"})
        assert response.status_code == 400
        assert "proof-of-work" in response.json()["detail"]

    def test_wrong_nonce_is_rejected(self, app_client):
        challenge = app_client.get("/api/archive/challenge").json()
        response = app_client.post(
            "/api/archive",
            json={"url": f"https://www.tiktok.com/@u/video/{VIDEO_ID}", "pow_challenge": challenge["challenge"], "pow_nonce": "0"},
        )
        assert response.status_code == 400
        assert "Invalid" in response.json()["detail"]

    def test_tampered_challenge_is_rejected(self, app_client):
        challenge = app_client.get("/api/archive/challenge").json()
        parts = challenge["challenge"].split(":")
        forged = ":".join([parts[0], "1", parts[2], parts[3]])  # lower the difficulty, keep the signature
        response = app_client.post(
            "/api/archive",
            json={"url": f"https://www.tiktok.com/@u/video/{VIDEO_ID}", "pow_challenge": forged, "pow_nonce": "0"},
        )
        assert response.status_code == 400

    def test_missing_url_is_rejected(self, app_client):
        challenge = app_client.get("/api/archive/challenge").json()
        response = app_client.post(
            "/api/archive",
            json={"pow_challenge": challenge["challenge"], "pow_nonce": solve(challenge["challenge"], challenge["difficulty"])},
        )
        assert response.status_code == 400

    def test_non_tiktok_url_is_rejected(self, app_client):
        response = submit(app_client, "https://example.com/video/1")
        assert response.status_code == 400
        assert "TikTok" in response.json()["detail"]

    def test_profile_url_is_rejected(self, app_client):
        assert submit(app_client, "https://www.tiktok.com/@tiktok").status_code == 400

    def test_already_archived_returns_the_archive_url(self, app_client, archived):
        response = submit(app_client, f"https://www.tiktok.com/@tiktok/video/{VIDEO_ID}")
        data = response.json()
        assert data["already_archived"] is True
        assert data["archive_url"] == f"/v/{VIDEO_ID}"
        assert data["request_counted"] is True

    def test_second_request_is_not_counted(self, app_client, archived):
        submit(app_client, f"https://www.tiktok.com/@tiktok/video/{VIDEO_ID}")
        data = submit(app_client, f"https://www.tiktok.com/@tiktok/video/{VIDEO_ID}").json()
        assert data["request_counted"] is False

    def test_recapture_creates_a_new_job(self, app_client, archived):
        data = submit(app_client, f"https://www.tiktok.com/@tiktok/video/{VIDEO_ID}", recapture=True).json()
        assert data["already_archived"] is False
        assert data["job_id"]


class TestJobEndpoints:
    def test_job_status(self, app_client):
        job_id = submit(app_client, f"https://www.tiktok.com/@tiktok/video/{VIDEO_ID}").json()["job_id"]
        data = app_client.get(f"/api/job/{job_id}").json()
        assert data["status"] == "queued"
        assert data["post_id"] == VIDEO_ID
        assert isinstance(data["stage_history"], list)

    def test_unknown_job_is_404(self, app_client):
        assert app_client.get("/api/job/00000000-0000-0000-0000-000000000000").status_code == 404

    def test_retry_of_a_job_without_a_snapshot_is_rejected(self, app_client):
        job_id = submit(app_client, f"https://www.tiktok.com/@tiktok/video/{VIDEO_ID}").json()["job_id"]
        response = app_client.post(f"/api/job/{job_id}/retry", json={"components": ["media"]})
        assert response.status_code == 400

    def test_retry_rejects_invalid_components(self, app_client, archived):
        job = app_client.session.execute(select(__import__("app.models", fromlist=["ArchiveJob"]).ArchiveJob)).scalars().first()
        response = app_client.post("/api/job/00000000-0000-0000-0000-000000000000/retry", json={"components": ["nonsense"]})
        assert response.status_code == 400


class TestPostApi:
    def test_post_json(self, app_client, archived):
        data = app_client.get(f"/api/post/{VIDEO_ID}").json()
        assert data["post_id"] == VIDEO_ID
        assert data["post_type"] == "video"
        assert data["url"] == f"/v/{VIDEO_ID}"
        assert data["creator"]["username"] == "tiktok"
        assert data["creator"]["user_id"] == "107955"
        assert data["sound"]["sound_id"] == "7106594280055130923"
        assert data["hashtags"] == ["minecraft"]
        assert data["archive_request_count"] == 0
        snapshot = data["latest_snapshot"]
        assert snapshot["description"].startswith("how many frogs")
        assert snapshot["stats_at_capture"]["views"] == 599100
        assert set(snapshot["media"]["files"]) == {"original", "web_mp4", "thumbnail", "cover", "audio", "sound_cover"}
        assert snapshot["verification"]["manifest_sha256"]
        assert "apa" in data["citation"]

    def test_comments_are_included_on_request(self, app_client, archived):
        data = app_client.get(f"/api/post/{VIDEO_ID}?comments=true").json()
        assert data["latest_snapshot"]["comments"] == []
        assert data["latest_snapshot"]["comments_captured"] == 0
        assert data["latest_snapshot"]["total_comments_at_capture"] == 1270
        assert "comments" in data["latest_snapshot"]["stages"]

    def test_snapshots_listing(self, app_client, archived):
        data = app_client.get(f"/api/post/{VIDEO_ID}/snapshots").json()
        assert data["count"] == 1
        entry = data["snapshots"][0]
        assert entry["url"].startswith(f"/v/{VIDEO_ID}/")
        assert entry["media_sha256"] == archived.media_sha256

    def test_unknown_post_is_404(self, app_client):
        assert app_client.get("/api/post/1234567890123456789").status_code == 404

    def test_hidden_post_is_404(self, app_client, archived):
        post = app_client.session.execute(select(Post)).scalar_one()
        post.is_hidden = True
        app_client.session.commit()
        assert app_client.get(f"/api/post/{VIDEO_ID}").status_code == 404
        assert app_client.get(f"/v/{VIDEO_ID}").status_code == 404

    def test_photo_post_is_first_class(self, app_client, tmp_path):
        downloads = dict(VIDEO_DOWNLOADS)
        downloads.update({f"slide{i}.jpg": f"slide-{i}".encode() for i in range(6)})
        downloads.update({"p_cover.jpg": b"c", "p_avatar.jpg": b"a", "p_music.m4a": b"m", "p_sound_cover.jpg": b"s"})
        ctx = build_context(
            app_client.session,
            FakeExtractor({PHOTO_ID: make_photo_post()}),
            settings=app_client.settings,
            storage=app_client.storage,
            media=FakeMediaProcessor(),
            signing_key=SigningKey.load_or_create(tmp_path / "k.pem"),
            http_client=fake_http_client(download_handler(downloads)),
            timestamp=False,
        )
        ArchivePipeline(ctx).run(PHOTO_ID, "u")
        data = app_client.get(f"/api/post/{PHOTO_ID}").json()
        assert data["post_type"] == "photo"
        assert len(data["latest_snapshot"]["images"]) == 6
        assert [i["position"] for i in data["latest_snapshot"]["images"]] == list(range(6))
        assert "audio" in data["latest_snapshot"]["media"]["files"]
        assert "slideshow_video" in data["latest_snapshot"]["media"]["files"]
        page = app_client.get(f"/v/{PHOTO_ID}")
        assert page.status_code == 200
        assert "carousel" in page.text
        assert app_client.get("/api/search?q=founderstory").json()["total"] == 1
        assert app_client.get(f"/api/hashtag/founderstory").json()["post_count"] == 1


class TestUserSoundHashtagApi:
    def test_user(self, app_client, archived):
        data = app_client.get("/api/user/tiktok").json()
        assert data["user_id"] == "107955"
        assert data["post_count"] == 1
        assert data["posts"][0]["post_id"] == VIDEO_ID
        assert len(data["profile_history"]) == 1
        assert data["profile_history"][0]["follower_count"] == 97500000

    def test_unknown_user_is_404(self, app_client):
        assert app_client.get("/api/user/nobody").status_code == 404

    def test_sound(self, app_client, archived):
        data = app_client.get("/api/sound/7106594280055130923").json()
        assert data["title"] == "original sound"
        assert data["is_original"] is True
        assert data["post_count"] == 1

    def test_unknown_sound_is_404(self, app_client):
        assert app_client.get("/api/sound/1").status_code == 404

    def test_hashtag(self, app_client, archived):
        data = app_client.get("/api/hashtag/minecraft").json()
        assert data["name"] == "minecraft"
        assert data["post_count"] == 1


class TestSearchApi:
    def test_search_by_caption(self, app_client, archived):
        data = app_client.get("/api/search?q=frogs").json()
        assert data["total"] == 1
        assert data["hits"][0]["post_id"] == VIDEO_ID

    def test_search_by_creator(self, app_client, archived):
        assert app_client.get("/api/search?q=tiktok").json()["total"] == 1

    def test_search_by_mention(self, app_client, archived):
        assert app_client.get("/api/search?q=Gorillo").json()["total"] == 1

    def test_search_by_transcript(self, app_client, archived):
        from app.models import Transcript, TranscriptSource

        app_client.session.add(
            Transcript(snapshot_id=archived.id, source=TranscriptSource.whisper, is_machine_generated=True, text="spoken words here", segments=[])
        )
        app_client.session.commit()
        assert app_client.get("/api/search?q=spoken").json()["total"] == 1

    def test_search_by_comment(self, app_client, archived):
        app_client.session.add(Comment(snapshot_id=archived.id, tiktok_comment_id="c1", text="a distinctive comment"))
        app_client.session.commit()
        assert app_client.get("/api/search?q=distinctive").json()["total"] == 1

    def test_no_results(self, app_client, archived):
        assert app_client.get("/api/search?q=zzzznotfound").json()["total"] == 0

    def test_filters(self, app_client, archived):
        assert app_client.get("/api/search?q=frogs&type=video").json()["total"] == 1
        assert app_client.get("/api/search?q=frogs&type=photo").json()["total"] == 0
        assert app_client.get("/api/search?q=frogs&status=live").json()["total"] == 1
        assert app_client.get("/api/search?q=frogs&status=deleted").json()["total"] == 0
        assert app_client.get("/api/search?q=frogs&hashtag=minecraft").json()["total"] == 1
        assert app_client.get("/api/search?q=frogs&hashtag=other").json()["total"] == 0

    def test_invalid_filter_is_rejected(self, app_client):
        assert app_client.get("/api/search?q=x&type=audio").status_code == 422
        assert app_client.get("/api/search?q=x&date_from=notadate").status_code == 400


class TestVerificationApi:
    def test_signing_key_is_published(self, app_client):
        data = app_client.get("/api/signing-key").json()
        assert data["algorithm"] == "Ed25519"
        assert data["key_id"].startswith("ed25519:")
        assert "BEGIN PUBLIC KEY" in data["public_key_pem"]

    def test_manifest_download_matches_its_hash(self, app_client, archived):
        response = app_client.get(f"/api/snapshot/{archived.id}/manifest.json")
        assert response.status_code == 200
        assert "attachment" in response.headers["content-disposition"]
        document = response.json()
        assert document["snapshot_id"] == archived.id
        assert hashlib.sha256(response.content).hexdigest() == app_client.get(f"/api/snapshot/{archived.id}/verify").json()["manifest_sha256"]

    def test_verify_reports_a_valid_signature(self, app_client, archived):
        data = app_client.get(f"/api/snapshot/{archived.id}/verify").json()
        assert data["signature_valid"] is True
        assert data["hash_matches"] is True
        assert data["ots"]["status"] == "none"  # timestamping is disabled in tests

    def test_proof_is_404_when_absent(self, app_client, archived):
        assert app_client.get(f"/api/snapshot/{archived.id}/manifest.ots").status_code == 404


class TestMediaDelivery:
    def test_range_request(self, app_client, archived):
        from app.models import MediaFile

        media = app_client.session.execute(select(MediaFile).where(MediaFile.kind == "original")).scalar_one()
        response = app_client.get(f"/media/{media.sha256}", headers={"Range": "bytes=0-9"})
        assert response.status_code == 206
        assert response.headers["content-range"] == f"bytes 0-9/{media.size_bytes}"
        assert len(response.content) == 10
        assert response.headers["x-content-sha256"] == media.sha256
        assert response.headers["accept-ranges"] == "bytes"

    def test_full_request(self, app_client, archived):
        from app.models import MediaFile

        media = app_client.session.execute(select(MediaFile).where(MediaFile.kind == "audio")).scalar_one()
        response = app_client.get(f"/media/{media.sha256}")
        assert response.status_code == 200
        assert response.headers["content-type"] == "audio/mpeg"
        assert len(response.content) == media.size_bytes

    def test_download_sets_attachment_header(self, app_client, archived):
        from app.models import MediaFile

        media = app_client.session.execute(select(MediaFile).where(MediaFile.kind == "original")).scalar_one()
        response = app_client.get(f"/media/{media.sha256}?download=1")
        assert f'filename="{VIDEO_ID}.mp4"' in response.headers["content-disposition"]

    def test_unknown_hash_is_404(self, app_client):
        assert app_client.get("/media/" + "0" * 64).status_code == 404

    def test_cold_file_is_restored_on_demand(self, app_client, archived):
        from app.models import MediaFile, StorageTier

        media = app_client.session.execute(select(MediaFile).where(MediaFile.kind == "original")).scalar_one()
        app_client.storage.move_to_cold(media.object_key)
        media.storage_tier = StorageTier.cold
        media.bucket = app_client.storage.cold
        app_client.session.commit()
        assert not app_client.storage.exists(media.object_key, app_client.storage.hot)

        response = app_client.get(f"/media/{media.sha256}")
        assert response.status_code == 200
        assert app_client.storage.exists(media.object_key, app_client.storage.hot)
        app_client.session.refresh(media)
        assert media.storage_tier is StorageTier.hot
        assert media.restored_at is not None


class TestExports:
    def test_metadata_json(self, app_client, archived):
        stamp = archived.captured_at.strftime("%Y%m%dT%H%M%SZ")
        response = app_client.get(f"/v/{VIDEO_ID}/{stamp}/metadata.json")
        assert response.status_code == 200
        data = response.json()
        assert data["post_id"] == VIDEO_ID
        assert "citation" in data and "exported_at" in data

    def test_citations(self, app_client, archived):
        stamp = archived.captured_at.strftime("%Y%m%dT%H%M%SZ")
        for fmt in ("apa", "mla", "chicago", "bib"):
            response = app_client.get(f"/v/{VIDEO_ID}/{stamp}/citation.{fmt}")
            assert response.status_code == 200
            assert "TokVault" in response.text
        assert app_client.get(f"/v/{VIDEO_ID}/{stamp}/citation.bib").text.startswith("@misc{")

    def test_transcript_downloads(self, app_client, archived):
        from app.models import Transcript, TranscriptSource

        stamp = archived.captured_at.strftime("%Y%m%dT%H%M%SZ")
        assert app_client.get(f"/v/{VIDEO_ID}/{stamp}/transcript.txt").status_code == 404
        app_client.session.add(
            Transcript(
                snapshot_id=archived.id,
                source=TranscriptSource.whisper,
                is_machine_generated=True,
                text="hello there",
                segments=[{"start": 0.0, "end": 1.0, "text": "hello there"}],
            )
        )
        app_client.session.commit()
        # The earlier request loaded snapshot.transcripts as empty; drop the cached
        # relationship so the new row is visible.
        app_client.session.expire_all()
        assert app_client.get(f"/v/{VIDEO_ID}/{stamp}/transcript.txt").text.strip() == "hello there"
        assert "00:00:00,000 --> 00:00:01,000" in app_client.get(f"/v/{VIDEO_ID}/{stamp}/transcript.srt").text
        assert app_client.get(f"/v/{VIDEO_ID}/{stamp}/transcript.vtt").text.startswith("WEBVTT")

    def test_unknown_snapshot_is_404(self, app_client, archived):
        assert app_client.get(f"/v/{VIDEO_ID}/19990101T000000Z/metadata.json").status_code == 404


class TestCollectionsApi:
    def _collection(self, app_client, archived, visibility=Visibility.public):
        user = User(email="owner@example.com")
        app_client.session.add(user)
        app_client.session.flush()
        post = app_client.session.execute(select(Post)).scalar_one()
        collection = Collection(slug="election-2026", owner_id=user.id, title="Election 2026 coverage", description="d", visibility=visibility)
        app_client.session.add(collection)
        app_client.session.flush()
        app_client.session.add(CollectionItem(collection_id=collection.id, post_id=post.id, position=0, note="first"))
        app_client.session.commit()
        return collection

    def test_public_collection(self, app_client, archived):
        self._collection(app_client, archived)
        data = app_client.get("/api/collection/election-2026").json()
        assert data["title"] == "Election 2026 coverage"
        assert data["item_count"] == 1
        assert data["items"][0]["post_id"] == VIDEO_ID
        assert data["items"][0]["note"] == "first"

    def test_private_collection_is_hidden(self, app_client, archived):
        self._collection(app_client, archived, Visibility.private)
        assert app_client.get("/api/collection/election-2026").status_code == 404
        assert app_client.get("/c/election-2026").status_code == 404

    def test_unlisted_collection_is_reachable_by_link(self, app_client, archived):
        self._collection(app_client, archived, Visibility.unlisted)
        assert app_client.get("/api/collection/election-2026").status_code == 200

    def test_exports(self, app_client, archived):
        self._collection(app_client, archived)
        json_export = app_client.get("/c/election-2026/export.json")
        assert json_export.status_code == 200
        assert json_export.json()["slug"] == "election-2026"
        csv_export = app_client.get("/c/election-2026/export.csv")
        assert csv_export.status_code == 200
        assert "post_id,post_type" in csv_export.text
        assert VIDEO_ID in csv_export.text

    def test_private_collection_export_is_hidden(self, app_client, archived):
        self._collection(app_client, archived, Visibility.private)
        assert app_client.get("/c/election-2026/export.json").status_code == 404

    def test_unknown_collection_is_404(self, app_client):
        assert app_client.get("/api/collection/nope").status_code == 404


class TestHtmlPages:
    def test_home(self, app_client, archived):
        response = app_client.get("/")
        assert response.status_code == 200
        assert "TokVault" in response.text
        assert "Archive" in response.text

    def test_archive_page(self, app_client, archived):
        response = app_client.get(f"/v/{VIDEO_ID}")
        assert response.status_code == 200
        for fragment in ("how many frogs", "Preserved by", "Verify this snapshot", "Cite this snapshot", "Snapshot timeline", "<video", "Capture again"):
            assert fragment in response.text, fragment

    def test_archive_page_shows_missing_comments_note(self, app_client, archived):
        text = app_client.get(f"/v/{VIDEO_ID}").text
        assert "Comments could not be captured" in text
        assert "1,270 comments existed" in text

    def test_snapshot_page(self, app_client, archived):
        stamp = archived.captured_at.strftime("%Y%m%dT%H%M%SZ")
        assert app_client.get(f"/v/{VIDEO_ID}/{stamp}").status_code == 200
        assert app_client.get(f"/v/{VIDEO_ID}/19990101T000000Z").status_code == 404

    def test_creator_page(self, app_client, archived):
        response = app_client.get("/u/tiktok")
        assert response.status_code == 200
        assert "Profile history" in response.text

    def test_sound_and_hashtag_pages(self, app_client, archived):
        assert app_client.get("/s/7106594280055130923").status_code == 200
        assert app_client.get("/t/minecraft").status_code == 200

    def test_deleted_feed(self, app_client, archived):
        from app.models import OriginalStatus

        response = app_client.get("/deleted")
        assert response.status_code == 200
        assert "No archived posts match" in response.text
        post = app_client.session.execute(select(Post)).scalar_one()
        post.original_status = OriginalStatus.deleted
        post.original_status_changed_at = datetime.now(timezone.utc)
        app_client.session.commit()
        response = app_client.get("/deleted")
        assert VIDEO_ID in response.text
        assert app_client.get("/deleted?min_requests=5").text.count(VIDEO_ID) == 0
        assert app_client.get("/deleted?creator=tiktok").text.count(VIDEO_ID) >= 1
        assert app_client.get("/deleted?creator=someoneelse").text.count(VIDEO_ID) == 0

    def test_search_page(self, app_client, archived):
        assert "frogs" in app_client.get("/search?q=frogs").text

    def test_static_pages(self, app_client):
        for path in ("/archive", "/takedown", "/terms", "/privacy", "/verify", "/share-help", "/login", "/register"):
            assert app_client.get(path).status_code == 200, path

    def test_terms_state_no_affiliation_with_tiktok(self, app_client):
        text = app_client.get("/terms").text
        assert "No affiliation with TikTok" in text
        assert "not affiliated with, sponsored by, endorsed by, or approved by TikTok Inc. or ByteDance Ltd." in text
        assert "trademarks of their respective owner" in text

    def test_footer_shows_the_non_affiliation_notice(self, app_client):
        text = app_client.get("/").text
        assert "Not affiliated with, sponsored by, or endorsed by TikTok or ByteDance" in text

    def test_report_page_offers_the_report_form(self, app_client):
        assert "Report archived content" in app_client.get("/report").text

    def test_404_page(self, app_client):
        response = app_client.get("/does-not-exist")
        assert response.status_code == 404
        assert "Not found" in response.text

    def test_api_404_is_json(self, app_client):
        response = app_client.get("/api/does-not-exist")
        assert response.status_code == 404
        assert response.json()["detail"]


class TestAccounts:
    def test_register_and_sign_in(self, app_client):
        response = app_client.post("/register", data={"email": "new@example.com", "password": "longenoughpw", "display_name": "New"}, follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"] == "/dashboard"
        assert app_client.get("/dashboard").status_code == 200

    def test_short_password_is_rejected(self, app_client):
        response = app_client.post("/register", data={"email": "x@example.com", "password": "short"}, follow_redirects=False)
        assert "Passwords" in response.headers["location"]

    def test_duplicate_email_is_rejected(self, app_client):
        app_client.post("/register", data={"email": "dup@example.com", "password": "longenoughpw"}, follow_redirects=False)
        app_client.post("/logout", follow_redirects=False)
        response = app_client.post("/register", data={"email": "dup@example.com", "password": "longenoughpw"}, follow_redirects=False)
        assert "already" in response.headers["location"]

    def test_login_with_wrong_password(self, app_client):
        app_client.post("/register", data={"email": "a@example.com", "password": "longenoughpw"}, follow_redirects=False)
        app_client.post("/logout", follow_redirects=False)
        response = app_client.post("/login", data={"email": "a@example.com", "password": "wrong"}, follow_redirects=False)
        assert "Invalid" in response.headers["location"]

    def test_dashboard_requires_sign_in(self, app_client):
        response = app_client.get("/dashboard", follow_redirects=False)
        assert response.status_code == 401

    def test_api_key_lifecycle(self, app_client, archived):
        app_client.post("/register", data={"email": "key@example.com", "password": "longenoughpw"}, follow_redirects=False)
        response = app_client.post("/dashboard/api-keys", data={"name": "test"}, follow_redirects=False)
        assert "new_key=tvk_" in response.headers["location"]
        key = response.headers["location"].split("new_key=")[1]

        # A valid key works on every read endpoint, without a session cookie.
        for path in (f"/api/post/{VIDEO_ID}", f"/api/post/{VIDEO_ID}/snapshots", "/api/user/tiktok", "/api/search?q=frogs"):
            assert app_client.get(path, headers={"Authorization": f"Bearer {key}"}).status_code == 200, path
        # The X-API-Key header works too.
        assert app_client.get(f"/api/post/{VIDEO_ID}", headers={"X-API-Key": key}).status_code == 200
        # An invalid key is rejected everywhere, never silently anonymous.
        for path in (f"/api/post/{VIDEO_ID}", "/api/user/tiktok", "/api/search?q=frogs"):
            assert app_client.get(path, headers={"Authorization": "Bearer tvk_invalid"}).status_code == 401, path
        # Anonymous access still works.
        assert app_client.get(f"/api/post/{VIDEO_ID}").status_code == 200

        # Revoking the key stops it working.
        key_row = app_client.session.execute(select(ApiKey)).scalar_one()
        app_client.post(f"/dashboard/api-keys/{key_row.id}/revoke", follow_redirects=False)
        assert app_client.get(f"/api/post/{VIDEO_ID}", headers={"Authorization": f"Bearer {key}"}).status_code == 401

    def test_api_key_has_its_own_rate_limit(self, app_client, archived):
        app_client.post("/register", data={"email": "rl@example.com", "password": "longenoughpw"}, follow_redirects=False)
        key = app_client.post("/dashboard/api-keys", data={"name": "test"}, follow_redirects=False).headers["location"].split("new_key=")[1]
        row = app_client.session.execute(select(ApiKey)).scalar_one()
        row.rate_limit_per_minute = 2
        app_client.session.commit()
        headers = {"Authorization": f"Bearer {key}"}
        assert app_client.get(f"/api/post/{VIDEO_ID}", headers=headers).status_code == 200
        assert app_client.get(f"/api/post/{VIDEO_ID}", headers=headers).status_code == 200
        assert app_client.get(f"/api/post/{VIDEO_ID}", headers=headers).status_code == 429
        # The key's budget is separate from the anonymous one.
        assert app_client.get(f"/api/post/{VIDEO_ID}").status_code == 200

    def test_authenticated_submission_skips_proof_of_work(self, app_client):
        app_client.post("/register", data={"email": "pw@example.com", "password": "longenoughpw"}, follow_redirects=False)
        response = app_client.post("/api/archive", json={"url": f"https://www.tiktok.com/@tiktok/video/{VIDEO_ID}"})
        assert response.status_code == 200


class TestShareTarget:
    def test_share_post_creates_a_job(self, app_client):
        response = app_client.post("/share", data={"title": "", "text": "", "url": f"https://www.tiktok.com/@tiktok/video/{VIDEO_ID}"}, follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"].startswith("/status/")

    def test_share_extracts_a_url_from_text(self, app_client):
        response = app_client.post("/share", data={"text": f"look at this https://vm.tiktok.com/ZMabc/ via TikTok"}, follow_redirects=False)
        # vm.tiktok.com cannot be resolved in tests, so the user is sent back with an error.
        assert response.status_code == 303
        assert "/archive?error=" in response.headers["location"]

    def test_share_without_a_url(self, app_client):
        response = app_client.post("/share", data={"title": "just text", "text": "no link here"}, follow_redirects=False)
        assert response.headers["location"] == "/archive?error=no-url"


class TestTakedown:
    def test_submission_is_recorded(self, app_client, archived):
        response = app_client.post(
            "/takedown",
            data={
                "target_type": "post",
                "post_id": VIDEO_ID,
                "reason": "privacy",
                "requester_name": "A Person",
                "requester_email": "a@example.com",
                "statement": "This post contains my personal information and I ask for its removal.",
            },
            follow_redirects=False,
        )
        assert response.status_code == 303
        request = app_client.session.execute(select(TakedownRequest)).scalar_one()
        assert request.target_type.value == "post"
        assert request.reason == "privacy"
        assert request.status.value == "pending"
        # Nothing is hidden until an administrator approves.
        assert app_client.get(f"/v/{VIDEO_ID}").status_code == 200

    def test_short_statement_is_rejected(self, app_client):
        response = app_client.post(
            "/takedown",
            data={"target_type": "post", "post_id": VIDEO_ID, "reason": "dmca", "requester_name": "A", "requester_email": "a@example.com", "statement": "too short"},
        )
        assert response.status_code == 400

    def test_invalid_reason_is_rejected(self, app_client):
        response = app_client.post(
            "/takedown",
            data={"target_type": "post", "post_id": VIDEO_ID, "reason": "because", "requester_name": "A", "requester_email": "a@example.com", "statement": "A sufficiently long statement here."},
        )
        assert response.status_code == 400


class TestAdmin:
    @pytest.fixture()
    def admin_client(self, app_client):
        app_client.post("/register", data={"email": "admin@example.com", "password": "longenoughpw"}, follow_redirects=False)
        user = app_client.session.execute(select(User).where(User.email == "admin@example.com")).scalar_one()
        user.is_admin = True
        app_client.session.commit()
        return app_client

    def test_admin_page_requires_admin(self, app_client):
        app_client.post("/register", data={"email": "plain@example.com", "password": "longenoughpw"}, follow_redirects=False)
        assert app_client.get("/admin").status_code == 403

    def test_admin_page(self, admin_client, archived):
        response = admin_client.get("/admin")
        assert response.status_code == 200
        for fragment in ("Queue depth", "Failure rates by stage", "Storage by tier", "Takedown queue"):
            assert fragment in response.text

    def test_approve_post_takedown_hides_the_post(self, admin_client, archived):
        admin_client.post(
            "/takedown",
            data={"target_type": "post", "post_id": VIDEO_ID, "reason": "dmca", "requester_name": "R", "requester_email": "r@example.com", "statement": "I own this work and it was archived without permission."},
            follow_redirects=False,
        )
        request = admin_client.session.execute(select(TakedownRequest)).scalar_one()
        response = admin_client.post(f"/admin/takedowns/{request.id}/resolve", data={"decision": "approve", "note": "valid"}, follow_redirects=False)
        assert response.status_code == 303
        admin_client.session.refresh(request)
        assert request.status.value == "approved"
        assert admin_client.get(f"/v/{VIDEO_ID}").status_code == 404
        assert admin_client.get(f"/api/post/{VIDEO_ID}").status_code == 404

    def test_approve_comment_takedown_hides_only_the_comment(self, admin_client, archived):
        comment = Comment(snapshot_id=archived.id, tiktok_comment_id="c1", text="my comment", username="me")
        admin_client.session.add(comment)
        admin_client.session.commit()
        admin_client.post(
            "/takedown",
            data={"target_type": "comment", "post_id": VIDEO_ID, "comment_id": comment.id, "reason": "comment_removal", "requester_name": "Me", "requester_email": "me@example.com", "statement": "Please remove my comment from the archive."},
            follow_redirects=False,
        )
        request = admin_client.session.execute(select(TakedownRequest)).scalar_one()
        admin_client.post(f"/admin/takedowns/{request.id}/resolve", data={"decision": "approve", "note": ""}, follow_redirects=False)
        admin_client.session.refresh(comment)
        assert comment.is_hidden is True
        # The rest of the archive is untouched.
        assert admin_client.get(f"/v/{VIDEO_ID}").status_code == 200
        assert "my comment" not in admin_client.get(f"/v/{VIDEO_ID}").text

    def test_rejecting_a_takedown_changes_nothing(self, admin_client, archived):
        admin_client.post(
            "/takedown",
            data={"target_type": "post", "post_id": VIDEO_ID, "reason": "other", "requester_name": "R", "requester_email": "r@example.com", "statement": "A sufficiently long statement here."},
            follow_redirects=False,
        )
        request = admin_client.session.execute(select(TakedownRequest)).scalar_one()
        admin_client.post(f"/admin/takedowns/{request.id}/resolve", data={"decision": "reject", "note": "no basis"}, follow_redirects=False)
        assert admin_client.get(f"/v/{VIDEO_ID}").status_code == 200
