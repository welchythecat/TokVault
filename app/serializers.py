"""JSON serialisation for the public API and the downloadable metadata file."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import (
    Collection,
    Comment,
    Creator,
    CreatorSnapshot,
    Manifest,
    MediaFile,
    Mirror,
    Post,
    PostImage,
    PostSnapshot,
    SnapshotMedia,
    Sound,
    Transcript,
)


def iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def media_url(media: MediaFile | None, *, download: bool = False) -> str | None:
    if media is None:
        return None
    suffix = "?download=1" if download else ""
    return f"/media/{media.sha256}{suffix}"


def serialize_media(media: MediaFile) -> dict[str, Any]:
    return {
        "sha256": media.sha256,
        "kind": media.kind.value,
        "content_type": media.content_type,
        "size_bytes": media.size_bytes,
        "storage_tier": media.storage_tier.value,
        "width": media.width,
        "height": media.height,
        "duration_seconds": media.duration_seconds,
        "video_codec": media.video_codec,
        "audio_codec": media.audio_codec,
        "bitrate": media.bitrate,
        "url": media_url(media),
        "download_url": media_url(media, download=True),
    }


def serialize_creator(creator: Creator, snapshot: CreatorSnapshot | None = None) -> dict[str, Any]:
    data = {
        "user_id": creator.tiktok_user_id,
        "sec_uid": creator.sec_uid,
        "username": creator.current_username,
        "display_name": creator.current_display_name,
        "is_verified": creator.is_verified,
        "is_private": creator.is_private,
        "avatar_url": media_url(creator.avatar_media),
        "profile_url": f"/u/{creator.current_username}",
        "original_url": f"https://www.tiktok.com/@{creator.current_username}",
        "first_archived_at": iso(creator.first_archived_at),
        "last_archived_at": iso(creator.last_archived_at),
    }
    if snapshot is not None:
        data["snapshot"] = {
            "captured_at": iso(snapshot.captured_at),
            "username": snapshot.username,
            "display_name": snapshot.display_name,
            "bio": snapshot.bio,
            "bio_link": snapshot.bio_link,
            "is_verified": snapshot.is_verified,
            "is_private": snapshot.is_private,
            "follower_count": snapshot.follower_count,
            "following_count": snapshot.following_count,
            "heart_count": snapshot.heart_count,
            "video_count": snapshot.video_count,
            "avatar_url": media_url(snapshot.avatar_media),
        }
    return data


def serialize_sound(sound: Sound | None) -> dict[str, Any] | None:
    if sound is None:
        return None
    return {
        "sound_id": sound.tiktok_sound_id,
        "title": sound.title,
        "author_name": sound.author_name,
        "is_original": sound.is_original,
        "original_creator_username": sound.original_creator_username,
        "original_creator_user_id": sound.original_creator_user_id,
        "original_url": sound.original_url,
        "duration_seconds": sound.duration_seconds,
        "cover_url": media_url(sound.cover_media),
        "page_url": f"/s/{sound.tiktok_sound_id}",
    }


def serialize_comment(comment: Comment) -> dict[str, Any]:
    return {
        "comment_id": comment.tiktok_comment_id,
        "parent_comment_id": comment.parent_comment_id,
        "text": comment.text,
        "username": comment.username,
        "display_name": comment.display_name,
        "user_id": comment.user_id,
        "avatar_url": media_url(comment.avatar_media),
        "like_count": comment.like_count,
        "reply_count": comment.reply_count,
        "is_creator": comment.is_creator,
        "commented_at": iso(comment.commented_at),
    }


def serialize_transcript(transcript: Transcript) -> dict[str, Any]:
    return {
        "language": transcript.language,
        "source": transcript.source.value,
        "is_machine_generated": transcript.is_machine_generated,
        "model": transcript.model,
        "text": transcript.text,
        "segments": transcript.segments,
        "downloads": {"txt": f"/v/{transcript.snapshot.post.post_id}/{_stamp(transcript.snapshot)}/transcript.txt",
                      "srt": f"/v/{transcript.snapshot.post.post_id}/{_stamp(transcript.snapshot)}/transcript.srt",
                      "vtt": f"/v/{transcript.snapshot.post.post_id}/{_stamp(transcript.snapshot)}/transcript.vtt"},
    }


def _stamp(snapshot: PostSnapshot) -> str:
    return snapshot.captured_at.strftime("%Y%m%dT%H%M%SZ")


def serialize_snapshot(db: Session, snapshot: PostSnapshot, *, include_comments: bool = True) -> dict[str, Any]:
    post = snapshot.post
    media_rows = db.execute(
        select(SnapshotMedia).where(SnapshotMedia.snapshot_id == snapshot.id).order_by(SnapshotMedia.role, SnapshotMedia.position)
    ).scalars().all()
    by_role: dict[str, list[dict[str, Any]]] = {}
    for row in media_rows:
        if row.media_file is None:
            continue
        by_role.setdefault(row.role.value, []).append(
            {**serialize_media(row.media_file), "position": row.position, "label": row.label}
        )

    images = db.execute(
        select(PostImage).where(PostImage.snapshot_id == snapshot.id).order_by(PostImage.position)
    ).scalars().all()

    comments: list[dict[str, Any]] = []
    if include_comments:
        rows = db.execute(
            select(Comment).where(Comment.snapshot_id == snapshot.id, Comment.is_hidden.is_(False))
        ).scalars().all()
        comments = [serialize_comment(c) for c in rows]

    transcripts = [serialize_transcript(t) for t in snapshot.transcripts]
    manifest = db.execute(select(Manifest).where(Manifest.snapshot_id == snapshot.id)).scalar_one_or_none()
    mirrors = db.execute(select(Mirror).where(Mirror.snapshot_id == snapshot.id)).scalars().all()

    return {
        "snapshot_id": snapshot.id,
        "timestamp": _stamp(snapshot),
        "captured_at": iso(snapshot.captured_at),
        "source": snapshot.source,
        "url": f"/v/{post.post_id}/{_stamp(snapshot)}",
        "description": snapshot.description,
        "hashtags": snapshot.hashtags,
        "mentions": snapshot.mentions,
        "region": snapshot.region,
        "language": snapshot.language,
        "content_labels": snapshot.content_labels,
        "is_ad": snapshot.is_ad,
        "is_aigc": snapshot.is_aigc,
        "stats_at_capture": {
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
            "file_size_bytes": snapshot.file_size_bytes,
            "video_codec": snapshot.video_codec,
            "audio_codec": snapshot.audio_codec,
            "watermarked": snapshot.watermarked,
            "image_count": snapshot.image_count,
            "files": by_role,
        },
        "images": [
            {
                "position": image.position,
                "width": image.width,
                "height": image.height,
                "sha256": image.sha256,
                "url": media_url(image.media_file),
            }
            for image in images
        ],
        "sound": {
            "title": snapshot.music_title,
            "author": snapshot.music_author,
            "is_original": snapshot.music_is_original,
        },
        "transcripts": transcripts,
        "comments": comments,
        "comments_captured": len(comments),
        "total_comments_at_capture": snapshot.comment_count,
        "stages": snapshot.stages,
        "missing_components": snapshot.missing_components,
        "edited": {
            "has_text_diff": snapshot.has_text_diff,
            "has_media_diff": snapshot.has_media_diff,
            "text_diff": snapshot.text_diff,
            "previous_snapshot_id": snapshot.previous_snapshot_id,
        },
        "verification": serialize_manifest(manifest),
        "mirrors": [
            {
                "target": mirror.target,
                "status": mirror.status,
                "item_url": mirror.item_url,
                "wayback_url": mirror.wayback_url,
                "takedown_flagged": mirror.takedown_flagged,
            }
            for mirror in mirrors
        ],
    }


def serialize_manifest(manifest: Manifest | None) -> dict[str, Any] | None:
    if manifest is None:
        return None
    return {
        "manifest_sha256": manifest.manifest_sha256,
        "signing_key_id": manifest.signing_key_id,
        "public_key": manifest.public_key_b64,
        "signature": manifest.signature_b64,
        "ots_status": manifest.ots_status,
        "bitcoin_block_height": manifest.bitcoin_block_height,
        "bitcoin_block_hash": manifest.bitcoin_block_hash,
        "created_at": iso(manifest.created_at),
        "upgraded_at": iso(manifest.upgraded_at),
        "manifest_url": f"/api/snapshot/{manifest.snapshot_id}/manifest.json",
        "proof_url": f"/api/snapshot/{manifest.snapshot_id}/manifest.ots",
        "public_key_url": "/api/signing-key",
    }


def serialize_post(db: Session, post: Post, *, snapshot: PostSnapshot | None = None, include_comments: bool = False) -> dict[str, Any]:
    if snapshot is None:
        snapshot = db.execute(
            select(PostSnapshot)
            .where(PostSnapshot.post_id == post.id, PostSnapshot.is_hidden.is_(False))
            .order_by(PostSnapshot.captured_at.desc())
            .limit(1)
        ).scalar_one_or_none()

    data: dict[str, Any] = {
        "post_id": post.post_id,
        "post_type": post.post_type.value,
        "original_url": post.original_url,
        "posted_at": iso(post.posted_at),
        "first_archived_at": iso(post.first_archived_at),
        "last_archived_at": iso(post.last_archived_at),
        "snapshot_count": post.snapshot_count,
        "archive_request_count": post.archive_request_count,
        "original_status": post.original_status.value,
        "original_status_checked_at": iso(post.original_status_checked_at),
        "original_status_changed_at": iso(post.original_status_changed_at),
        "edited_since_first_archive": post.edited_since_first_archive,
        "media_changed_since_first_archive": post.media_changed_since_first_archive,
        "url": f"/v/{post.post_id}",
        "creator": serialize_creator(post.creator) if post.creator else None,
        "sound": serialize_sound(post.sound),
        "hashtags": [h.name for h in post.hashtags],
        "thumbnail_url": media_url(post.thumbnail_media),
    }
    if snapshot is not None:
        data["latest_snapshot"] = serialize_snapshot(db, snapshot, include_comments=include_comments)
    return data


def serialize_collection(collection: Collection, *, include_items: bool = True) -> dict[str, Any]:
    data = {
        "id": collection.id,
        "slug": collection.slug,
        "title": collection.title,
        "description": collection.description,
        "visibility": collection.visibility.value,
        "is_featured": collection.is_featured,
        "owner": collection.owner.display_name or collection.owner.email if collection.owner else None,
        "created_at": iso(collection.created_at),
        "updated_at": iso(collection.updated_at),
        "url": f"/c/{collection.slug}",
        "item_count": len(collection.items),
    }
    if include_items:
        data["items"] = [
            {
                "position": item.position,
                "note": item.note,
                "added_at": iso(item.added_at),
                "post_id": item.post.post_id,
                "post_type": item.post.post_type.value,
                "original_url": item.post.original_url,
                "url": f"/v/{item.post.post_id}",
                "caption": item.post.caption,
                "original_status": item.post.original_status.value,
                "archive_request_count": item.post.archive_request_count,
            }
            for item in collection.items
            if not item.post.is_hidden
        ]
    return data
