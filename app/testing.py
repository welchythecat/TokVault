"""Settings used by the unit tests: no network mirroring, no inline transcription."""

from __future__ import annotations

from .config import Settings


def make_test_settings(**overrides) -> Settings:
    base = {
        "environment": "test",
        "secret_key": "test-secret",
        "mirror_enabled": False,
        "transcribe_inline": False,
        "render_slideshow_video": True,
        "max_comments": 50,
        "max_comment_replies": 200,
        "max_carousel_images": 60,
        "extractor_max_retries": 0,
        "s3_bucket_hot": "hot-bucket",
        "s3_bucket_cold": "cold-bucket",
    }
    base.update(overrides)
    return Settings(**base)
