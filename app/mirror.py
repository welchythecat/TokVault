"""Mirroring snapshots to the Internet Archive.

Two independent actions, both optional and configurable:

* **S3 upload** -- media files, the metadata JSON and the signed manifest are uploaded
  to an archive.org item through its S3-compatible API.
* **Save Page Now** -- the original TikTok URL is submitted to the Wayback Machine so
  the page itself is captured there too.

Nothing here is required for TokVault to work; when mirroring is disabled the tasks
report "skipped" and the archive page simply has no archive.org links.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import Settings
from .models import MediaFile, Mirror, PostSnapshot, SnapshotMedia
from .storage import Storage

log = logging.getLogger(__name__)

IA_S3_URL = "https://s3.us.archive.org"
WAYBACK_SAVE_URL = "https://web.archive.org/save"


class MirrorError(RuntimeError):
    pass


class ArchiveOrgMirror:
    def __init__(self, settings: Settings, storage: Storage | None = None) -> None:
        self.settings = settings
        self.storage = storage or Storage(settings)

    # -- S3 item upload ------------------------------------------------------

    def _s3_client(self):
        import boto3
        from botocore.client import Config

        return boto3.client(
            "s3",
            endpoint_url=IA_S3_URL,
            aws_access_key_id=self.settings.ia_access_key,
            aws_secret_access_key=self.settings.ia_secret_key,
            region_name="us-east-1",
            config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
        )

    def upload_snapshot(self, db: Session, snapshot: PostSnapshot, identifier: str) -> dict:
        post = snapshot.post
        stamp = snapshot.captured_at.strftime("%Y%m%dT%H%M%SZ")
        files: list[dict] = []
        client = self._s3_client()

        metadata = {
            "title": f"TikTok post {post.post_id} ({stamp})",
            "creator": post.creator.current_username if post.creator else "",
            "description": f"TokVault archive of {post.original_url}",
            "date": snapshot.captured_at.date().isoformat(),
            "subject": ["TikTok", "TokVault"] + [h.name for h in post.hashtags],
            "collection": self.settings.ia_collection,
            "mediatype": "movies" if post.post_type.value == "video" else "image",
            "source": post.original_url,
        }

        rows = db.execute(
            select(SnapshotMedia).where(SnapshotMedia.snapshot_id == snapshot.id)
        ).scalars().all()
        for row in rows:
            media = db.get(MediaFile, row.media_file_id)
            if media is None:
                continue
            name = media.original_filename or f"{media.sha256}{_ext(media.content_type)}"
            if row.role.value == "image":
                name = f"{post.post_id}_{row.position + 1:02d}.jpg"
            data = self.storage.get_bytes(media.object_key, media.bucket)
            self._put(client, identifier, name, data, media.content_type)
            files.append({"name": name, "sha256": media.sha256, "size_bytes": media.size_bytes})

        from .serializers import serialize_snapshot

        payload = json.dumps(serialize_snapshot(db, snapshot), indent=2, ensure_ascii=False).encode("utf-8")
        self._put(client, identifier, f"{post.post_id}_{stamp}_metadata.json", payload, "application/json")
        files.append({"name": f"{post.post_id}_{stamp}_metadata.json"})

        manifest = snapshot.manifest
        if manifest is not None:
            self._put(client, identifier, f"{post.post_id}_{stamp}_manifest.json", manifest.canonical_json.encode("utf-8"), "application/json")
            if manifest.ots_proof_b64:
                import base64

                self._put(client, identifier, f"{post.post_id}_{stamp}_manifest.json.ots", base64.b64decode(manifest.ots_proof_b64), "application/vnd.opentimestamps.v1")
            files.append({"name": f"{post.post_id}_{stamp}_manifest.json"})

        # Item-level metadata goes in a special header on any one upload.
        self._put(client, identifier, f"{post.post_id}_{stamp}_metadata.json", payload, "application/json", metadata=metadata)

        result = {"item_url": f"https://archive.org/details/{identifier}", "files": files}

        if self.settings.wayback_save_enabled:
            result["wayback_url"] = self.save_page_now(post.original_url)
        return result

    @staticmethod
    def _put(client, identifier: str, name: str, data: bytes, content_type: str, metadata: dict | None = None) -> None:
        import io

        kwargs = {"Bucket": identifier, "Key": name, "Body": io.BytesIO(data), "ContentType": content_type}
        if metadata:
            # archive.org reads item metadata from x-archive-meta-* headers.
            kwargs["Metadata"] = {f"x-archive-meta-{k}": str(v) for k, v in metadata.items() if v not in (None, "", [])}
        try:
            client.put_object(**kwargs)
        except Exception as exc:  # noqa: BLE001
            raise MirrorError(f"upload of {name} to archive.org failed: {exc}") from exc

    # -- Wayback Save Page Now ----------------------------------------------

    def save_page_now(self, url: str) -> str | None:
        try:
            with httpx.Client(timeout=60, follow_redirects=True, headers={"User-Agent": "TokVault/0.1"}) as client:
                response = client.get(WAYBACK_SAVE_URL, params={"url": url})
            location = response.headers.get("content-location") or response.headers.get("location")
            if location:
                return location if location.startswith("http") else f"https://web.archive.org{location}"
        except httpx.HTTPError as exc:
            log.warning("Save Page Now failed for %s: %s", url, exc)
        return None


def flag_mirrors_for_takedown(db: Session, post_id: str) -> int:
    """Mark every archive.org mirror of a post so admins can follow up there."""
    from .models import Post

    post = db.execute(select(Post).where(Post.post_id == post_id)).scalar_one_or_none()
    if post is None:
        return 0
    snapshots = db.execute(select(PostSnapshot).where(PostSnapshot.post_id == post.id)).scalars().all()
    flagged = 0
    now = datetime.now(timezone.utc)
    for snapshot in snapshots:
        for mirror in db.execute(select(Mirror).where(Mirror.snapshot_id == snapshot.id)).scalars():
            if not mirror.takedown_flagged:
                mirror.takedown_flagged = True
                mirror.takedown_flagged_at = now
                flagged += 1
    db.commit()
    return flagged


def _ext(content_type: str) -> str:
    return {
        "video/mp4": ".mp4",
        "audio/mpeg": ".mp3",
        "audio/mp4": ".m4a",
        "image/jpeg": ".jpg",
        "image/png": ".png",
        "image/webp": ".webp",
        "text/plain": ".txt",
        "text/vtt": ".vtt",
        "application/x-subrip": ".srt",
    }.get(content_type.split(";")[0].strip(), ".bin")
