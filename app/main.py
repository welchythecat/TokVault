"""FastAPI application: public API, HTML pages, media delivery, auth and admin."""

from __future__ import annotations

import base64
import csv
import io
import json
import logging
import re
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from . import auth, citations, ratelimit, serializers, textproc
from .config import get_settings
from .db import SessionLocal, get_db
from .manifest import SigningKey, inspect_ots_proof, verify_manifest
from .models import (
    ApiKey,
    ArchiveJob,
    Collection,
    CollectionItem,
    Comment,
    Creator,
    CreatorSnapshot,
    Hashtag,
    JobStage,
    Manifest,
    MediaFile,
    Mirror,
    Notification,
    OriginalStatus,
    Post,
    PostSnapshot,
    ContentReport,
    ReportCategory,
    ReportStatus,
    Sound,
    SnapshotCreatorSnapshot,
    SnapshotMedia,
    StorageTier,
    TakedownRequest,
    TakedownStatus,
    TakedownTarget,
    Tracker,
    TrackerKind,
    User,
    Visibility,
    Watch,
)
from .search import postgres_search, search_index
from .service import ArchiveService, QueueUnavailable, RateLimited, TikTokURLError
from .storage import ObjectNotFound, Storage
from .urls import TikTokURLError as UrlError
from .urls import parse_tiktok_url, parse_username

log = logging.getLogger(__name__)
settings = get_settings()

BASE_DIR = Path(__file__).resolve().parent
app = FastAPI(
    title="TokVault",
    description="Long-term, verifiable preservation of public TikTok posts.",
    version="0.1.0",
    docs_url="/api/docs",
    openapi_url="/api/openapi.json",
)
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


def _prepare_search_index() -> None:
    """Create the search index and backfill it with posts archived before it existed.

    Failures are logged, never fatal: search falls back to PostgreSQL.
    """
    try:
        search_index.ensure_index()
        if not search_index.available():
            return
        db = SessionLocal()
        try:
            posts = db.execute(select(Post).where(Post.is_hidden.is_(False))).scalars().all()
            for post in posts:
                snapshot = _latest_snapshot(db, post)
                if snapshot is None:
                    continue
                document = search_index.build_document(
                    post, snapshot, post.creator, post.sound, list(snapshot.transcripts),
                    [c for c in snapshot.comments if not c.is_hidden],
                )
                search_index.index_post(document)
            log.info("search index ready (%d posts backfilled)", len(posts))
        finally:
            db.close()
    except Exception as exc:  # noqa: BLE001
        log.warning("search index setup failed: %s", exc)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _prepare_search_index()
    yield


app.router.lifespan_context = lifespan


# --------------------------------------------------------------------------- template helpers


def _fmt_number(value: Any) -> str:
    if value is None:
        return "—"
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return str(value)


def _fmt_dt(value: datetime | None, fmt: str = "%Y-%m-%d %H:%M UTC") -> str:
    if value is None:
        return "—"
    return value.astimezone(timezone.utc).strftime(fmt)


def _stamp(snapshot: PostSnapshot) -> str:
    return snapshot.captured_at.strftime("%Y%m%dT%H%M%SZ")


templates.env.filters["number"] = _fmt_number
templates.env.filters["dt"] = _fmt_dt
templates.env.globals["app_name"] = settings.app_name
templates.env.globals["now"] = lambda: datetime.now(timezone.utc)
templates.env.globals["media_url"] = serializers.media_url
templates.env.globals["status_label"] = lambda status: _status_label(status)[0]
templates.env.globals["status_class"] = lambda status: _status_label(status)[1]


def render(request: Request, name: str, context: dict, status_code: int = 200) -> HTMLResponse:
    context.setdefault("request", request)
    context.setdefault("user", None)
    return templates.TemplateResponse(request, name, context, status_code=status_code)


# --------------------------------------------------------------------------- shared lookups


def _latest_snapshot(db: Session, post: Post) -> PostSnapshot | None:
    return db.execute(
        select(PostSnapshot)
        .where(PostSnapshot.post_id == post.id, PostSnapshot.is_hidden.is_(False))
        .order_by(PostSnapshot.captured_at.desc())
        .limit(1)
    ).scalar_one_or_none()


def _snapshot_by_stamp(db: Session, post: Post, stamp: str) -> PostSnapshot | None:
    for snapshot in db.execute(
        select(PostSnapshot).where(PostSnapshot.post_id == post.id, PostSnapshot.is_hidden.is_(False))
    ).scalars():
        if _stamp(snapshot) == stamp:
            return snapshot
    return None


def _load_post(db: Session, post_id: str) -> Post:
    post = db.execute(select(Post).where(Post.post_id == post_id, Post.is_hidden.is_(False))).scalar_one_or_none()
    if post is None:
        raise HTTPException(status_code=404, detail="This post is not in the archive.")
    return post


def _media_for(db: Session, snapshot: PostSnapshot) -> dict[str, list[MediaFile]]:
    rows = db.execute(
        select(SnapshotMedia)
        .where(SnapshotMedia.snapshot_id == snapshot.id)
        .order_by(SnapshotMedia.role, SnapshotMedia.position)
    ).scalars().all()
    out: dict[str, list[MediaFile]] = {}
    for row in rows:
        if row.media_file is not None:
            out.setdefault(row.role.value, []).append(row.media_file)
    return out


def _rate_limit(bucket: str, limit: int, window: int, caller: auth.ApiCaller) -> None:
    """Apply a rate limit to the identified caller (API key, account, or address)."""
    allowed, remaining = ratelimit.check(f"{bucket}:{caller.rate_limit_key}", limit, window)
    if not allowed:
        raise HTTPException(status_code=429, detail="Rate limit exceeded. Please slow down and try again shortly.")


def _api_rate_limit(caller: auth.ApiCaller) -> None:
    """Read-API limit: the API key's own limit when one is used, else the global default."""
    limit = caller.api_rate_limit or settings.api_rate_limit_per_minute
    _rate_limit("api", limit, 60, caller)


_URL_IN_TEXT_RE = re.compile(r"https?://\S+")


def _require_pow(payload: dict, user: User | None) -> None:
    """Anonymous submissions must include a valid proof-of-work solution."""
    if user is not None or not settings.require_pow_for_anonymous:
        return
    challenge = payload.get("pow_challenge")
    nonce = payload.get("pow_nonce")
    if not challenge or nonce is None:
        raise HTTPException(status_code=400, detail="This submission is missing its proof-of-work solution.")
    try:
        parts = challenge.split(":")
        challenge_id, difficulty, expires_at, signature = parts[0], int(parts[1]), int(parts[2]), parts[3]
    except (IndexError, ValueError):
        raise HTTPException(status_code=400, detail="Malformed proof-of-work challenge.")
    if not auth.verify_challenge(challenge_id, difficulty, expires_at, signature, str(nonce)):
        raise HTTPException(status_code=400, detail="Invalid or expired proof-of-work solution. Reload the page and try again.")


# --------------------------------------------------------------------------- health / PWA


@app.get("/healthz")
def healthz(db: Session = Depends(get_db)) -> dict:
    db.execute(select(func.now()))
    return {"status": "ok"}


@app.get("/manifest.webmanifest")
def webmanifest() -> Response:
    manifest = {
        "name": "TokVault",
        "short_name": "TokVault",
        "description": "Archive public TikTok posts for the long term.",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#0b0f14",
        "theme_color": "#0b0f14",
        "icons": [
            {"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png"},
            {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png"},
        ],
        "share_target": {
            "action": "/share",
            "method": "POST",
            "enctype": "application/x-www-form-urlencoded",
            "params": {"title": "title", "text": "text", "url": "url"},
        },
    }
    return JSONResponse(manifest, media_type="application/manifest+json")


@app.get("/sw.js")
def service_worker() -> Response:
    path = BASE_DIR / "static" / "sw.js"
    return Response(path.read_text(encoding="utf-8"), media_type="application/javascript")


# --------------------------------------------------------------------------- public API


@app.get("/api/archive/challenge")
def api_challenge() -> dict:
    challenge = auth.issue_challenge(settings.pow_difficulty)
    return {
        "challenge": f"{challenge.challenge}:{challenge.difficulty}:{challenge.expires_at}:{challenge.signature}",
        "difficulty": challenge.difficulty,
        "expires_at": challenge.expires_at,
    }


@app.post("/api/archive")
async def api_archive(request: Request, db: Session = Depends(get_db)) -> dict:
    """Submit a TikTok URL for archiving. No account required."""
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    url = (payload.get("url") or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="A TikTok URL is required.")
    recapture = bool(payload.get("recapture"))
    caller = auth.resolve_caller(request, db)
    user = caller.user
    _rate_limit("archive", settings.anonymous_archive_rate_per_hour if user is None else 60, 3600, caller)
    _require_pow(payload, user)

    service = ArchiveService(db)
    try:
        submission = service.submit(
            url,
            user=user,
            ip=auth.client_ip(request),
            recapture=recapture,
            mirror=payload.get("mirror"),
        )
    except (TikTokURLError, UrlError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RateLimited as exc:
        raise HTTPException(status_code=429, detail=str(exc))
    except QueueUnavailable as exc:
        log.error("job queue unavailable: %s", exc)
        raise HTTPException(status_code=503, detail="The archive queue is temporarily unavailable. Please try again shortly.")

    return {
        "ok": True,
        "already_archived": submission.already_archived,
        "request_counted": submission.request_counted,
        "message": submission.message,
        "post_id": submission.post.post_id if submission.post else service.normalise(url).post_id,
        "job_id": submission.job.id if submission.job else None,
        "job_url": f"/api/job/{submission.job.id}" if submission.job else None,
        "archive_url": f"/v/{submission.post.post_id}" if submission.post else None,
        "status_url": f"/status/{submission.job.id}" if submission.job else None,
    }


@app.get("/api/job/{job_id}")
def api_job(job_id: str, db: Session = Depends(get_db)) -> dict:
    job = db.get(ArchiveJob, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found.")
    return {
        "job_id": job.id,
        "post_id": job.post_id,
        "status": job.status.value,
        "progress": job.progress,
        "stage_history": job.stage_history,
        "error": job.error,
        "snapshot_id": job.snapshot_id,
        "archive_url": f"/v/{job.post_id}" if job.snapshot_id else None,
        "created_at": serializers.iso(job.created_at),
        "started_at": serializers.iso(job.started_at),
        "finished_at": serializers.iso(job.finished_at),
    }


@app.post("/api/job/{job_id}/retry")
async def api_job_retry(job_id: str, request: Request, db: Session = Depends(get_db)) -> dict:
    """Re-run failed components of a job's snapshot."""
    caller = auth.resolve_caller(request, db)
    user = caller.user
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    components = payload.get("components") or ["media", "audio", "creator", "comments", "transcript"]
    valid = [c for c in components if c in {s.value for s in JobStage} and c not in ("queued", "complete", "failed")]
    if not valid:
        raise HTTPException(status_code=400, detail="No valid components requested.")
    try:
        job = ArchiveService(db).retry_components(job_id, valid, user=user, ip=auth.client_ip(request))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "job_id": job.id, "components": valid, "status_url": f"/status/{job.id}"}


@app.get("/api/post/{post_id}")
def api_post(post_id: str, caller: auth.ApiCaller = Depends(auth.get_api_caller), db: Session = Depends(get_db), comments: bool = False) -> dict:
    _api_rate_limit(caller)
    post = _load_post(db, post_id)
    snapshot = _latest_snapshot(db, post)
    data = serializers.serialize_post(db, post, snapshot=snapshot, include_comments=comments)
    data["snapshots_url"] = f"/api/post/{post_id}/snapshots"
    if snapshot is not None:
        data["citation"] = citations.all_citations(_citation_input(post, snapshot))
    return data


@app.get("/api/post/{post_id}/snapshots")
def api_post_snapshots(post_id: str, caller: auth.ApiCaller = Depends(auth.get_api_caller), db: Session = Depends(get_db)) -> dict:
    _api_rate_limit(caller)
    post = _load_post(db, post_id)
    snapshots = db.execute(
        select(PostSnapshot)
        .where(PostSnapshot.post_id == post.id, PostSnapshot.is_hidden.is_(False))
        .order_by(PostSnapshot.captured_at.desc())
    ).scalars().all()
    return {
        "post_id": post.post_id,
        "count": len(snapshots),
        "snapshots": [
            {
                "snapshot_id": s.id,
                "timestamp": _stamp(s),
                "captured_at": serializers.iso(s.captured_at),
                "source": s.source,
                "url": f"/v/{post.post_id}/{_stamp(s)}",
                "media_sha256": s.media_sha256,
                "has_text_diff": s.has_text_diff,
                "has_media_diff": s.has_media_diff,
                "missing_components": s.missing_components,
                "ots_status": s.ots_status,
                "stats_at_capture": {
                    "views": s.view_count,
                    "likes": s.like_count,
                    "comments": s.comment_count,
                    "shares": s.share_count,
                    "saves": s.save_count,
                },
            }
            for s in snapshots
        ],
    }


@app.get("/api/user/{username}")
def api_user(username: str, caller: auth.ApiCaller = Depends(auth.get_api_caller), db: Session = Depends(get_db)) -> dict:
    _api_rate_limit(caller)
    creator = db.execute(select(Creator).where(Creator.current_username.ilike(username))).scalars().first()
    if creator is None:
        raise HTTPException(status_code=404, detail="No archived creator with that username.")
    latest = db.execute(
        select(CreatorSnapshot).where(CreatorSnapshot.creator_id == creator.id).order_by(CreatorSnapshot.captured_at.desc()).limit(1)
    ).scalar_one_or_none()
    posts = db.execute(
        select(Post).where(Post.creator_id == creator.id, Post.is_hidden.is_(False)).order_by(Post.posted_at.desc().nullslast())
    ).scalars().all()
    history = db.execute(
        select(CreatorSnapshot).where(CreatorSnapshot.creator_id == creator.id).order_by(CreatorSnapshot.captured_at)
    ).scalars().all()
    return {
        **serializers.serialize_creator(creator, latest),
        "post_count": len(posts),
        "posts": [
            {
                "post_id": p.post_id,
                "post_type": p.post_type.value,
                "posted_at": serializers.iso(p.posted_at),
                "url": f"/v/{p.post_id}",
                "caption": p.caption,
                "original_status": p.original_status.value,
                "archive_request_count": p.archive_request_count,
                "snapshot_count": p.snapshot_count,
            }
            for p in posts
        ],
        "profile_history": [
            {
                "captured_at": serializers.iso(s.captured_at),
                "username": s.username,
                "display_name": s.display_name,
                "bio": s.bio,
                "bio_link": s.bio_link,
                "is_verified": s.is_verified,
                "is_private": s.is_private,
                "follower_count": s.follower_count,
                "following_count": s.following_count,
                "heart_count": s.heart_count,
                "video_count": s.video_count,
                "avatar_sha256": s.avatar_sha256,
                "avatar_url": serializers.media_url(s.avatar_media),
            }
            for s in history
        ],
    }


@app.get("/api/sound/{sound_id}")
def api_sound(sound_id: str, caller: auth.ApiCaller = Depends(auth.get_api_caller), db: Session = Depends(get_db)) -> dict:
    _api_rate_limit(caller)
    sound = db.execute(select(Sound).where(Sound.tiktok_sound_id == sound_id)).scalar_one_or_none()
    if sound is None:
        raise HTTPException(status_code=404, detail="No archived posts use that sound.")
    posts = db.execute(
        select(Post).where(Post.sound_id == sound.id, Post.is_hidden.is_(False)).order_by(Post.posted_at.desc().nullslast())
    ).scalars().all()
    return {
        **serializers.serialize_sound(sound),
        "post_count": len(posts),
        "posts": [
            {
                "post_id": p.post_id,
                "post_type": p.post_type.value,
                "posted_at": serializers.iso(p.posted_at),
                "url": f"/v/{p.post_id}",
                "caption": p.caption,
                "original_status": p.original_status.value,
                "creator_username": p.creator.current_username if p.creator else None,
            }
            for p in posts
        ],
    }


@app.get("/api/collection/{identifier}")
def api_collection(identifier: str, caller: auth.ApiCaller = Depends(auth.get_api_caller), db: Session = Depends(get_db)) -> dict:
    _api_rate_limit(caller)
    collection = db.execute(
        select(Collection).where((Collection.slug == identifier) | (Collection.id == identifier))
    ).scalars().first()
    if collection is None:
        raise HTTPException(status_code=404, detail="Collection not found.")
    if collection.visibility is Visibility.private:
        if caller.user is None or caller.user.id != collection.owner_id:
            raise HTTPException(status_code=404, detail="Collection not found.")
    return serializers.serialize_collection(collection)


@app.get("/api/search")
def api_search(
    caller: auth.ApiCaller = Depends(auth.get_api_caller),
    q: str = Query("", max_length=200),
    type: str | None = Query(None, pattern="^(video|photo)$"),
    status: str | None = Query(None, pattern="^(live|deleted|private|banned|unknown)$"),
    creator: str | None = None,
    hashtag: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
) -> dict:
    _api_rate_limit(caller)
    filters: dict[str, Any] = {}
    if type:
        filters["post_type"] = type
    if status:
        filters["original_status"] = status
    if creator:
        filters["creator"] = creator
    if hashtag:
        filters["hashtag"] = hashtag
    if date_from:
        filters["date_from"] = _epoch(date_from, "date_from")
    if date_to:
        filters["date_to"] = _epoch(date_to, "date_to") + 86399

    result = search_index.search(q, filters, limit=limit, offset=offset)
    if result is not None:
        return {"query": q, "total": result["total"], "engine": result["engine"], "hits": result["hits"]}

    fallback = postgres_search(db, q, filters, limit=limit, offset=offset)
    return {
        "query": q,
        "total": fallback["total"],
        "engine": fallback["engine"],
        "hits": [
            {
                "post_id": p.post_id,
                "post_type": p.post_type.value,
                "original_status": p.original_status.value,
                "caption": p.caption,
                "creator_username": p.creator.current_username if p.creator else None,
                "hashtags": [h.name for h in p.hashtags],
                "posted_at": serializers.iso(p.posted_at),
                "url": f"/v/{p.post_id}",
            }
            for p in fallback["posts"]
        ],
    }


def _epoch(value: str, field: str) -> int:
    try:
        return int(datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{field} must be YYYY-MM-DD")


@app.get("/api/signing-key")
def api_signing_key() -> dict:
    key = SigningKey.load_or_create(settings.signing_key_path)
    return {"key_id": key.key_id, "algorithm": "Ed25519", "public_key_base64": key.public_key_b64, "public_key_pem": key.public_key_pem}


@app.get("/api/snapshot/{snapshot_id}/manifest.json")
def api_manifest(snapshot_id: str, db: Session = Depends(get_db)) -> Response:
    manifest = db.execute(select(Manifest).where(Manifest.snapshot_id == snapshot_id)).scalars().first()
    if manifest is None:
        raise HTTPException(status_code=404, detail="This snapshot has no manifest.")
    return Response(
        content=manifest.canonical_json.encode("utf-8"),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="tokvault-{snapshot_id}-manifest.json"'},
    )


@app.get("/api/snapshot/{snapshot_id}/manifest.ots")
def api_manifest_proof(snapshot_id: str, db: Session = Depends(get_db)) -> Response:
    manifest = db.execute(select(Manifest).where(Manifest.snapshot_id == snapshot_id)).scalars().first()
    if manifest is None or not manifest.ots_proof_b64:
        raise HTTPException(status_code=404, detail="No OpenTimestamps proof is available for this snapshot.")
    return Response(
        content=base64.b64decode(manifest.ots_proof_b64),
        media_type="application/vnd.opentimestamps.v1",
        headers={"Content-Disposition": f'attachment; filename="tokvault-{snapshot_id}-manifest.json.ots"'},
    )


@app.get("/api/snapshot/{snapshot_id}/verify")
def api_verify_snapshot(snapshot_id: str, db: Session = Depends(get_db)) -> dict:
    """Server-side check of a snapshot's manifest. Independent verification is described
    on the archive page and needs nothing from this endpoint."""
    manifest = db.execute(select(Manifest).where(Manifest.snapshot_id == snapshot_id)).scalars().first()
    if manifest is None:
        raise HTTPException(status_code=404, detail="This snapshot has no manifest.")
    result = verify_manifest(manifest.canonical_json, manifest.signature_b64, manifest.public_key_b64)
    proof = base64.b64decode(manifest.ots_proof_b64) if manifest.ots_proof_b64 else b""
    return {
        "snapshot_id": snapshot_id,
        "manifest_sha256": result["manifest_sha256"],
        "stored_manifest_sha256": manifest.manifest_sha256,
        "hash_matches": result["manifest_sha256"] == manifest.manifest_sha256,
        "signature_valid": result["signature_valid"],
        "signing_key_id": manifest.signing_key_id,
        "ots": inspect_ots_proof(proof),
    }


@app.get("/api/hashtag/{name}")
def api_hashtag(name: str, caller: auth.ApiCaller = Depends(auth.get_api_caller), db: Session = Depends(get_db)) -> dict:
    _api_rate_limit(caller)
    tag = db.execute(select(Hashtag).where(Hashtag.name == name.lower())).scalar_one_or_none()
    if tag is None:
        raise HTTPException(status_code=404, detail="No archived posts use that hashtag.")
    posts = db.execute(
        select(Post).join(Post.hashtags).where(Hashtag.id == tag.id, Post.is_hidden.is_(False)).order_by(Post.posted_at.desc().nullslast())
    ).scalars().all()
    return {
        "name": tag.name,
        "post_count": len(posts),
        "posts": [
            {
                "post_id": p.post_id,
                "post_type": p.post_type.value,
                "posted_at": serializers.iso(p.posted_at),
                "url": f"/v/{p.post_id}",
                "caption": p.caption,
                "original_status": p.original_status.value,
                "creator_username": p.creator.current_username if p.creator else None,
            }
            for p in posts
        ],
    }


# --------------------------------------------------------------------------- media delivery


@app.get("/media/{sha256}")
def media(sha256: str, request: Request, download: bool = False, db: Session = Depends(get_db)) -> Response:
    """Serve a media file by content hash, with HTTP range support.

    Files in cold storage are restored on demand; the response says so while it happens.
    """
    media_file = db.execute(select(MediaFile).where(MediaFile.sha256 == sha256)).scalar_one_or_none()
    if media_file is None:
        raise HTTPException(status_code=404, detail="Media not found.")
    storage = Storage(settings)

    media_file.last_viewed_at = datetime.now(timezone.utc)
    if media_file.storage_tier is StorageTier.cold:
        db.commit()
        try:
            storage.restore_to_hot(media_file.object_key)
        except Exception as exc:  # noqa: BLE001
            log.warning("restore of %s failed: %s", sha256, exc)
            raise HTTPException(status_code=503, detail="This file is in cold storage and could not be retrieved right now. Please try again shortly.")
        media_file.storage_tier = StorageTier.hot
        media_file.bucket = settings.s3_bucket_hot
        media_file.cold_key = media_file.object_key
        media_file.restored_at = datetime.now(timezone.utc)
    db.commit()

    try:
        head = storage.open_range(media_file.object_key, media_file.bucket, start=0, end=0)
    except ObjectNotFound:
        raise HTTPException(status_code=404, detail="Media file is missing from storage.")

    total = int(head["ContentRange"].split("/")[-1]) if head.get("ContentRange") else media_file.size_bytes
    range_header = request.headers.get("range")
    start, end = 0, total - 1
    status_code = 200
    if range_header and range_header.startswith("bytes="):
        try:
            raw_start, _, raw_end = range_header[6:].partition("-")
            start = int(raw_start) if raw_start else 0
            end = int(raw_end) if raw_end else total - 1
            end = min(end, total - 1)
            if start > end or start >= total:
                return Response(status_code=416, headers={"Content-Range": f"bytes */{total}"})
            status_code = 206
        except ValueError:
            pass

    obj = storage.open_range(media_file.object_key, media_file.bucket, start=start, end=end)
    body = obj["Body"]

    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(end - start + 1),
        "Cache-Control": "public, max-age=31536000, immutable",
        "ETag": f'"{media_file.sha256}"',
        "X-Content-SHA256": media_file.sha256,
    }
    if status_code == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{total}"
    if download:
        name = media_file.original_filename or f"{media_file.sha256}"
        headers["Content-Disposition"] = f'attachment; filename="{name}"'

    def stream():
        try:
            while True:
                chunk = body.read(1024 * 256)
                if not chunk:
                    break
                yield chunk
        finally:
            body.close()

    return StreamingResponse(stream(), status_code=status_code, media_type=media_file.content_type, headers=headers)


# --------------------------------------------------------------------------- citations / exports


def _citation_input(post: Post, snapshot: PostSnapshot) -> citations.CitationInput:
    creator = post.creator
    return citations.CitationInput(
        creator_display_name=(creator.current_display_name if creator else "") or "",
        creator_username=(creator.current_username if creator else "") or "unknown",
        posted_at=post.posted_at,
        caption=snapshot.description or post.caption,
        original_url=post.original_url,
        archive_url=f"{settings.base_url}/v/{post.post_id}/{_stamp(snapshot)}",
        captured_at=snapshot.captured_at,
        post_id=post.post_id,
        site_name=settings.app_name,
        post_type=post.post_type.value,
    )


@app.get("/v/{post_id}/{stamp}/citation.{fmt}")
def citation_download(post_id: str, stamp: str, fmt: str, db: Session = Depends(get_db)) -> Response:
    post = _load_post(db, post_id)
    snapshot = _snapshot_by_stamp(db, post, stamp)
    if snapshot is None:
        raise HTTPException(status_code=404, detail="Snapshot not found.")
    data = citations.all_citations(_citation_input(post, snapshot))
    if fmt in ("bibtex", "bib"):
        return Response(data["bibtex"], media_type="application/x-bibtex", headers={"Content-Disposition": f'attachment; filename="tokvault-{post_id}.bib"'})
    if fmt in ("apa", "mla", "chicago"):
        return PlainTextResponse(data[fmt])
    raise HTTPException(status_code=404, detail="Unknown citation format.")


@app.get("/v/{post_id}/{stamp}/metadata.json")
def snapshot_metadata(post_id: str, stamp: str, db: Session = Depends(get_db)) -> Response:
    post = _load_post(db, post_id)
    snapshot = _snapshot_by_stamp(db, post, stamp)
    if snapshot is None:
        raise HTTPException(status_code=404, detail="Snapshot not found.")
    data = serializers.serialize_post(db, post, snapshot=snapshot, include_comments=True)
    data["citation"] = citations.all_citations(_citation_input(post, snapshot))
    data["exported_at"] = datetime.now(timezone.utc).isoformat()
    return Response(
        json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8"),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="tokvault-{post_id}-{stamp}.json"'},
    )


@app.get("/v/{post_id}/{stamp}/transcript.{fmt}")
def transcript_download(post_id: str, stamp: str, fmt: str, db: Session = Depends(get_db)) -> Response:
    post = _load_post(db, post_id)
    snapshot = _snapshot_by_stamp(db, post, stamp)
    if snapshot is None or not snapshot.transcripts:
        raise HTTPException(status_code=404, detail="This snapshot has no transcript.")
    segments = snapshot.transcripts[0].segments
    if fmt == "txt":
        body, media_type = textproc.segments_to_text(segments), "text/plain; charset=utf-8"
    elif fmt == "srt":
        body, media_type = textproc.segments_to_srt(segments), "application/x-subrip"
    elif fmt == "vtt":
        body, media_type = textproc.segments_to_vtt(segments), "text/vtt; charset=utf-8"
    else:
        raise HTTPException(status_code=404, detail="Unknown transcript format.")
    return Response(body.encode("utf-8"), media_type=media_type, headers={"Content-Disposition": f'attachment; filename="tokvault-{post_id}-{stamp}.{fmt}"'})


@app.get("/c/{slug}/export.{fmt}")
def collection_export(slug: str, fmt: str, request: Request, db: Session = Depends(get_db)) -> Response:
    collection = db.execute(select(Collection).where(Collection.slug == slug)).scalars().first()
    if collection is None:
        raise HTTPException(status_code=404, detail="Collection not found.")
    if collection.visibility is not Visibility.public:
        user = auth.get_api_user(request, db)
        if user is None or user.id != collection.owner_id:
            raise HTTPException(status_code=404, detail="Collection not found.")
    data = serializers.serialize_collection(collection)
    if fmt == "json":
        return Response(
            json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8"),
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="{slug}.json"'},
        )
    if fmt == "csv":
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(["position", "post_id", "post_type", "original_url", "archive_url", "caption", "original_status", "requests", "note"])
        for item in data["items"]:
            writer.writerow([
                item["position"], item["post_id"], item["post_type"], item["original_url"],
                f"{settings.base_url}{item['url']}", item["caption"], item["original_status"],
                item["archive_request_count"], item["note"] or "",
            ])
        return Response(
            buffer.getvalue().encode("utf-8"),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{slug}.csv"'},
        )
    raise HTTPException(status_code=404, detail="Unknown export format.")


# --------------------------------------------------------------------------- HTML pages


@app.get("/", response_class=HTMLResponse)
def home(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    recent = db.execute(
        select(Post).where(Post.is_hidden.is_(False)).order_by(Post.last_archived_at.desc()).limit(12)
    ).scalars().all()
    deleted = db.execute(
        select(Post)
        .where(Post.is_hidden.is_(False), Post.original_status.in_([OriginalStatus.deleted, OriginalStatus.private, OriginalStatus.banned]))
        .order_by(Post.original_status_changed_at.desc().nullslast())
        .limit(8)
    ).scalars().all()
    requested = db.execute(
        select(Post).where(Post.is_hidden.is_(False)).order_by(Post.archive_request_count.desc()).limit(8)
    ).scalars().all()
    featured = db.execute(
        select(Collection).where(Collection.visibility == Visibility.public, Collection.is_featured.is_(True)).limit(6)
    ).scalars().all()
    return render(
        request,
        "home.html",
        {
            "recent": recent,
            "deleted": deleted,
            "requested": requested,
            "featured": featured,
            "user": auth.get_current_user(request, db),
            "stats": {
                "posts": db.execute(select(func.count()).select_from(Post).where(Post.is_hidden.is_(False))).scalar_one(),
                "snapshots": db.execute(select(func.count()).select_from(PostSnapshot)).scalar_one(),
                "creators": db.execute(select(func.count()).select_from(Creator)).scalar_one(),
                "requests": db.execute(select(func.coalesce(func.sum(Post.archive_request_count), 0))).scalar_one(),
            },
        },
    )


@app.get("/archive", response_class=HTMLResponse)
def archive_form(request: Request, url: str = "", db: Session = Depends(get_db)) -> HTMLResponse:
    return render(request, "archive_form.html", {"url": url, "user": auth.get_current_user(request, db), "challenge": auth.issue_challenge(settings.pow_difficulty)})


@app.get("/status/{job_id}", response_class=HTMLResponse)
def status_page(job_id: str, request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    job = db.get(ArchiveJob, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found.")
    return render(request, "status.html", {"job": job, "user": auth.get_current_user(request, db)})


@app.post("/share")
def share_target(
    request: Request,
    title: str = Form(""),
    text: str = Form(""),
    url: str = Form(""),
    db: Session = Depends(get_db),
) -> Response:
    """Web Share Target: the phone's share sheet posts the shared link here.

    Android/Chrome support this. iOS Safari does not; see /share-help for the Shortcut.
    """
    candidate = url or text or title
    match = None
    found = _URL_IN_TEXT_RE.search(candidate or "")
    if found:
        match = found.group(0)
    if not match:
        return RedirectResponse("/archive?error=no-url", status_code=303)
    user = auth.get_api_user(request, db)
    try:
        submission = ArchiveService(db).submit(match, user=user, ip=auth.client_ip(request))
    except (TikTokURLError, UrlError, RateLimited) as exc:
        return RedirectResponse(f"/archive?error={quote(str(exc))}", status_code=303)
    if submission.job is not None:
        return RedirectResponse(f"/status/{submission.job.id}", status_code=303)
    return RedirectResponse(f"/v/{submission.post.post_id}", status_code=303)


@app.get("/share-help", response_class=HTMLResponse)
def share_help(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    return render(request, "share_help.html", {"user": auth.get_current_user(request, db), "base_url": settings.base_url})


@app.get("/v/{post_id}", response_class=HTMLResponse)
def archive_page(post_id: str, request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    post = _load_post(db, post_id)
    snapshot = _latest_snapshot(db, post)
    if snapshot is None:
        raise HTTPException(status_code=404, detail="This post has no snapshots yet.")
    return _render_archive(request, db, post, snapshot, all_snapshots=True)


@app.get("/v/{post_id}/{stamp}", response_class=HTMLResponse)
def snapshot_page(post_id: str, stamp: str, request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    post = _load_post(db, post_id)
    snapshot = _snapshot_by_stamp(db, post, stamp)
    if snapshot is None:
        raise HTTPException(status_code=404, detail="Snapshot not found.")
    return _render_archive(request, db, post, snapshot, all_snapshots=False)


def _render_archive(request: Request, db: Session, post: Post, snapshot: PostSnapshot, *, all_snapshots: bool) -> HTMLResponse:
    media_by_role = _media_for(db, snapshot)
    snapshots = db.execute(
        select(PostSnapshot).where(PostSnapshot.post_id == post.id, PostSnapshot.is_hidden.is_(False)).order_by(PostSnapshot.captured_at.desc())
    ).scalars().all()
    comments = db.execute(
        select(Comment)
        .where(Comment.snapshot_id == snapshot.id, Comment.is_hidden.is_(False))
        .order_by(Comment.like_count.desc())
    ).scalars().all()
    top_level = [c for c in comments if not c.parent_comment_id]
    replies: dict[str, list[Comment]] = {}
    for comment in comments:
        if comment.parent_comment_id:
            replies.setdefault(comment.parent_comment_id, []).append(comment)

    manifest = db.execute(select(Manifest).where(Manifest.snapshot_id == snapshot.id)).scalars().first()
    mirrors = db.execute(select(Mirror).where(Mirror.snapshot_id == snapshot.id)).scalars().all()
    creator_snapshot = None
    if post.creator:
        link = db.execute(
            select(SnapshotCreatorSnapshot).where(SnapshotCreatorSnapshot.snapshot_id == snapshot.id)
        ).scalars().first()
        if link:
            creator_snapshot = db.get(CreatorSnapshot, link.creator_snapshot_id)

    transcript = snapshot.transcripts[0] if snapshot.transcripts else None
    proof_info = inspect_ots_proof(base64.b64decode(manifest.ots_proof_b64)) if manifest and manifest.ots_proof_b64 else None
    diff_html = textproc.render_diff_html(snapshot.text_diff) if snapshot.text_diff else ""
    user = auth.get_current_user(request, db)
    user_collections = []
    if user is not None:
        user_collections = db.execute(
            select(Collection).where(Collection.owner_id == user.id).order_by(Collection.title)
        ).scalars().all()

    return render(
        request,
        "archive.html",
        {
            "post": post,
            "snapshot": snapshot,
            "stamp": _stamp(snapshot),
            "snapshots": snapshots,
            "is_latest": all_snapshots or snapshot.id == (snapshots[0].id if snapshots else snapshot.id),
            "media": media_by_role,
            "images": [row.media_file for row in sorted(snapshot.images, key=lambda r: r.position) if row.media_file],
            "comments": top_level,
            "replies": replies,
            "transcript": transcript,
            "manifest": manifest,
            "proof_info": proof_info,
            "mirrors": mirrors,
            "creator_snapshot": creator_snapshot,
            "caption_html": textproc.linkify_caption(snapshot.description),
            "diff_html": diff_html,
            "citation": citations.citation_html(_citation_input(post, snapshot)),
            "citation_plain": citations.all_citations(_citation_input(post, snapshot)),
            "user": user,
            "user_collections": user_collections,
            "status_label": _status_label(post.original_status),
        },
    )


def _status_label(status: OriginalStatus) -> tuple[str, str]:
    return {
        OriginalStatus.live: ("Original still available", "ok"),
        OriginalStatus.deleted: ("Original deleted", "bad"),
        OriginalStatus.private: ("Account banned/private", "bad"),
        OriginalStatus.banned: ("Account banned/private", "bad"),
        OriginalStatus.unknown: ("Unknown", "unknown"),
    }[status]


@app.get("/u/{username}", response_class=HTMLResponse)
def creator_page(username: str, request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    creator = db.execute(select(Creator).where(Creator.current_username.ilike(username))).scalars().first()
    if creator is None:
        raise HTTPException(status_code=404, detail="No archived creator with that username.")
    posts = db.execute(
        select(Post).where(Post.creator_id == creator.id, Post.is_hidden.is_(False)).order_by(Post.posted_at.desc().nullslast())
    ).scalars().all()
    history = db.execute(
        select(CreatorSnapshot).where(CreatorSnapshot.creator_id == creator.id).order_by(CreatorSnapshot.captured_at)
    ).scalars().all()
    latest = history[-1] if history else None
    user = auth.get_current_user(request, db)
    watching = False
    if user:
        watching = db.execute(select(Watch).where(Watch.user_id == user.id, Watch.creator_id == creator.id)).scalars().first() is not None
    chart = [{"t": serializers.iso(s.captured_at), "followers": s.follower_count, "username": s.username, "bio": s.bio, "avatar": serializers.media_url(s.avatar_media)} for s in history if s.follower_count is not None]
    return render(
        request,
        "creator.html",
        {"creator": creator, "posts": posts, "history": history, "latest": latest, "chart": chart, "watching": watching, "user": user},
    )


@app.get("/s/{sound_id}", response_class=HTMLResponse)
def sound_page(sound_id: str, request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    sound = db.execute(select(Sound).where(Sound.tiktok_sound_id == sound_id)).scalar_one_or_none()
    if sound is None:
        raise HTTPException(status_code=404, detail="No archived posts use that sound.")
    posts = db.execute(
        select(Post).where(Post.sound_id == sound.id, Post.is_hidden.is_(False)).order_by(Post.posted_at.desc().nullslast())
    ).scalars().all()
    return render(request, "sound.html", {"sound": sound, "posts": posts, "user": auth.get_current_user(request, db)})


@app.get("/t/{name}", response_class=HTMLResponse)
def hashtag_page(name: str, request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    tag = db.execute(select(Hashtag).where(Hashtag.name == name.lower())).scalar_one_or_none()
    posts = []
    if tag is not None:
        posts = db.execute(
            select(Post).join(Post.hashtags).where(Hashtag.id == tag.id, Post.is_hidden.is_(False)).order_by(Post.posted_at.desc().nullslast())
        ).scalars().all()
    return render(request, "hashtag.html", {"tag": tag, "name": name.lower(), "posts": posts, "user": auth.get_current_user(request, db)})


@app.get("/deleted", response_class=HTMLResponse)
def deleted_feed(
    request: Request,
    creator: str | None = None,
    hashtag: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    min_requests: int = 0,
    sort: str = "detected",
    page: int = Query(1, ge=1),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    stmt = select(Post).where(
        Post.is_hidden.is_(False),
        Post.original_status.in_([OriginalStatus.deleted, OriginalStatus.private, OriginalStatus.banned]),
    )
    if creator:
        stmt = stmt.where(Post.creator.has(Creator.current_username.ilike(f"%{creator}%")))
    if hashtag:
        stmt = stmt.where(Post.hashtags.any(name=hashtag.lower()))
    if date_from:
        stmt = stmt.where(Post.original_status_changed_at >= _parse_date(date_from))
    if date_to:
        stmt = stmt.where(Post.original_status_changed_at < _parse_date(date_to) + timedelta(days=1))
    if min_requests:
        stmt = stmt.where(Post.archive_request_count >= min_requests)
    if sort == "requests":
        stmt = stmt.order_by(Post.archive_request_count.desc())
    else:
        stmt = stmt.order_by(Post.original_status_changed_at.desc().nullslast())
    per_page = 24
    total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar_one()
    posts = db.execute(stmt.limit(per_page).offset((page - 1) * per_page)).scalars().all()
    return render(
        request,
        "deleted.html",
        {
            "posts": posts,
            "total": total,
            "page": page,
            "pages": max(1, (total + per_page - 1) // per_page),
            "filters": {"creator": creator or "", "hashtag": hashtag or "", "date_from": date_from or "", "date_to": date_to or "", "min_requests": min_requests, "sort": sort},
            "user": auth.get_current_user(request, db),
        },
    )


def _parse_date(value: str) -> datetime:
    try:
        return datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        raise HTTPException(status_code=400, detail="Dates must be YYYY-MM-DD")


@app.get("/search", response_class=HTMLResponse)
def search_page(
    request: Request,
    q: str = "",
    type: str | None = None,
    status: str | None = None,
    page: int = Query(1, ge=1),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    per_page = 20
    filters = {k: v for k, v in {"post_type": type, "original_status": status}.items() if v}
    engine = "postgres"
    hits: list[dict] = []
    total = 0
    if q.strip() or filters:
        result = search_index.search(q, filters, limit=per_page, offset=(page - 1) * per_page)
        if result is not None:
            engine, hits, total = result["engine"], result["hits"], result["total"]
        else:
            fallback = postgres_search(db, q, filters, limit=per_page, offset=(page - 1) * per_page)
            engine, total = fallback["engine"], fallback["total"]
            hits = [
                {
                    "post_id": p.post_id,
                    "post_type": p.post_type.value,
                    "original_status": p.original_status.value,
                    "caption": p.caption,
                    "creator_username": p.creator.current_username if p.creator else None,
                    "posted_at": serializers.iso(p.posted_at),
                    "url": f"/v/{p.post_id}",
                }
                for p in fallback["posts"]
            ]
    return render(
        request,
        "search.html",
        {"q": q, "hits": hits, "total": total, "engine": engine, "type": type or "", "status": status or "", "page": page, "user": auth.get_current_user(request, db)},
    )


@app.get("/c/{slug}", response_class=HTMLResponse)
def collection_page(slug: str, request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    collection = db.execute(select(Collection).where(Collection.slug == slug)).scalars().first()
    if collection is None:
        raise HTTPException(status_code=404, detail="Collection not found.")
    user = auth.get_api_user(request, db)
    if collection.visibility is Visibility.private and (user is None or user.id != collection.owner_id):
        raise HTTPException(status_code=404, detail="Collection not found.")
    return render(request, "collection.html", {"collection": collection, "user": user, "is_owner": user is not None and user.id == collection.owner_id})


@app.get("/takedown", response_class=HTMLResponse)
def takedown_page(request: Request, submitted: bool = False, db: Session = Depends(get_db)) -> HTMLResponse:
    return render(request, "takedown.html", {"submitted": submitted, "user": auth.get_current_user(request, db)})


@app.post("/takedown")
def takedown_submit(
    request: Request,
    target_type: str = Form(...),
    post_id: str = Form(""),
    snapshot_id: str = Form(""),
    comment_id: str = Form(""),
    reason: str = Form(...),
    requester_name: str = Form(...),
    requester_email: str = Form(...),
    is_rightsholder: bool = Form(False),
    statement: str = Form(...),
    evidence_url: str = Form(""),
    db: Session = Depends(get_db),
) -> Response:
    _rate_limit("takedown", 5, 3600, auth.resolve_caller(request, db))
    if target_type not in {t.value for t in TakedownTarget}:
        raise HTTPException(status_code=400, detail="Invalid target type.")
    if reason not in {"dmca", "privacy", "comment_removal", "other"}:
        raise HTTPException(status_code=400, detail="Invalid reason.")
    if len(statement.strip()) < 20:
        raise HTTPException(status_code=400, detail="Please describe the request in at least 20 characters.")
    db.add(
        TakedownRequest(
            target_type=TakedownTarget(target_type),
            post_id=post_id.strip() or None,
            snapshot_id=snapshot_id.strip() or None,
            comment_id=comment_id.strip() or None,
            reason=reason,
            requester_name=requester_name.strip()[:255],
            requester_email=requester_email.strip()[:320],
            is_rightsholder=is_rightsholder,
            statement=statement.strip(),
            evidence_url=evidence_url.strip() or None,
        )
    )
    db.commit()
    return RedirectResponse("/takedown?submitted=true", status_code=303)


@app.get("/report", response_class=HTMLResponse)
def report_page(
    request: Request,
    post: str = "",
    snapshot: str = "",
    submitted: bool = False,
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """Public form for flagging an archived post as illegal or harmful."""
    return render(
        request,
        "report.html",
        {
            "post_id": post.strip(),
            "snapshot_id": snapshot.strip(),
            "submitted": submitted,
            "categories": list(ReportCategory),
            "user": auth.get_current_user(request, db),
        },
    )


@app.post("/report")
def report_submit(
    request: Request,
    post_id: str = Form(...),
    snapshot_id: str = Form(""),
    category: str = Form(...),
    details: str = Form(""),
    reporter_email: str = Form(""),
    page_url: str = Form(""),
    website: str = Form(""),  # honeypot: real people leave this empty
    db: Session = Depends(get_db),
) -> Response:
    caller = auth.resolve_caller(request, db)
    _rate_limit("report", 10, 3600, caller)

    if website.strip():
        # A bot filled the hidden field. Pretend it worked; store nothing.
        return RedirectResponse(f"/report?post={quote(post_id.strip())}&submitted=true", status_code=303)
    if category not in {c.value for c in ReportCategory}:
        raise HTTPException(status_code=400, detail="Please choose a category.")
    post_id = post_id.strip()
    post = db.execute(select(Post).where(Post.post_id == post_id, Post.is_hidden.is_(False))).scalar_one_or_none()
    if post is None:
        raise HTTPException(status_code=404, detail="That post is not in the archive.")
    email = reporter_email.strip()
    if email and "@" not in email:
        raise HTTPException(status_code=400, detail="Please enter a valid email address, or leave it blank.")

    from .service import requester_key

    db.add(
        ContentReport(
            post_id=post.post_id,
            snapshot_id=snapshot_id.strip() or None,
            category=ReportCategory(category),
            details=details.strip()[:5000],
            reporter_email=email[:320] or None,
            reporter_key=requester_key(caller.user, caller.ip),
            page_url=page_url.strip()[:500] or None,
        )
    )
    db.commit()
    return RedirectResponse(f"/report?post={quote(post.post_id)}&submitted=true", status_code=303)


@app.get("/terms", response_class=HTMLResponse)
def terms_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    return render(request, "terms.html", {"user": auth.get_current_user(request, db)})


@app.get("/privacy", response_class=HTMLResponse)
def privacy_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    return render(request, "privacy.html", {"user": auth.get_current_user(request, db)})


@app.get("/verify", response_class=HTMLResponse)
def verify_help_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    key = SigningKey.load_or_create(settings.signing_key_path)
    return render(request, "verify.html", {"user": auth.get_current_user(request, db), "key": key})


# --------------------------------------------------------------------------- accounts


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, error: str = "", db: Session = Depends(get_db)) -> HTMLResponse:
    return render(request, "login.html", {"error": error, "user": auth.get_current_user(request, db), "oauth": {"google": auth.oauth_enabled("google"), "github": auth.oauth_enabled("github")}})


@app.post("/login")
def login(request: Request, email: str = Form(...), password: str = Form(...), db: Session = Depends(get_db)) -> Response:
    _rate_limit("login", 10, 600, auth.resolve_caller(request, db))
    user = db.execute(select(User).where(User.email == email.strip().lower())).scalar_one_or_none()
    if user is None or not user.password_hash or not auth.verify_password(user.password_hash, password):
        return RedirectResponse("/login?error=Invalid+email+or+password", status_code=303)
    response = RedirectResponse("/dashboard", status_code=303)
    response.set_cookie(settings.session_cookie_name, auth.create_session_token(user.id), httponly=True, samesite="lax", secure=settings.is_production, max_age=60 * 60 * 24 * 30)
    return response


@app.get("/register", response_class=HTMLResponse)
def register_page(request: Request, error: str = "", db: Session = Depends(get_db)) -> HTMLResponse:
    return render(request, "register.html", {"error": error, "user": auth.get_current_user(request, db)})


@app.post("/register")
def register(request: Request, email: str = Form(...), password: str = Form(...), display_name: str = Form(""), db: Session = Depends(get_db)) -> Response:
    _rate_limit("register", 5, 3600, auth.resolve_caller(request, db))
    email = email.strip().lower()
    if len(password) < 10:
        return RedirectResponse("/register?error=Passwords+must+be+at+least+10+characters", status_code=303)
    if db.execute(select(User).where(User.email == email)).scalar_one_or_none():
        return RedirectResponse("/register?error=That+email+is+already+registered", status_code=303)
    user = User(email=email, password_hash=auth.hash_password(password), display_name=display_name.strip() or None, is_admin=auth.is_admin_email(email))
    db.add(user)
    db.commit()
    response = RedirectResponse("/dashboard", status_code=303)
    response.set_cookie(settings.session_cookie_name, auth.create_session_token(user.id), httponly=True, samesite="lax", secure=settings.is_production, max_age=60 * 60 * 24 * 30)
    return response


@app.post("/logout")
def logout() -> Response:
    response = RedirectResponse("/", status_code=303)
    response.delete_cookie(settings.session_cookie_name)
    return response


@app.get("/auth/{provider}/login")
def oauth_login(provider: str, request: Request) -> Response:
    if not auth.oauth_enabled(provider):
        raise HTTPException(status_code=404, detail="That sign-in provider is not configured.")
    cfg = auth.oauth_config(provider)
    state = auth.encode_state({"next": request.query_params.get("next", "/dashboard"), "nonce": secrets.token_urlsafe(8)})
    params = {
        "client_id": cfg["client_id"],
        "redirect_uri": f"{settings.base_url}/auth/{provider}/callback",
        "response_type": "code",
        "scope": cfg["scope"],
        "state": state,
    }
    return RedirectResponse(f"{cfg['authorize_url']}?{httpx.QueryParams(params)}", status_code=302)


@app.get("/auth/{provider}/callback")
def oauth_callback(provider: str, request: Request, code: str = "", state: str = "", db: Session = Depends(get_db)) -> Response:
    if not auth.oauth_enabled(provider):
        raise HTTPException(status_code=404, detail="That sign-in provider is not configured.")
    state_data = auth.decode_state(state) or {}
    cfg = auth.oauth_config(provider)
    try:
        with httpx.Client(timeout=20) as client:
            token = client.post(cfg["token_url"], data={
                "client_id": cfg["client_id"],
                "client_secret": cfg["client_secret"],
                "code": code,
                "grant_type": "authorization_code",
                "redirect_uri": f"{settings.base_url}/auth/{provider}/callback",
            }, headers={"Accept": "application/json"})
            token.raise_for_status()
            access_token = token.json().get("access_token")
            profile = client.get(cfg["userinfo_url"], headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"})
            profile.raise_for_status()
            info = profile.json()
    except httpx.HTTPError as exc:
        log.warning("oauth %s failed: %s", provider, exc)
        return RedirectResponse("/login?error=Sign-in+failed", status_code=303)

    email = info.get("email")
    if not email and provider == "github":
        email = f"{info.get('id')}@users.noreply.github.com"
    if not email:
        return RedirectResponse("/login?error=Could+not+read+your+email+address", status_code=303)
    user = auth.upsert_oauth_user(db, provider, str(info.get("sub") or info.get("id")), email, info.get("name") or info.get("login"))
    response = RedirectResponse(state_data.get("next") or "/dashboard", status_code=303)
    response.set_cookie(settings.session_cookie_name, auth.create_session_token(user.id), httponly=True, samesite="lax", secure=settings.is_production, max_age=60 * 60 * 24 * 30)
    return response


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard(request: Request, user: User = Depends(auth.require_user), db: Session = Depends(get_db)) -> HTMLResponse:
    jobs = db.execute(select(ArchiveJob).where(ArchiveJob.requested_by_user_id == user.id).order_by(ArchiveJob.created_at.desc()).limit(50)).scalars().all()
    collections = db.execute(select(Collection).where(Collection.owner_id == user.id).order_by(Collection.updated_at.desc())).scalars().all()
    watches = db.execute(select(Watch).where(Watch.user_id == user.id)).scalars().all()
    trackers = db.execute(select(Tracker).where(Tracker.user_id == user.id)).scalars().all()
    keys = db.execute(select(ApiKey).where(ApiKey.user_id == user.id, ApiKey.revoked_at.is_(None))).scalars().all()
    notifications = db.execute(select(Notification).where(Notification.user_id == user.id).order_by(Notification.created_at.desc()).limit(20)).scalars().all()
    return render(
        request,
        "dashboard.html",
        {"user": user, "jobs": jobs, "collections": collections, "watches": watches, "trackers": trackers, "api_keys": keys, "notifications": notifications, "new_key": request.query_params.get("new_key")},
    )


@app.post("/dashboard/api-keys")
def create_api_key(name: str = Form("API key"), user: User = Depends(auth.require_user), db: Session = Depends(get_db)) -> Response:
    full, prefix, key_hash = auth.generate_api_key()
    db.add(ApiKey(user_id=user.id, name=name.strip()[:120] or "API key", key_prefix=prefix, key_hash=key_hash, rate_limit_per_minute=settings.api_rate_limit_per_minute))
    db.commit()
    # The full key is shown exactly once, in the redirect target.
    return RedirectResponse(f"/dashboard?new_key={quote(full)}", status_code=303)


@app.post("/dashboard/api-keys/{key_id}/revoke")
def revoke_api_key(key_id: str, user: User = Depends(auth.require_user), db: Session = Depends(get_db)) -> Response:
    key = db.get(ApiKey, key_id)
    if key is not None and key.user_id == user.id:
        key.revoked_at = datetime.now(timezone.utc)
        db.commit()
    return RedirectResponse("/dashboard", status_code=303)


@app.post("/dashboard/collections")
def create_collection(
    title: str = Form(...),
    description: str = Form(""),
    visibility: str = Form("public"),
    user: User = Depends(auth.require_user),
    db: Session = Depends(get_db),
) -> Response:
    base = "".join(ch if ch.isalnum() else "-" for ch in title.lower()).strip("-")[:80] or "collection"
    slug = base
    counter = 2
    while db.execute(select(Collection).where(Collection.slug == slug)).scalars().first():
        slug = f"{base}-{counter}"
        counter += 1
    collection = Collection(
        slug=slug,
        owner_id=user.id,
        title=title.strip()[:255],
        description=description.strip(),
        visibility=Visibility(visibility) if visibility in {v.value for v in Visibility} else Visibility.public,
    )
    db.add(collection)
    db.commit()
    return RedirectResponse(f"/c/{collection.slug}", status_code=303)


@app.post("/dashboard/collections/{collection_id}/items")
def add_to_collection(collection_id: str, post_id: str = Form(...), note: str = Form(""), user: User = Depends(auth.require_user), db: Session = Depends(get_db)) -> Response:
    collection = db.get(Collection, collection_id)
    post = db.execute(select(Post).where(Post.post_id == post_id.strip())).scalar_one_or_none()
    if collection is None or collection.owner_id != user.id or post is None:
        raise HTTPException(status_code=404, detail="Collection or post not found.")
    if db.execute(select(CollectionItem).where(CollectionItem.collection_id == collection.id, CollectionItem.post_id == post.id)).scalars().first():
        return RedirectResponse(f"/c/{collection.slug}", status_code=303)
    position = len(collection.items)
    db.add(CollectionItem(collection_id=collection.id, post_id=post.id, position=position, note=note.strip() or None))
    db.commit()
    return RedirectResponse(f"/c/{collection.slug}", status_code=303)


@app.post("/dashboard/collections/{collection_id}/items/{item_id}/remove")
def remove_from_collection(collection_id: str, item_id: str, user: User = Depends(auth.require_user), db: Session = Depends(get_db)) -> Response:
    collection = db.get(Collection, collection_id)
    item = db.get(CollectionItem, item_id)
    if collection is None or collection.owner_id != user.id or item is None or item.collection_id != collection.id:
        raise HTTPException(status_code=404, detail="Not found.")
    db.delete(item)
    db.commit()
    return RedirectResponse(f"/c/{collection.slug}", status_code=303)


@app.post("/dashboard/watches")
def create_watch(username: str = Form(...), user: User = Depends(auth.require_user), db: Session = Depends(get_db)) -> Response:
    try:
        name = parse_username(username)
    except UrlError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    count = db.execute(select(func.count()).select_from(Watch).where(Watch.user_id == user.id)).scalar_one()
    if count >= settings.max_watches_per_user:
        raise HTTPException(status_code=400, detail=f"You can watch at most {settings.max_watches_per_user} creators.")
    creator = db.execute(select(Creator).where(Creator.current_username.ilike(name))).scalars().first()
    if creator is None:
        raise HTTPException(status_code=404, detail="Archive at least one post from that creator before watching them.")
    if db.execute(select(Watch).where(Watch.user_id == user.id, Watch.creator_id == creator.id)).scalars().first():
        return RedirectResponse(f"/u/{creator.current_username}", status_code=303)
    db.add(Watch(user_id=user.id, creator_id=creator.id, poll_interval_minutes=max(360, settings.watch_poll_min_minutes)))
    db.commit()
    return RedirectResponse(f"/u/{creator.current_username}", status_code=303)


@app.post("/dashboard/watches/{watch_id}/delete")
def delete_watch(watch_id: str, user: User = Depends(auth.require_user), db: Session = Depends(get_db)) -> Response:
    watch = db.get(Watch, watch_id)
    if watch is not None and watch.user_id == user.id:
        db.delete(watch)
        db.commit()
    return RedirectResponse("/dashboard", status_code=303)


@app.post("/dashboard/trackers")
def create_tracker(
    kind: str = Form(...),
    value: str = Form(...),
    sort: str = Form("newest"),
    max_posts_per_day: int = Form(20),
    min_view_count: int = Form(0),
    ends_at: str = Form(""),
    user: User = Depends(auth.require_user),
    db: Session = Depends(get_db),
) -> Response:
    if kind not in {k.value for k in TrackerKind}:
        raise HTTPException(status_code=400, detail="Invalid tracker kind.")
    if not user.is_admin and not settings.trackers_open_to_users:
        raise HTTPException(status_code=403, detail="Trackers are currently limited to administrators.")
    value = value.strip().lstrip("#")
    tracker = Tracker(
        user_id=user.id,
        kind=TrackerKind(kind),
        value=value[:200],
        sort=sort if sort in ("newest", "top") else "newest",
        max_posts_per_day=max(1, min(max_posts_per_day, settings.tracker_max_posts_per_day)),
        min_view_count=max(0, min_view_count),
        ends_at=_parse_date(ends_at) if ends_at else None,
    )
    db.add(tracker)
    db.commit()
    return RedirectResponse("/dashboard", status_code=303)


@app.post("/dashboard/trackers/{tracker_id}/delete")
def delete_tracker(tracker_id: str, user: User = Depends(auth.require_user), db: Session = Depends(get_db)) -> Response:
    tracker = db.get(Tracker, tracker_id)
    if tracker is not None and tracker.user_id == user.id:
        db.delete(tracker)
        db.commit()
    return RedirectResponse("/dashboard", status_code=303)


# --------------------------------------------------------------------------- admin


@app.get("/admin", response_class=HTMLResponse)
def admin_dashboard(request: Request, user: User = Depends(auth.require_admin), db: Session = Depends(get_db)) -> HTMLResponse:
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=30)

    volume = db.execute(
        select(func.date(ArchiveJob.created_at), ArchiveJob.source, func.count())
        .where(ArchiveJob.created_at >= since)
        .group_by(func.date(ArchiveJob.created_at), ArchiveJob.source)
        .order_by(func.date(ArchiveJob.created_at))
    ).all()

    jobs = db.execute(select(ArchiveJob).where(ArchiveJob.created_at >= since)).scalars().all()
    stage_failures: dict[str, int] = {}
    stage_totals: dict[str, int] = {}
    for job in jobs:
        for entry in job.stage_history or []:
            stage = entry.get("stage")
            if not stage:
                continue
            stage_totals[stage] = stage_totals.get(stage, 0) + 1
        if job.status is JobStage.failed:
            stage_failures["pipeline"] = stage_failures.get("pipeline", 0) + 1
    for snapshot in db.execute(select(PostSnapshot).where(PostSnapshot.captured_at >= since)).scalars():
        for stage, record in (snapshot.stages or {}).items():
            stage_totals[stage] = stage_totals.get(stage, 0) + 1
            if record.get("status") in ("failed", "unavailable"):
                stage_failures[stage] = stage_failures.get(stage, 0) + 1

    storage_rows = db.execute(
        select(MediaFile.storage_tier, func.count(), func.coalesce(func.sum(MediaFile.size_bytes), 0)).group_by(MediaFile.storage_tier)
    ).all()

    durations = [
        (job.finished_at - job.started_at).total_seconds()
        for job in jobs
        if job.started_at and job.finished_at
    ]
    queue_depth = db.execute(
        select(func.count()).select_from(ArchiveJob).where(ArchiveJob.status.notin_([JobStage.complete, JobStage.failed]))
    ).scalar_one()

    takedowns = db.execute(select(TakedownRequest).order_by(TakedownRequest.created_at.desc()).limit(50)).scalars().all()
    reports = db.execute(select(ContentReport).order_by(ContentReport.created_at.desc()).limit(100)).scalars().all()
    report_pending = sum(1 for r in reports if r.status is ReportStatus.pending)
    # CSAM reports are shown first, whatever their age: they need the fastest review.
    urgent_reports = [r for r in reports if r.status is ReportStatus.pending and r.category in (ReportCategory.csam, ReportCategory.illegal)]
    resolved = [t for t in takedowns if t.resolved_at]
    avg_resolution_hours = (
        sum((t.resolved_at - t.created_at).total_seconds() for t in resolved) / len(resolved) / 3600 if resolved else None
    )

    alerts = []
    for stage, failures in stage_failures.items():
        total = stage_totals.get(stage, 0)
        if total >= 10 and failures / total > 0.25:
            alerts.append(f"{stage}: {failures}/{total} failed or unavailable ({failures / total:.0%}) -- TikTok may have changed something.")

    return render(
        request,
        "admin.html",
        {
            "user": user,
            "volume": [{"date": str(row[0]), "source": row[1], "count": row[2]} for row in volume],
            "stage_failures": stage_failures,
            "stage_totals": stage_totals,
            "storage": [{"tier": row[0].value, "files": row[1], "bytes": int(row[2])} for row in storage_rows],
            "queue_depth": queue_depth,
            "avg_processing_seconds": sum(durations) / len(durations) if durations else None,
            "top_requested": db.execute(select(Post).order_by(Post.archive_request_count.desc()).limit(10)).scalars().all(),
            "most_watched": db.execute(select(Creator, func.count(Watch.id).label("n")).join(Watch, Watch.creator_id == Creator.id).group_by(Creator.id).order_by(func.count(Watch.id).desc()).limit(10)).all(),
            "active_trackers": db.execute(select(Tracker).where(Tracker.enabled.is_(True)).order_by(Tracker.posts_archived.desc()).limit(20)).scalars().all(),
            "takedowns": takedowns,
            "takedown_pending": sum(1 for t in takedowns if t.status is TakedownStatus.pending),
            "reports": reports,
            "report_pending": report_pending,
            "urgent_reports": urgent_reports,
            "avg_resolution_hours": avg_resolution_hours,
            "failed_jobs": db.execute(select(ArchiveJob).where(ArchiveJob.status == JobStage.failed).order_by(ArchiveJob.created_at.desc()).limit(25)).scalars().all(),
            "flagged_mirrors": db.execute(select(Mirror).where(Mirror.takedown_flagged.is_(True)).limit(25)).scalars().all(),
            "alerts": alerts,
        },
    )


@app.post("/admin/takedowns/{takedown_id}/resolve")
def resolve_takedown(
    takedown_id: str,
    decision: str = Form(...),
    note: str = Form(""),
    user: User = Depends(auth.require_admin),
    db: Session = Depends(get_db),
) -> Response:
    takedown = db.get(TakedownRequest, takedown_id)
    if takedown is None:
        raise HTTPException(status_code=404, detail="Request not found.")
    if decision not in {"approve", "reject"}:
        raise HTTPException(status_code=400, detail="Invalid decision.")

    if decision == "approve":
        from .mirror import flag_mirrors_for_takedown

        if takedown.target_type is TakedownTarget.post and takedown.post_id:
            post = db.execute(select(Post).where(Post.post_id == takedown.post_id)).scalar_one_or_none()
            if post is not None:
                post.is_hidden = True
                post.hidden_reason = f"{takedown.reason}: {note.strip()}"[:500]
                search_index.delete_post(post.post_id)
                flag_mirrors_for_takedown(db, post.post_id)
        elif takedown.target_type is TakedownTarget.snapshot and takedown.snapshot_id:
            snapshot = db.get(PostSnapshot, takedown.snapshot_id)
            if snapshot is not None:
                snapshot.is_hidden = True
                snapshot.hidden_reason = f"{takedown.reason}: {note.strip()}"[:500]
                flag_mirrors_for_takedown(db, snapshot.post.post_id)
        elif takedown.target_type is TakedownTarget.comment and takedown.comment_id:
            comment = db.get(Comment, takedown.comment_id)
            if comment is not None:
                comment.is_hidden = True
                comment.hidden_reason = f"{takedown.reason}: {note.strip()}"[:500]

    takedown.status = TakedownStatus.approved if decision == "approve" else TakedownStatus.rejected
    takedown.resolution_note = note.strip() or None
    takedown.resolved_by_user_id = user.id
    takedown.resolved_at = datetime.now(timezone.utc)
    db.commit()
    return RedirectResponse("/admin", status_code=303)


@app.post("/admin/reports/{report_id}/resolve")
def resolve_report(
    report_id: str,
    decision: str = Form(...),
    note: str = Form(""),
    user: User = Depends(auth.require_admin),
    db: Session = Depends(get_db),
) -> Response:
    """Review a visitor report. ``hide`` removes the post from public pages immediately."""
    report = db.get(ContentReport, report_id)
    if report is None:
        raise HTTPException(status_code=404, detail="Report not found.")
    if decision not in {"hide", "dismiss"}:
        raise HTTPException(status_code=400, detail="Invalid decision.")

    if decision == "hide":
        from .mirror import flag_mirrors_for_takedown

        post = db.execute(select(Post).where(Post.post_id == report.post_id)).scalar_one_or_none()
        if post is not None:
            post.is_hidden = True
            post.hidden_reason = f"report ({report.category.value}): {note.strip()}"[:500]
            search_index.delete_post(post.post_id)
            flag_mirrors_for_takedown(db, post.post_id)
        report.status = ReportStatus.actioned
    else:
        report.status = ReportStatus.dismissed

    report.resolution_note = note.strip() or None
    report.resolved_by_user_id = user.id
    report.resolved_at = datetime.now(timezone.utc)
    db.commit()
    return RedirectResponse("/admin", status_code=303)


@app.post("/admin/posts/{post_id}/hide")
def admin_hide_post(post_id: str, reason: str = Form("policy violation"), user: User = Depends(auth.require_admin), db: Session = Depends(get_db)) -> Response:
    post = db.execute(select(Post).where(Post.post_id == post_id)).scalar_one_or_none()
    if post is None:
        raise HTTPException(status_code=404, detail="Post not found.")
    post.is_hidden = True
    post.hidden_reason = reason.strip()[:500]
    search_index.delete_post(post.post_id)
    from .mirror import flag_mirrors_for_takedown

    flag_mirrors_for_takedown(db, post.post_id)
    db.commit()
    return RedirectResponse("/admin", status_code=303)


@app.exception_handler(404)
async def not_found(request: Request, exc: HTTPException) -> Response:
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": getattr(exc, "detail", "Not found")}, status_code=404)
    try:
        return render(request, "404.html", {"user": None}, status_code=404)
    except Exception:
        return PlainTextResponse("Not found", status_code=404)
