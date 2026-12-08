"""SQLAlchemy ORM models for TokVault."""

from __future__ import annotations

import enum
import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import TSVECTOR
from sqlalchemy.ext.mutable import MutableDict, MutableList
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_uuid() -> str:
    return str(uuid.uuid4())


class Base(DeclarativeBase):
    pass


# JSON columns are frequently mutated in place (stage records, retry logs, ...).
# Plain JSON columns do not track in-place changes, which would leave the database
# holding a stale copy. These wrappers mark the attribute dirty on every mutation.
JSONDict = MutableDict.as_mutable(JSON)
JSONList = MutableList.as_mutable(JSON)


# --------------------------------------------------------------------------- enums


class PostType(str, enum.Enum):
    video = "video"
    photo = "photo"


class OriginalStatus(str, enum.Enum):
    live = "live"
    deleted = "deleted"
    private = "private"
    banned = "banned"
    unknown = "unknown"


class JobStage(str, enum.Enum):
    queued = "queued"
    metadata = "metadata"
    media = "media"
    audio = "audio"
    creator = "creator"
    comments = "comments"
    transcript = "transcript"
    timestamp = "timestamp"
    complete = "complete"
    failed = "failed"


class JobPriority(str, enum.Enum):
    manual = "manual"
    recapture = "recapture"
    automated = "automated"


class MediaKind(str, enum.Enum):
    original = "original"
    web_mp4 = "web_mp4"
    audio = "audio"
    thumbnail = "thumbnail"
    cover = "cover"  # the post's own cover image
    sound_cover = "sound_cover"  # artwork of the attached sound
    image = "image"
    avatar = "avatar"
    comment_avatar = "comment_avatar"
    slideshow_video = "slideshow_video"
    subtitle = "subtitle"
    transcript_txt = "transcript_txt"
    transcript_srt = "transcript_srt"
    transcript_vtt = "transcript_vtt"
    manifest = "manifest"
    ots_proof = "ots_proof"


class StorageTier(str, enum.Enum):
    hot = "hot"
    cold = "cold"
    restoring = "restoring"


class TranscriptSource(str, enum.Enum):
    tiktok_auto = "tiktok_auto"
    creator = "creator"
    whisper = "whisper"


class Visibility(str, enum.Enum):
    public = "public"
    unlisted = "unlisted"
    private = "private"


class TakedownTarget(str, enum.Enum):
    post = "post"
    snapshot = "snapshot"
    comment = "comment"


class TakedownStatus(str, enum.Enum):
    pending = "pending"
    approved = "approved"
    rejected = "rejected"


class TrackerKind(str, enum.Enum):
    hashtag = "hashtag"
    sound = "sound"


class ReportCategory(str, enum.Enum):
    """Why a visitor is flagging an archived post."""

    illegal = "illegal"  # content believed to be unlawful
    csam = "csam"  # child sexual abuse material -- always escalated
    harassment = "harassment"  # threats, doxxing, targeted abuse
    nonconsensual = "nonconsensual"  # intimate imagery shared without consent
    self_harm = "self_harm"  # suicide or self-injury content
    spam = "spam"  # scams, spam, misleading content
    other = "other"


class ReportStatus(str, enum.Enum):
    pending = "pending"
    actioned = "actioned"  # content hidden or removed
    dismissed = "dismissed"  # reviewed, no action taken


# --------------------------------------------------------------------------- users


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    display_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    oauth_provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    oauth_subject: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_email: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_in_app: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    api_keys: Mapped[list["ApiKey"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    collections: Mapped[list["Collection"]] = relationship(back_populates="owner", cascade="all, delete-orphan")
    watches: Mapped[list["Watch"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    trackers: Mapped[list["Tracker"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    notifications: Mapped[list["Notification"]] = relationship(back_populates="user", cascade="all, delete-orphan")


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    key_prefix: Mapped[str] = mapped_column(String(16), index=True)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    rate_limit_per_minute: Mapped[int] = mapped_column(Integer, default=120)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    user: Mapped["User"] = relationship(back_populates="api_keys")


class Notification(Base):
    __tablename__ = "notifications"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(40))  # new_post | edited | deleted | job_failed
    title: Mapped[str] = mapped_column(String(255))
    body: Mapped[str] = mapped_column(Text, default="")
    link: Mapped[str | None] = mapped_column(String(500), nullable=True)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    user: Mapped["User"] = relationship(back_populates="notifications")


# --------------------------------------------------------------------------- media


class MediaFile(Base):
    """Content-addressed file. One row per distinct SHA-256; snapshots reference it."""

    __tablename__ = "media_files"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    sha256: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    kind: Mapped[MediaKind] = mapped_column(Enum(MediaKind), index=True)
    content_type: Mapped[str] = mapped_column(String(120))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    storage_tier: Mapped[StorageTier] = mapped_column(Enum(StorageTier), default=StorageTier.hot, index=True)
    bucket: Mapped[str] = mapped_column(String(120))
    object_key: Mapped[str] = mapped_column(String(500))
    cold_key: Mapped[str | None] = mapped_column(String(500), nullable=True)
    restored_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_viewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    moved_to_cold_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    video_codec: Mapped[str | None] = mapped_column(String(60), nullable=True)
    audio_codec: Mapped[str | None] = mapped_column(String(60), nullable=True)
    bitrate: Mapped[int | None] = mapped_column(Integer, nullable=True)
    original_filename: Mapped[str | None] = mapped_column(String(255), nullable=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SnapshotMedia(Base):
    """Join between a snapshot and a media file, with the role it plays."""

    __tablename__ = "snapshot_media"
    __table_args__ = (
        UniqueConstraint("snapshot_id", "role", "position", name="uq_snapshot_role_position"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    snapshot_id: Mapped[str] = mapped_column(ForeignKey("post_snapshots.id", ondelete="CASCADE"), index=True)
    media_file_id: Mapped[str] = mapped_column(ForeignKey("media_files.id", ondelete="RESTRICT"), index=True)
    role: Mapped[MediaKind] = mapped_column(Enum(MediaKind))
    position: Mapped[int] = mapped_column(Integer, default=0)  # carousel order
    label: Mapped[str | None] = mapped_column(String(255), nullable=True)
    extra: Mapped[dict] = mapped_column(JSONDict, default=dict)

    media_file: Mapped["MediaFile"] = relationship()
    snapshot: Mapped["PostSnapshot"] = relationship(back_populates="media")


# --------------------------------------------------------------------------- creators


class Creator(Base):
    """A TikTok account, keyed by its permanent numeric user ID (usernames change)."""

    __tablename__ = "creators"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    tiktok_user_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    sec_uid: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    current_username: Mapped[str] = mapped_column(String(60), index=True)
    current_display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    is_private: Mapped[bool] = mapped_column(Boolean, default=False)
    avatar_media_id: Mapped[str | None] = mapped_column(ForeignKey("media_files.id", ondelete="SET NULL"), nullable=True)
    first_archived_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_archived_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    avatar_media: Mapped["MediaFile | None"] = relationship()
    snapshots: Mapped[list["CreatorSnapshot"]] = relationship(
        back_populates="creator", cascade="all, delete-orphan", order_by="CreatorSnapshot.captured_at"
    )
    posts: Mapped[list["Post"]] = relationship(back_populates="creator")


class CreatorSnapshot(Base):
    __tablename__ = "creator_snapshots"
    __table_args__ = (
        UniqueConstraint("creator_id", "captured_at", name="uq_creator_snapshot_time"),
        Index("ix_creator_snapshots_creator_time", "creator_id", "captured_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    creator_id: Mapped[str] = mapped_column(ForeignKey("creators.id", ondelete="CASCADE"), index=True)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    username: Mapped[str] = mapped_column(String(60))
    display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    bio: Mapped[str | None] = mapped_column(Text, nullable=True)
    bio_link: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    is_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    is_private: Mapped[bool] = mapped_column(Boolean, default=False)
    follower_count: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    following_count: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    heart_count: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    video_count: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    avatar_media_id: Mapped[str | None] = mapped_column(ForeignKey("media_files.id", ondelete="SET NULL"), nullable=True)
    avatar_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    raw: Mapped[dict] = mapped_column(JSONDict, default=dict)

    creator: Mapped["Creator"] = relationship(back_populates="snapshots")
    avatar_media: Mapped["MediaFile | None"] = relationship()


# --------------------------------------------------------------------------- sounds


class Sound(Base):
    __tablename__ = "sounds"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    tiktok_sound_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    title: Mapped[str] = mapped_column(String(500), default="")
    author_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_original: Mapped[bool] = mapped_column(Boolean, default=False)
    original_creator_username: Mapped[str | None] = mapped_column(String(60), nullable=True)
    original_creator_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    original_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    cover_media_id: Mapped[str | None] = mapped_column(ForeignKey("media_files.id", ondelete="SET NULL"), nullable=True)
    duration_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    first_archived_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_archived_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    cover_media: Mapped["MediaFile | None"] = relationship()


# --------------------------------------------------------------------------- posts


class Post(Base):
    __tablename__ = "posts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    post_id: Mapped[str] = mapped_column(String(32), unique=True, index=True)  # TikTok aweme id
    post_type: Mapped[PostType] = mapped_column(Enum(PostType), default=PostType.video, index=True)
    creator_id: Mapped[str | None] = mapped_column(ForeignKey("creators.id", ondelete="SET NULL"), nullable=True, index=True)
    sound_id: Mapped[str | None] = mapped_column(ForeignKey("sounds.id", ondelete="SET NULL"), nullable=True, index=True)
    original_url: Mapped[str] = mapped_column(String(500))
    posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    first_archived_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_archived_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    latest_snapshot_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    snapshot_count: Mapped[int] = mapped_column(Integer, default=0)
    archive_request_count: Mapped[int] = mapped_column(Integer, default=0)
    original_status: Mapped[OriginalStatus] = mapped_column(Enum(OriginalStatus), default=OriginalStatus.unknown, index=True)
    original_status_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    original_status_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    edited_since_first_archive: Mapped[bool] = mapped_column(Boolean, default=False)
    media_changed_since_first_archive: Mapped[bool] = mapped_column(Boolean, default=False)
    is_hidden: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    hidden_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    thumbnail_media_id: Mapped[str | None] = mapped_column(ForeignKey("media_files.id", ondelete="SET NULL"), nullable=True)
    caption: Mapped[str] = mapped_column(Text, default="")
    # PostgreSQL full-text vector, maintained by app.search.refresh_search_vector.
    # Other databases (the SQLite used by the unit tests) get a plain string column so
    # the schema is portable; the PostgreSQL search fallback is the only consumer.
    search_vector: Mapped[str | None] = mapped_column(TSVECTOR().with_variant(String, "sqlite"), nullable=True)

    creator: Mapped["Creator | None"] = relationship(back_populates="posts")
    sound: Mapped["Sound | None"] = relationship()
    thumbnail_media: Mapped["MediaFile | None"] = relationship()
    snapshots: Mapped[list["PostSnapshot"]] = relationship(
        back_populates="post", cascade="all, delete-orphan", order_by="PostSnapshot.captured_at"
    )
    hashtags: Mapped[list["Hashtag"]] = relationship(secondary="post_hashtags", back_populates="posts")
    images: Mapped[list["PostImage"]] = relationship(back_populates="post", cascade="all, delete-orphan")


class PostSnapshot(Base):
    """One timestamped capture of a post. Never overwritten."""

    __tablename__ = "post_snapshots"
    __table_args__ = (
        UniqueConstraint("post_id", "captured_at", name="uq_post_snapshot_time"),
        Index("ix_post_snapshots_post_time", "post_id", "captured_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    post_id: Mapped[str] = mapped_column(ForeignKey("posts.id", ondelete="CASCADE"), index=True)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    captured_by_user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    source: Mapped[str] = mapped_column(String(32), default="manual")  # manual | recapture | watch | tracker
    archive_job_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)

    # Text metadata exactly as posted
    description: Mapped[str] = mapped_column(Text, default="")
    hashtags: Mapped[list] = mapped_column(JSONList, default=list)  # [{name, id}]
    mentions: Mapped[list] = mapped_column(JSONList, default=list)  # [{username, user_id, sec_uid}]
    region: Mapped[str | None] = mapped_column(String(16), nullable=True)
    language: Mapped[str | None] = mapped_column(String(16), nullable=True)
    content_labels: Mapped[list] = mapped_column(JSONList, default=list)
    is_ad: Mapped[bool] = mapped_column(Boolean, default=False)
    is_aigc: Mapped[bool] = mapped_column(Boolean, default=False)
    music_title: Mapped[str | None] = mapped_column(String(500), nullable=True)
    music_author: Mapped[str | None] = mapped_column(String(255), nullable=True)
    music_is_original: Mapped[bool | None] = mapped_column(Boolean, nullable=True)

    # Engagement at capture time
    view_count: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    like_count: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    comment_count: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    share_count: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    save_count: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    repost_count: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    # Media summary (details live in media_files / snapshot_media)
    media_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    file_size_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    video_codec: Mapped[str | None] = mapped_column(String(60), nullable=True)
    audio_codec: Mapped[str | None] = mapped_column(String(60), nullable=True)
    watermarked: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    image_count: Mapped[int] = mapped_column(Integer, default=0)

    # Stage outcomes -- graceful partial failure
    stages: Mapped[dict] = mapped_column(JSONDict, default=dict)  # {stage: {status, error, at}}
    missing_components: Mapped[list] = mapped_column(JSONList, default=list)
    # [{at, stages, job_id, extractor}] -- every repair attempt against this snapshot.
    retry_log: Mapped[list] = mapped_column(JSONList, default=list)

    # Diff against the previous snapshot
    has_text_diff: Mapped[bool] = mapped_column(Boolean, default=False)
    has_media_diff: Mapped[bool] = mapped_column(Boolean, default=False)
    text_diff: Mapped[dict | None] = mapped_column(JSONDict, nullable=True)
    previous_snapshot_id: Mapped[str | None] = mapped_column(String(36), nullable=True)

    # Verification
    manifest_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    ots_status: Mapped[str] = mapped_column(String(32), default="pending")  # pending | calendar | bitcoin | failed
    ots_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    is_hidden: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    hidden_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)

    post: Mapped["Post"] = relationship(back_populates="snapshots")
    media: Mapped[list["SnapshotMedia"]] = relationship(back_populates="snapshot", cascade="all, delete-orphan")
    comments: Mapped[list["Comment"]] = relationship(back_populates="snapshot", cascade="all, delete-orphan")
    transcripts: Mapped[list["Transcript"]] = relationship(back_populates="snapshot", cascade="all, delete-orphan")
    images: Mapped[list["PostImage"]] = relationship(back_populates="snapshot", cascade="all, delete-orphan")
    creator_snapshot: Mapped["CreatorSnapshot | None"] = relationship(
        secondary="snapshot_creator_snapshots", uselist=False
    )
    manifest: Mapped["Manifest | None"] = relationship(foreign_keys="Manifest.snapshot_id", uselist=False)


class SnapshotCreatorSnapshot(Base):
    __tablename__ = "snapshot_creator_snapshots"

    snapshot_id: Mapped[str] = mapped_column(ForeignKey("post_snapshots.id", ondelete="CASCADE"), primary_key=True)
    creator_snapshot_id: Mapped[str] = mapped_column(ForeignKey("creator_snapshots.id", ondelete="CASCADE"), primary_key=True)


class PostImage(Base):
    """One slide of a photo carousel, in display order."""

    __tablename__ = "post_images"
    __table_args__ = (UniqueConstraint("snapshot_id", "position", name="uq_snapshot_image_position"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    post_id: Mapped[str] = mapped_column(ForeignKey("posts.id", ondelete="CASCADE"), index=True)
    snapshot_id: Mapped[str] = mapped_column(ForeignKey("post_snapshots.id", ondelete="CASCADE"), index=True)
    position: Mapped[int] = mapped_column(Integer)
    media_file_id: Mapped[str | None] = mapped_column(ForeignKey("media_files.id", ondelete="SET NULL"), nullable=True)
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)

    post: Mapped["Post"] = relationship(back_populates="images")
    snapshot: Mapped["PostSnapshot"] = relationship(back_populates="images")
    media_file: Mapped["MediaFile | None"] = relationship()


# --------------------------------------------------------------------------- hashtags


class Hashtag(Base):
    __tablename__ = "hashtags"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    name: Mapped[str] = mapped_column(String(200), unique=True, index=True)  # lower-cased
    tiktok_hashtag_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    post_count: Mapped[int] = mapped_column(Integer, default=0)

    posts: Mapped[list["Post"]] = relationship(secondary="post_hashtags", back_populates="hashtags")


class PostHashtag(Base):
    __tablename__ = "post_hashtags"

    post_id: Mapped[str] = mapped_column(ForeignKey("posts.id", ondelete="CASCADE"), primary_key=True)
    hashtag_id: Mapped[str] = mapped_column(ForeignKey("hashtags.id", ondelete="CASCADE"), primary_key=True)


# --------------------------------------------------------------------------- comments


class Comment(Base):
    __tablename__ = "comments"
    __table_args__ = (
        UniqueConstraint("snapshot_id", "tiktok_comment_id", name="uq_snapshot_comment"),
        Index("ix_comments_snapshot_likes", "snapshot_id", "like_count"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    snapshot_id: Mapped[str] = mapped_column(ForeignKey("post_snapshots.id", ondelete="CASCADE"), index=True)
    tiktok_comment_id: Mapped[str] = mapped_column(String(64), index=True)
    parent_comment_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    text: Mapped[str] = mapped_column(Text, default="")
    user_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    username: Mapped[str | None] = mapped_column(String(60), nullable=True)
    display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    avatar_media_id: Mapped[str | None] = mapped_column(ForeignKey("media_files.id", ondelete="SET NULL"), nullable=True)
    like_count: Mapped[int] = mapped_column(Integer, default=0)
    reply_count: Mapped[int] = mapped_column(Integer, default=0)
    is_creator: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    commented_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    is_hidden: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    hidden_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)

    snapshot: Mapped["PostSnapshot"] = relationship(back_populates="comments")
    avatar_media: Mapped["MediaFile | None"] = relationship()


# --------------------------------------------------------------------------- transcripts


class Transcript(Base):
    __tablename__ = "transcripts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    snapshot_id: Mapped[str] = mapped_column(ForeignKey("post_snapshots.id", ondelete="CASCADE"), index=True)
    language: Mapped[str | None] = mapped_column(String(16), nullable=True)
    source: Mapped[TranscriptSource] = mapped_column(Enum(TranscriptSource))
    is_machine_generated: Mapped[bool] = mapped_column(Boolean, default=True)
    text: Mapped[str] = mapped_column(Text, default="")
    segments: Mapped[list] = mapped_column(JSONList, default=list)  # [{start, end, text}]
    model: Mapped[str | None] = mapped_column(String(120), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    snapshot: Mapped["PostSnapshot"] = relationship(back_populates="transcripts")


# --------------------------------------------------------------------------- verification


class Manifest(Base):
    __tablename__ = "manifests"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    snapshot_id: Mapped[str] = mapped_column(ForeignKey("post_snapshots.id", ondelete="CASCADE"), unique=True, index=True)
    canonical_json: Mapped[str] = mapped_column(Text)  # exact bytes that were hashed and signed
    manifest_sha256: Mapped[str] = mapped_column(String(64), index=True)
    signature_b64: Mapped[str] = mapped_column(Text)
    signing_key_id: Mapped[str] = mapped_column(String(64))
    public_key_b64: Mapped[str] = mapped_column(Text)
    ots_proof_b64: Mapped[str | None] = mapped_column(Text, nullable=True)
    ots_status: Mapped[str] = mapped_column(String(32), default="pending")
    bitcoin_block_height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    bitcoin_block_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    bitcoin_merkle_root: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    upgraded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


# --------------------------------------------------------------------------- jobs / requests


class ArchiveJob(Base):
    __tablename__ = "archive_jobs"
    __table_args__ = (Index("ix_archive_jobs_post_status", "post_id", "status"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    post_id: Mapped[str] = mapped_column(String(32), index=True)  # TikTok post id (not FK: post may not exist yet)
    input_url: Mapped[str] = mapped_column(String(1000))
    canonical_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    requested_by_user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    requester_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    requester_key: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)  # dedup key
    priority: Mapped[JobPriority] = mapped_column(Enum(JobPriority), default=JobPriority.manual, index=True)
    source: Mapped[str] = mapped_column(String(32), default="manual")
    status: Mapped[JobStage] = mapped_column(Enum(JobStage), default=JobStage.queued, index=True)
    progress: Mapped[int] = mapped_column(Integer, default=0)
    stage_history: Mapped[list] = mapped_column(JSONList, default=list)  # [{stage, at, note}]
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    snapshot_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    mirror_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    is_recapture: Mapped[bool] = mapped_column(Boolean, default=False)
    retry_of_job_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    component_retry: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    snapshot: Mapped["PostSnapshot | None"] = relationship(
        primaryjoin="foreign(ArchiveJob.snapshot_id) == PostSnapshot.id", uselist=False, viewonly=True
    )


class ArchiveRequest(Base):
    """One 'preserve this' request. Deduplicated per requester within a time window."""

    __tablename__ = "archive_requests"
    __table_args__ = (
        Index("ix_archive_requests_dedup", "post_id", "requester_key", "requested_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    post_id: Mapped[str] = mapped_column(String(32), index=True)
    requester_key: Mapped[str] = mapped_column(String(64))  # user id or hashed IP
    user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    job_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    counted: Mapped[bool] = mapped_column(Boolean, default=True)
    # A request is counted for de-duplication at submission time, but the post row may
    # not exist yet (the first request for a post). ``applied`` records whether it has
    # been added to the post's counter, so it is applied exactly once, whenever the
    # post appears.
    applied: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


# --------------------------------------------------------------------------- collections


class Collection(Base):
    __tablename__ = "collections"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    slug: Mapped[str] = mapped_column(String(120), unique=True, index=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(255))
    description: Mapped[str] = mapped_column(Text, default="")
    visibility: Mapped[Visibility] = mapped_column(Enum(Visibility), default=Visibility.public, index=True)
    is_featured: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    owner: Mapped["User"] = relationship(back_populates="collections")
    items: Mapped[list["CollectionItem"]] = relationship(
        back_populates="collection", cascade="all, delete-orphan", order_by="CollectionItem.position"
    )


class CollectionItem(Base):
    __tablename__ = "collection_items"
    __table_args__ = (UniqueConstraint("collection_id", "post_id", name="uq_collection_post"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    collection_id: Mapped[str] = mapped_column(ForeignKey("collections.id", ondelete="CASCADE"), index=True)
    post_id: Mapped[str] = mapped_column(ForeignKey("posts.id", ondelete="CASCADE"), index=True)
    position: Mapped[int] = mapped_column(Integer, default=0)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    collection: Mapped["Collection"] = relationship(back_populates="items")
    post: Mapped["Post"] = relationship()


# --------------------------------------------------------------------------- automation


class Watch(Base):
    __tablename__ = "watches"
    __table_args__ = (UniqueConstraint("user_id", "creator_id", name="uq_watch_user_creator"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    creator_id: Mapped[str] = mapped_column(ForeignKey("creators.id", ondelete="CASCADE"), index=True)
    poll_interval_minutes: Mapped[int] = mapped_column(Integer, default=360)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_email: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_in_app: Mapped[bool] = mapped_column(Boolean, default=True)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    next_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    posts_auto_archived: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    user: Mapped["User"] = relationship(back_populates="watches")
    creator: Mapped["Creator"] = relationship()


class Tracker(Base):
    __tablename__ = "trackers"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    kind: Mapped[TrackerKind] = mapped_column(Enum(TrackerKind), index=True)
    value: Mapped[str] = mapped_column(String(200), index=True)  # hashtag name or sound id
    sort: Mapped[str] = mapped_column(String(16), default="newest")  # newest | top
    max_posts_per_day: Mapped[int] = mapped_column(Integer, default=20)
    min_view_count: Mapped[int] = mapped_column(Integer, default=0)
    starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    posts_archived: Mapped[int] = mapped_column(Integer, default=0)
    archived_today: Mapped[int] = mapped_column(Integer, default=0)
    archived_today_date: Mapped[str | None] = mapped_column(String(10), nullable=True)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    user: Mapped["User"] = relationship(back_populates="trackers")


# --------------------------------------------------------------------------- mirrors / takedowns


class Mirror(Base):
    __tablename__ = "mirrors"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    snapshot_id: Mapped[str] = mapped_column(ForeignKey("post_snapshots.id", ondelete="CASCADE"), index=True)
    target: Mapped[str] = mapped_column(String(32), default="archive.org")
    status: Mapped[str] = mapped_column(String(32), default="pending", index=True)  # pending | uploading | done | failed
    identifier: Mapped[str | None] = mapped_column(String(255), nullable=True)
    item_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    wayback_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    files: Mapped[list] = mapped_column(JSONList, default=list)  # [{name, sha256, source_url}]
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    takedown_flagged: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    takedown_flagged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class TakedownRequest(Base):
    __tablename__ = "takedown_requests"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    target_type: Mapped[TakedownTarget] = mapped_column(Enum(TakedownTarget), index=True)
    post_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    snapshot_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    comment_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    reason: Mapped[str] = mapped_column(String(32))  # dmca | privacy | comment_removal | other
    requester_name: Mapped[str] = mapped_column(String(255))
    requester_email: Mapped[str] = mapped_column(String(320))
    is_rightsholder: Mapped[bool] = mapped_column(Boolean, default=False)
    statement: Mapped[str] = mapped_column(Text)
    evidence_url: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    status: Mapped[TakedownStatus] = mapped_column(Enum(TakedownStatus), default=TakedownStatus.pending, index=True)
    resolution_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    resolved_by_user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class ContentReport(Base):
    """A flag from any visitor that an archived post may be illegal or harmful.

    Reports are deliberately separate from takedown requests: a takedown is a formal
    claim from a rights holder or a commenter, whereas a report is a signal that
    something may need review. Reports never remove content by themselves; an
    administrator reviews them.
    """

    __tablename__ = "content_reports"
    __table_args__ = (Index("ix_content_reports_post_status", "post_id", "status"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    post_id: Mapped[str] = mapped_column(String(32), index=True)  # TikTok post id
    snapshot_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    category: Mapped[ReportCategory] = mapped_column(Enum(ReportCategory), index=True)
    details: Mapped[str] = mapped_column(Text, default="")
    # Optional: a reporter may flag content anonymously.
    reporter_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    # Hashed address, used only to rate-limit and to spot duplicate reports.
    reporter_key: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    page_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    status: Mapped[ReportStatus] = mapped_column(Enum(ReportStatus), default=ReportStatus.pending, index=True)
    resolution_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    resolved_by_user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
