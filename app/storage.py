"""S3-compatible object storage with hot/cold tiering.

All media is content-addressed: the object key is derived from the SHA-256 of the
file, so identical files are stored once and referenced many times.

* Hot bucket  -- thumbnails, metadata, transcripts and anything recently viewed.
* Cold bucket -- originals and renditions that nobody has viewed for a while.
  Cold objects are restored on demand; the API reports ``restoring`` while that happens.

The tiering worker (``app.workers.tiering``) moves objects between buckets. Moving to
cold is a server-side copy + delete; restoring is a copy back, then the cold copy is
removed once the hot copy is confirmed.
"""

from __future__ import annotations

import io
import logging
from datetime import datetime, timezone
from typing import BinaryIO, Iterable

import boto3
from botocore.client import Config
from botocore.exceptions import BotoCoreError, ClientError

from .config import Settings, get_settings

log = logging.getLogger(__name__)


class StorageError(RuntimeError):
    pass


class ObjectNotFound(StorageError):
    pass


def content_type_for(filename: str, fallback: str = "application/octet-stream") -> str:
    import mimetypes

    guessed, _ = mimetypes.guess_type(filename)
    return guessed or fallback


class Storage:
    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        cfg = Config(signature_version="s3v4", s3={"addressing_style": "path"})
        self.client = boto3.client(
            "s3",
            endpoint_url=self.settings.s3_endpoint_url,
            aws_access_key_id=self.settings.s3_access_key,
            aws_secret_access_key=self.settings.s3_secret_key,
            region_name=self.settings.s3_region,
            config=cfg,
        )
        self.hot = self.settings.s3_bucket_hot
        self.cold = self.settings.s3_bucket_cold

    # -- buckets -------------------------------------------------------------

    def ensure_buckets(self) -> None:
        for bucket in (self.hot, self.cold):
            try:
                self.client.head_bucket(Bucket=bucket)
            except ClientError:
                try:
                    self.client.create_bucket(Bucket=bucket)
                except ClientError as exc:  # race with another worker
                    if exc.response.get("Error", {}).get("Code") not in ("BucketAlreadyOwnedByYou", "BucketAlreadyExists"):
                        raise
        self._apply_lifecycle()

    def _apply_lifecycle(self) -> None:
        """Best-effort lifecycle rules. The tiering worker is the source of truth;
        the rule is a safety net for deployments that forget to run it."""
        try:
            self.client.put_bucket_lifecycle_configuration(
                Bucket=self.hot,
                LifecycleConfiguration={
                    "Rules": [
                        {
                            "ID": "tokvault-tier-to-cold",
                            "Status": "Enabled",
                            "Filter": {"Prefix": "media/"},
                            "Transitions": [{"Days": self.settings.cold_after_days, "StorageClass": "GLACIER_IR"}],
                        }
                    ]
                },
            )
        except (ClientError, BotoCoreError) as exc:
            log.info("could not set lifecycle rule on %s: %s", self.hot, exc)

    # -- keys ----------------------------------------------------------------

    @staticmethod
    def key_for(sha256: str, filename: str) -> str:
        suffix = ""
        if "." in filename:
            suffix = "." + filename.rsplit(".", 1)[1].lower()
        return f"media/{sha256[:2]}/{sha256[2:4]}/{sha256}{suffix}"

    # -- basic operations ----------------------------------------------------

    def put_bytes(self, data: bytes, key: str, content_type: str, bucket: str | None = None) -> None:
        self._put(io.BytesIO(data), key, content_type, bucket or self.hot)

    def put_file(self, path: str, key: str, content_type: str, bucket: str | None = None) -> None:
        with open(path, "rb") as fh:
            self._put(fh, key, content_type, bucket or self.hot)

    def _put(self, stream: BinaryIO, key: str, content_type: str, bucket: str) -> None:
        try:
            self.client.upload_fileobj(stream, bucket, key, ExtraArgs={"ContentType": content_type})
        except (ClientError, BotoCoreError) as exc:
            raise StorageError(f"upload to {bucket}/{key} failed: {exc}") from exc

    def get_bytes(self, key: str, bucket: str | None = None) -> bytes:
        try:
            response = self.client.get_object(Bucket=bucket or self.hot, Key=key)
            return response["Body"].read()
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                raise ObjectNotFound(f"{bucket or self.hot}/{key}") from exc
            raise StorageError(str(exc)) from exc

    def exists(self, key: str, bucket: str | None = None) -> bool:
        try:
            self.client.head_object(Bucket=bucket or self.hot, Key=key)
            return True
        except ClientError:
            return False

    def delete(self, key: str, bucket: str | None = None) -> None:
        try:
            self.client.delete_object(Bucket=bucket or self.hot, Key=key)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "NoSuchKey":
                raise StorageError(str(exc)) from exc

    # -- streaming / range reads --------------------------------------------

    def open_range(self, key: str, bucket: str | None = None, start: int = 0, end: int | None = None):
        kwargs = {"Bucket": bucket or self.hot, "Key": key}
        if start or end is not None:
            kwargs["Range"] = f"bytes={start}-{'' if end is None else end}"
        try:
            return self.client.get_object(**kwargs)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                raise ObjectNotFound(f"{bucket or self.hot}/{key}") from exc
            raise StorageError(str(exc)) from exc

    # -- tiering -------------------------------------------------------------

    def copy(self, src_bucket: str, src_key: str, dst_bucket: str, dst_key: str) -> None:
        try:
            self.client.copy_object(
                Bucket=dst_bucket,
                Key=dst_key,
                CopySource={"Bucket": src_bucket, "Key": src_key},
                MetadataDirective="COPY",
            )
        except (ClientError, BotoCoreError) as exc:
            raise StorageError(f"copy {src_bucket}/{src_key} -> {dst_bucket}/{dst_key} failed: {exc}") from exc

    def move_to_cold(self, key: str) -> None:
        self.copy(self.hot, key, self.cold, key)
        if not self.exists(key, self.cold):
            raise StorageError(f"cold copy of {key} not found after copy")
        self.delete(key, self.hot)

    def restore_to_hot(self, key: str) -> None:
        self.copy(self.cold, key, self.hot, key)
        if not self.exists(key, self.hot):
            raise StorageError(f"hot copy of {key} not found after restore")
        self.delete(key, self.cold)

    # -- presigned URLs ------------------------------------------------------

    def presigned_url(self, key: str, bucket: str | None = None, expires: int = 3600, filename: str | None = None) -> str:
        params = {"Bucket": bucket or self.hot, "Key": key}
        if filename:
            params["ResponseContentDisposition"] = f'attachment; filename="{filename}"'
        try:
            return self.client.generate_presigned_url("get_object", Params=params, ExpiresIn=expires)
        except (ClientError, BotoCoreError) as exc:
            raise StorageError(str(exc)) from exc

    def list_keys(self, bucket: str, prefix: str = "media/") -> Iterable[dict]:
        paginator = self.client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
            for obj in page.get("Contents", []):
                yield {"key": obj["Key"], "size": obj["Size"], "last_modified": obj["LastModified"]}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
