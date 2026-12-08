"""Manifest canonicalisation, signing, and OpenTimestamps proofs.

Tests that talk to the public OpenTimestamps calendars are marked ``network`` and can
be skipped with ``-m "not network"``.
"""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import datetime, timezone

import pytest

from app.manifest import (
    ManifestFile,
    SigningKey,
    build_manifest,
    canonical_json,
    create_ots_proof,
    inspect_ots_proof,
    parse_ots_proof,
    seal_manifest,
    verify_manifest,
)


@pytest.fixture(scope="module")
def signing_key(tmp_path_factory):
    return SigningKey.load_or_create(tmp_path_factory.mktemp("keys") / "signing_key.pem")


def sample_manifest() -> dict:
    return build_manifest(
        snapshot_id="snap-1",
        post_id="7106594312292453675",
        captured_at=datetime(2026, 12, 7, 18, 0, tzinfo=timezone.utc),
        original_url="https://www.tiktok.com/@tiktok/video/7106594312292453675",
        metadata={"description": "frogs 🐸", "stats": {"views": 599100}, "tags": ["b", "a"]},
        files=[
            ManifestFile("original", "a" * 64, 3360445, "video/mp4"),
            ManifestFile("image", "b" * 64, 1, "image/jpeg", position=1),
            ManifestFile("image", "c" * 64, 2, "image/jpeg", position=0),
        ],
        extractor={"name": "tiktok_page", "version": "1"},
    )


class TestCanonicalJson:
    def test_key_order_does_not_matter(self):
        assert canonical_json({"b": 1, "a": 2}) == canonical_json({"a": 2, "b": 1})

    def test_no_insignificant_whitespace(self):
        assert canonical_json({"a": [1, 2]}) == '{"a":[1,2]}'

    def test_unicode_is_not_escaped(self):
        assert canonical_json({"t": "🐸"}) == '{"t":"🐸"}'

    def test_datetimes_are_utc_iso(self):
        assert canonical_json({"d": datetime(2026, 1, 1, tzinfo=timezone.utc)}) == '{"d":"2026-01-01T00:00:00Z"}'

    def test_stable_across_round_trip(self):
        manifest = sample_manifest()
        assert canonical_json(json.loads(canonical_json(manifest))) == canonical_json(manifest)

    def test_rejects_unserialisable(self):
        with pytest.raises(TypeError):
            canonical_json({"x": object()})


class TestManifest:
    def test_contains_every_file_and_metadata(self):
        manifest = sample_manifest()
        assert manifest["manifest_version"] == 1
        assert manifest["post_id"] == "7106594312292453675"
        assert manifest["captured_at"] == "2026-12-07T18:00:00Z"
        assert len(manifest["files"]) == 3
        assert manifest["metadata"]["stats"]["views"] == 599100

    def test_files_are_sorted_deterministically(self):
        files = sample_manifest()["files"]
        assert [(f["role"], f["position"]) for f in files] == [("image", 0), ("image", 1), ("original", 0)]

    def test_file_hash_and_size_are_recorded(self):
        original = next(f for f in sample_manifest()["files"] if f["role"] == "original")
        assert original["sha256"] == "a" * 64
        assert original["size_bytes"] == 3360445


class TestSigning:
    def test_signature_verifies(self, signing_key):
        data = canonical_json(sample_manifest()).encode("utf-8")
        signature = signing_key.sign(data)
        assert SigningKey.verify(data, signature, signing_key.public_key_b64)

    def test_tampered_data_fails(self, signing_key):
        data = canonical_json(sample_manifest()).encode("utf-8")
        signature = signing_key.sign(data)
        assert not SigningKey.verify(data + b" ", signature, signing_key.public_key_b64)

    def test_wrong_key_fails(self, signing_key, tmp_path):
        other = SigningKey.load_or_create(tmp_path / "other.pem")
        data = b"payload"
        assert not SigningKey.verify(data, signing_key.sign(data), other.public_key_b64)

    def test_key_is_persisted(self, tmp_path):
        path = tmp_path / "k.pem"
        first = SigningKey.load_or_create(path)
        second = SigningKey.load_or_create(path)
        assert first.key_id == second.key_id
        assert first.public_key_b64 == second.public_key_b64
        assert path.exists()

    def test_key_id_derives_from_public_key(self, signing_key):
        assert signing_key.key_id.startswith("ed25519:")
        assert len(signing_key.key_id) == len("ed25519:") + 16

    def test_public_key_pem_is_valid(self, signing_key):
        from cryptography.hazmat.primitives import serialization

        loaded = serialization.load_pem_public_key(signing_key.public_key_pem.encode("ascii"))
        assert loaded is not None


class TestSealAndVerify:
    def test_seal_without_network(self, signing_key):
        sealed = seal_manifest(sample_manifest(), signing_key, timestamp=False)
        assert sealed.manifest_sha256 == hashlib.sha256(sealed.canonical.encode("utf-8")).hexdigest()
        assert sealed.ots_proof == b""
        assert sealed.ots_status == "pending"
        result = verify_manifest(sealed.canonical, sealed.signature_b64, sealed.public_key_b64)
        assert result["signature_valid"] is True
        assert result["manifest_sha256"] == sealed.manifest_sha256

    def test_verification_detects_a_changed_manifest(self, signing_key):
        sealed = seal_manifest(sample_manifest(), signing_key, timestamp=False)
        tampered = sealed.canonical.replace('"views":599100', '"views":1')
        result = verify_manifest(tampered, sealed.signature_b64, sealed.public_key_b64)
        assert result["signature_valid"] is False
        assert result["manifest_sha256"] != sealed.manifest_sha256

    def test_calendar_failure_does_not_raise(self, signing_key, monkeypatch):
        import app.manifest as manifest_module

        def boom(*args, **kwargs):
            raise RuntimeError("calendars unreachable")

        monkeypatch.setattr(manifest_module, "create_ots_proof", boom)
        sealed = seal_manifest(sample_manifest(), signing_key, timestamp=True)
        assert sealed.ots_status == "failed"
        assert sealed.ots_proof == b""


class TestOtsProofInspection:
    def test_empty_proof(self):
        assert inspect_ots_proof(b"")["status"] == "none"

    def test_invalid_proof(self):
        assert inspect_ots_proof(b"not a proof")["status"] == "invalid"

    def test_parse_round_trip_of_a_synthetic_proof(self):
        from opentimestamps.core import notary, serialize, timestamp

        root = timestamp.Timestamp(hashlib.sha256(b"manifest").digest())
        root.attestations.add(notary.PendingAttestation("https://alice.btc.calendar.opentimestamps.org"))
        import io

        buffer = io.BytesIO()
        timestamp.DetachedTimestampFile(timestamp.OpSHA256(), root).serialize(serialize.StreamSerializationContext(buffer))
        proof = buffer.getvalue()

        info = inspect_ots_proof(proof)
        assert info["status"] == "calendar"
        assert info["pending_calendars"] == ["https://alice.btc.calendar.opentimestamps.org"]
        assert info["bitcoin"] is None
        # The detached file must commit to the SHA-256 of the manifest bytes.
        assert parse_ots_proof(proof).timestamp.msg == hashlib.sha256(b"manifest").digest()

    def test_bitcoin_attestation_is_reported(self):
        from opentimestamps.core import serialize, timestamp
        import io

        root = timestamp.Timestamp(hashlib.sha256(b"m").digest())
        root.attestations.add(timestamp.BitcoinBlockHeaderAttestation(800000))
        buffer = io.BytesIO()
        timestamp.DetachedTimestampFile(timestamp.OpSHA256(), root).serialize(serialize.StreamSerializationContext(buffer))
        info = inspect_ots_proof(buffer.getvalue())
        assert info["status"] == "bitcoin"
        assert info["bitcoin"] == {"block_height": 800000}


@pytest.mark.network
class TestOtsCalendars:
    def test_real_calendars_accept_the_manifest_hash(self):
        data = canonical_json(sample_manifest()).encode("utf-8")
        proof, status = create_ots_proof(data, timeout=20)
        assert status == "calendar"
        assert proof.startswith(b"\x00OpenTimestamps\x00\x00Proof")
        info = inspect_ots_proof(proof)
        assert info["status"] == "calendar"
        assert len(info["pending_calendars"]) >= 1
        assert parse_ots_proof(proof).timestamp.msg == hashlib.sha256(data).digest()
