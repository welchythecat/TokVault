"""Speech-to-text transcription with faster-whisper, plus TikTok caption ingestion.

Whisper runs as its own worker (``app.workers.transcribe``) so a slow transcription
never holds up an archive. The model is loaded lazily and cached per process.
"""

from __future__ import annotations

import logging
import os
import tempfile
from dataclasses import dataclass, field

from .config import get_settings

log = logging.getLogger(__name__)

_model = None
_model_name: str | None = None


class TranscriptionError(RuntimeError):
    pass


@dataclass
class TranscriptResult:
    text: str
    segments: list[dict] = field(default_factory=list)
    language: str | None = None
    model: str = ""
    source: str = "whisper"
    is_machine_generated: bool = True


def available() -> bool:
    try:
        import faster_whisper  # noqa: F401

        return True
    except Exception:
        return False


def _load_model():
    global _model, _model_name
    settings = get_settings()
    if _model is None or _model_name != settings.whisper_model:
        try:
            from faster_whisper import WhisperModel
        except Exception as exc:  # pragma: no cover
            raise TranscriptionError(f"faster-whisper is not installed: {exc}") from exc
        log.info("loading Whisper model %s on %s", settings.whisper_model, settings.whisper_device)
        _model = WhisperModel(settings.whisper_model, device=settings.whisper_device, compute_type="int8")
        _model_name = settings.whisper_model
    return _model


def decode_audio(path: str | os.PathLike[str], sample_rate: int = 16_000):
    """Decode any audio/video file to mono float32 samples at ``sample_rate``.

    faster-whisper's own decoder goes through PyAV, whose API has changed across
    releases (e.g. ``metadata_errors`` was removed in PyAV 19). TokVault already
    depends on ffmpeg, so decoding here keeps transcription independent of PyAV.
    """
    import subprocess

    import numpy as np

    settings = get_settings()
    try:
        proc = subprocess.run(
            [
                settings.ffmpeg_bin, "-v", "error", "-i", str(path),
                "-f", "s16le", "-acodec", "pcm_s16le", "-ac", "1", "-ar", str(sample_rate), "-",
            ],
            capture_output=True,
            timeout=600,
        )
    except FileNotFoundError as exc:
        raise TranscriptionError(f"{settings.ffmpeg_bin} is not installed or not on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise TranscriptionError("ffmpeg timed out while decoding audio") from exc
    if proc.returncode != 0:
        raise TranscriptionError(f"ffmpeg could not decode audio: {proc.stderr.decode('utf-8', 'replace')[-300:]}")
    if not proc.stdout:
        raise TranscriptionError("the file contains no decodable audio")
    return np.frombuffer(proc.stdout, dtype=np.int16).astype(np.float32) / 32768.0


def transcribe_file(path: str | os.PathLike[str], *, language: str | None = None) -> TranscriptResult:
    """Transcribe an audio or video file. Returns timestamped segments."""
    model = _load_model()
    samples = decode_audio(path)
    try:
        segments_iter, info = model.transcribe(
            samples,
            language=language,
            vad_filter=True,
            beam_size=5,
            condition_on_previous_text=False,
        )
    except Exception as exc:
        raise TranscriptionError(f"Whisper failed: {exc}") from exc

    segments: list[dict] = []
    for seg in segments_iter:
        text = (seg.text or "").strip()
        if not text:
            continue
        segments.append({"start": round(float(seg.start), 3), "end": round(float(seg.end), 3), "text": text})

    return TranscriptResult(
        text=" ".join(s["text"] for s in segments),
        segments=segments,
        language=getattr(info, "language", None) or language,
        model=_model_name or "",
        source="whisper",
        is_machine_generated=True,
    )


def transcribe_bytes(data: bytes, suffix: str = ".mp3") -> TranscriptResult:
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        tmp.write(data)
        path = tmp.name
    try:
        return transcribe_file(path)
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
