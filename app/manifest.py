"""Manifests, signing, and OpenTimestamps proofs.

For every snapshot TokVault builds a *manifest*: a canonical JSON document listing
the SHA-256 of every archived file plus the snapshot's metadata. The manifest is

1. hashed (SHA-256),
2. signed with the site's Ed25519 signing key, and
3. submitted to OpenTimestamps calendars, which anchor the hash in Bitcoin.

The resulting ``.ots`` proof is stored next to the manifest. Anyone can verify a
snapshot with ``ots verify`` and the published public key -- no trust in TokVault
is required.

Canonical JSON follows RFC 8785-style rules: UTF-8, sorted keys, no insignificant
whitespace. ``json.dumps(..., sort_keys=True, separators=(",", ":"), ensure_ascii=False)``
produces the same bytes for the same data on every platform.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from .config import get_settings

log = logging.getLogger(__name__)

MANIFEST_VERSION = 1
OTS_CALENDARS = (
    "https://a.pool.opentimestamps.org",
    "https://b.pool.opentimestamps.org",
    "https://a.pool.eternitywall.com",
    "https://ots.btc.catallaxy.com",
)


def canonical_json(data: Any) -> str:
    """Deterministic JSON encoding. The returned string is what gets hashed and signed."""
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=_default)


def _default(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    if hasattr(value, "value"):  # Enum
        return value.value
    raise TypeError(f"not JSON serialisable: {type(value)!r}")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass
class ManifestFile:
    role: str
    sha256: str
    size_bytes: int
    content_type: str
    position: int = 0
    label: str | None = None

    def to_dict(self) -> dict:
        return {
            "role": self.role,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "content_type": self.content_type,
            "position": self.position,
            "label": self.label,
        }


def build_manifest(
    *,
    snapshot_id: str,
    post_id: str,
    captured_at: datetime,
    original_url: str,
    metadata: dict,
    files: list[ManifestFile],
    extractor: dict | None = None,
) -> dict:
    """Assemble the manifest document (before canonicalisation)."""
    return {
        "manifest_version": MANIFEST_VERSION,
        "snapshot_id": snapshot_id,
        "post_id": post_id,
        "captured_at": captured_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        "original_url": original_url,
        "extractor": extractor or {},
        "metadata": metadata,
        "files": sorted((f.to_dict() for f in files), key=lambda f: (f["role"], f["position"], f["sha256"])),
    }


# --------------------------------------------------------------------------- signing


class SigningKey:
    """Ed25519 key pair. Generated on first use and stored at ``signing_key_path``."""

    def __init__(self, private_key: Ed25519PrivateKey, key_id: str) -> None:
        self.private_key = private_key
        self.key_id = key_id

    @classmethod
    def load_or_create(cls, path: str | os.PathLike[str] | None = None) -> "SigningKey":
        path = Path(path or get_settings().signing_key_path)
        if path.exists():
            loaded = serialization.load_pem_private_key(path.read_bytes(), password=None)
            if not isinstance(loaded, Ed25519PrivateKey):
                raise TypeError("signing key is not an Ed25519 private key")
            private_key = loaded
        else:
            private_key = Ed25519PrivateKey.generate()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(
                private_key.private_bytes(
                    encoding=serialization.Encoding.PEM,
                    format=serialization.PrivateFormat.PKCS8,
                    encryption_algorithm=serialization.NoEncryption(),
                )
            )
            try:
                os.chmod(path, 0o600)
            except OSError:  # Windows
                pass
        return cls(private_key, key_id=cls._key_id(private_key.public_key()))

    @staticmethod
    def _key_id(public_key: Ed25519PublicKey) -> str:
        raw = public_key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        return "ed25519:" + sha256_hex(raw)[:16]

    @property
    def public_key_b64(self) -> str:
        raw = self.private_key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        return base64.b64encode(raw).decode("ascii")

    @property
    def public_key_pem(self) -> str:
        return self.private_key.public_key().public_bytes(
            encoding=serialization.Encoding.PEM, format=serialization.PublicFormat.SubjectPublicKeyInfo
        ).decode("ascii")

    def sign(self, data: bytes) -> str:
        return base64.b64encode(self.private_key.sign(data)).decode("ascii")

    @staticmethod
    def verify(data: bytes, signature_b64: str, public_key_b64: str) -> bool:
        try:
            public_key = Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key_b64))
            public_key.verify(base64.b64decode(signature_b64), data)
            return True
        except Exception:
            return False


# --------------------------------------------------------------------------- OpenTimestamps


class OTSError(RuntimeError):
    pass


def _ots_modules():
    from opentimestamps.core import notary, serialize, timestamp

    return timestamp, notary, serialize


def create_ots_proof(manifest_bytes: bytes, *, timeout: float = 15.0, calendars: tuple[str, ...] = OTS_CALENDARS) -> tuple[bytes, str]:
    """Submit the manifest hash to OpenTimestamps calendars.

    Returns ``(proof_bytes, status)`` where status is ``"calendar"`` (pending
    Bitcoin confirmation) or ``"failed"``. The proof is a detached ``.ots`` file
    that commits to the SHA-256 of ``manifest_bytes``.
    """
    timestamp_mod, notary, serialize = _ots_modules()
    from opentimestamps.calendar import RemoteCalendar

    digest = hashlib.sha256(manifest_bytes).digest()
    root = timestamp_mod.Timestamp(digest)
    submitted = 0
    for url in calendars:
        try:
            calendar = RemoteCalendar(url, user_agent="TokVault/0.1")
            response = calendar.submit(digest, timeout=timeout)
            root.merge(response)
            submitted += 1
        except Exception as exc:
            log.warning("OTS calendar %s failed: %s", url, exc)

    if not submitted:
        return b"", "failed"

    detached = timestamp_mod.DetachedTimestampFile(timestamp_mod.OpSHA256(), root)
    buffer = io.BytesIO()
    detached.serialize(serialize.StreamSerializationContext(buffer))
    return buffer.getvalue(), "calendar"


def parse_ots_proof(proof_bytes: bytes):
    """Load a detached .ots proof and return the DetachedTimestampFile."""
    timestamp_mod, _, serialize = _ots_modules()
    return timestamp_mod.DetachedTimestampFile.deserialize(serialize.StreamDeserializationContext(io.BytesIO(proof_bytes)))


def inspect_ots_proof(proof_bytes: bytes) -> dict:
    """Summarise a proof: which calendars are pending and which Bitcoin block attests it."""
    timestamp_mod, notary, _ = _ots_modules()
    if not proof_bytes:
        return {"status": "none", "pending_calendars": [], "bitcoin": None, "attestations": 0}
    try:
        detached = parse_ots_proof(proof_bytes)
    except Exception as exc:
        return {"status": "invalid", "error": str(exc), "pending_calendars": [], "bitcoin": None, "attestations": 0}

    pending: list[str] = []
    bitcoin: dict | None = None
    total = 0
    # all_attestations() yields (msg, attestation) pairs.
    for _msg, attestation in detached.timestamp.all_attestations():
        total += 1
        if isinstance(attestation, notary.PendingAttestation):
            pending.append(attestation.uri)
        elif isinstance(attestation, timestamp_mod.BitcoinBlockHeaderAttestation):
            bitcoin = {"block_height": attestation.height}
    status = "bitcoin" if bitcoin else ("calendar" if pending else "unknown")
    return {"status": status, "pending_calendars": pending, "bitcoin": bitcoin, "attestations": total}


def upgrade_ots_proof(proof_bytes: bytes, *, timeout: float = 15.0, calendars: tuple[str, ...] = OTS_CALENDARS) -> tuple[bytes, dict]:
    """Ask the calendars whether the pending commitment has been anchored in Bitcoin.

    Returns the (possibly new) proof bytes and an inspection summary.
    """
    timestamp_mod, _, serialize = _ots_modules()
    from opentimestamps.calendar import CommitmentNotFoundError, RemoteCalendar

    detached = parse_ots_proof(proof_bytes)
    # Every pending leaf commits to a calendar-specific nonce. Re-derive those
    # commitments by walking the tree, then ask each calendar for its timestamp.
    leaves = _pending_commitments(detached.timestamp)
    for commitment, calendar_url in leaves:
        try:
            calendar = RemoteCalendar(calendar_url, user_agent="TokVault/0.1")
            upgraded = calendar.get_timestamp(commitment, timeout=timeout)
        except CommitmentNotFoundError:
            continue  # calendar has not anchored this commitment yet
        except Exception as exc:
            log.debug("OTS upgrade from %s: %s", calendar_url, exc)
            continue
        detached.timestamp.merge(upgraded)

    buffer = io.BytesIO()
    detached.serialize(serialize.StreamSerializationContext(buffer))
    new_bytes = buffer.getvalue()
    return new_bytes, inspect_ots_proof(new_bytes)


def _pending_commitments(node) -> list[tuple[bytes, str]]:
    from opentimestamps.core import notary

    found: list[tuple[bytes, str]] = []
    for attestation in node.attestations:
        if isinstance(attestation, notary.PendingAttestation):
            found.append((node.msg, attestation.uri))
    for _op, child in node.ops.items():
        found.extend(_pending_commitments(child))
    return found


# --------------------------------------------------------------------------- full flow


@dataclass
class SealedManifest:
    canonical: str
    manifest_sha256: str
    signature_b64: str
    signing_key_id: str
    public_key_b64: str
    ots_proof: bytes
    ots_status: str


def seal_manifest(manifest: dict, signing_key: SigningKey, *, timestamp: bool = True) -> SealedManifest:
    """Canonicalise, hash, sign and (optionally) timestamp a manifest."""
    canonical = canonical_json(manifest)
    data = canonical.encode("utf-8")
    digest = sha256_hex(data)
    signature = signing_key.sign(data)
    proof, status = (b"", "pending")
    if timestamp:
        try:
            proof, status = create_ots_proof(data)
        except Exception as exc:  # never let a calendar outage fail an archive
            log.warning("OpenTimestamps submission failed: %s", exc)
            proof, status = b"", "failed"
    return SealedManifest(
        canonical=canonical,
        manifest_sha256=digest,
        signature_b64=signature,
        signing_key_id=signing_key.key_id,
        public_key_b64=signing_key.public_key_b64,
        ots_proof=proof,
        ots_status=status,
    )


def verify_manifest(canonical: str, signature_b64: str, public_key_b64: str) -> dict:
    """Check that the stored manifest bytes match their hash and signature."""
    data = canonical.encode("utf-8")
    digest = sha256_hex(data)
    return {
        "manifest_sha256": digest,
        "signature_valid": SigningKey.verify(data, signature_b64, public_key_b64),
    }
