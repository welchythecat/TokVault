"""Media processing helpers built on ffmpeg/ffprobe: probing, transcoding, audio
extraction, thumbnails, and slideshow rendering.

Every function returns a path in a caller-provided work directory; nothing here
touches the database or object storage.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .config import Settings, get_settings

log = logging.getLogger(__name__)


class MediaError(RuntimeError):
    pass


@dataclass
class ProbeResult:
    width: int | None = None
    height: int | None = None
    duration_seconds: float | None = None
    video_codec: str | None = None
    audio_codec: str | None = None
    bitrate: int | None = None
    size_bytes: int = 0
    has_audio: bool = False
    has_video: bool = False
    format_name: str | None = None


def sha256_file(path: str | os.PathLike[str]) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class MediaProcessor:
    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.ffmpeg = self.settings.ffmpeg_bin
        self.ffprobe = self.settings.ffprobe_bin

    def available(self) -> bool:
        return shutil.which(self.ffmpeg) is not None and shutil.which(self.ffprobe) is not None

    # -- internals -----------------------------------------------------------

    def _run(self, args: list[str], timeout: int = 600) -> subprocess.CompletedProcess:
        try:
            proc = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
        except FileNotFoundError as exc:
            raise MediaError(f"{args[0]} is not installed or not on PATH") from exc
        except subprocess.TimeoutExpired as exc:
            raise MediaError(f"{args[0]} timed out after {timeout}s") from exc
        if proc.returncode != 0:
            raise MediaError(f"{args[0]} failed: {(proc.stderr or '').strip()[-600:]}")
        return proc

    # -- probing -------------------------------------------------------------

    def probe(self, path: str | os.PathLike[str]) -> ProbeResult:
        proc = self._run(
            [
                self.ffprobe, "-v", "error", "-print_format", "json",
                "-show_format", "-show_streams", str(path),
            ],
            timeout=120,
        )
        try:
            info = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise MediaError("ffprobe returned invalid JSON") from exc

        result = ProbeResult(size_bytes=os.path.getsize(path))
        fmt = info.get("format") or {}
        result.format_name = fmt.get("format_name")
        if fmt.get("duration"):
            try:
                result.duration_seconds = float(fmt["duration"])
            except ValueError:
                pass
        if fmt.get("bit_rate"):
            try:
                result.bitrate = int(fmt["bit_rate"])
            except ValueError:
                pass
        for stream in info.get("streams") or []:
            kind = stream.get("codec_type")
            if kind == "video" and not result.has_video:
                result.has_video = True
                result.video_codec = stream.get("codec_name")
                result.width = stream.get("width")
                result.height = stream.get("height")
                if not result.duration_seconds and stream.get("duration"):
                    try:
                        result.duration_seconds = float(stream["duration"])
                    except ValueError:
                        pass
            elif kind == "audio" and not result.has_audio:
                result.has_audio = True
                result.audio_codec = stream.get("codec_name")
        return result

    # -- transcoding ---------------------------------------------------------

    def to_web_mp4(self, src: str, dst: str, *, max_height: int = 1080, crf: int = 23) -> str:
        """H.264/AAC MP4 with faststart, scaled down to ``max_height`` if larger."""
        self._run(
            [
                self.ffmpeg, "-y", "-v", "error", "-i", src,
                "-vf", f"scale='if(gt(ih,{max_height}),-2,iw)':'if(gt(ih,{max_height}),{max_height},ih)'",
                "-c:v", "libx264", "-preset", "medium", "-crf", str(crf), "-pix_fmt", "yuv420p",
                "-profile:v", "high", "-level", "4.1",
                "-c:a", "aac", "-b:a", "128k", "-ac", "2",
                "-movflags", "+faststart",
                "-map", "0:v:0", "-map", "0:a:0?",
                dst,
            ]
        )
        return dst

    def extract_audio(self, src: str, dst: str, *, fmt: str = "mp3") -> str:
        """Extract audio as MP3 (default) or M4A. Works on video files and audio-only files."""
        if fmt == "mp3":
            codec_args = ["-c:a", "libmp3lame", "-b:a", "192k"]
        elif fmt == "m4a":
            codec_args = ["-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart"]
        else:
            raise ValueError("fmt must be mp3 or m4a")
        self._run([self.ffmpeg, "-y", "-v", "error", "-i", src, "-vn", *codec_args, dst])
        return dst

    def thumbnail(self, src: str, dst: str, *, at_seconds: float = 1.0, width: int = 480) -> str:
        """Grab a poster frame. Falls back to the first frame for very short clips."""
        for timestamp in (at_seconds, 0.0):
            try:
                self._run(
                    [
                        self.ffmpeg, "-y", "-v", "error", "-ss", f"{timestamp:.3f}", "-i", src,
                        "-frames:v", "1", "-vf", f"scale={width}:-2", "-q:v", "3", dst,
                    ],
                    timeout=120,
                )
                if os.path.getsize(dst) > 0:
                    return dst
            except MediaError as exc:
                log.info("thumbnail at %ss failed: %s", timestamp, exc)
        raise MediaError("could not generate a thumbnail")

    def image_thumbnail(self, src: str, dst: str, *, width: int = 480) -> str:
        self._run(
            [self.ffmpeg, "-y", "-v", "error", "-i", src, "-frames:v", "1", "-vf", f"scale={width}:-2", "-q:v", "3", dst],
            timeout=120,
        )
        return dst

    # -- slideshow -----------------------------------------------------------

    def render_slideshow(
        self,
        images: list[str],
        audio: str | None,
        dst: str,
        *,
        seconds_per_image: float = 3.0,
        size: tuple[int, int] = (1080, 1920),
        crf: int = 23,
    ) -> str:
        """Render a carousel into a single MP4 (images + optional music track).

        Each image is scaled to fit ``size`` and padded so the output has a constant
        frame size; the audio track is trimmed to the slideshow length when it is longer.
        """
        if not images:
            raise MediaError("no images to render")
        work = Path(dst).parent
        concat = work / "slideshow_concat.txt"
        lines = []
        for image in images:
            escaped = str(Path(image).resolve()).replace("'", "'\\''")
            lines.append(f"file '{escaped}'")
            lines.append(f"duration {seconds_per_image}")
        # The concat demuxer needs the last file repeated to give it a duration.
        escaped_last = str(Path(images[-1]).resolve()).replace("'", "'\\''")
        lines.append(f"file '{escaped_last}'")
        concat.write_text("\n".join(lines) + "\n", encoding="utf-8")

        width, height = size
        vf = (
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black,"
            "format=yuv420p"
        )
        args = [
            self.ffmpeg, "-y", "-v", "error",
            "-f", "concat", "-safe", "0", "-i", str(concat),
        ]
        if audio:
            args += ["-i", audio]
        args += [
            "-vf", vf, "-r", "30",
            "-c:v", "libx264", "-preset", "medium", "-crf", str(crf),
            "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        ]
        if audio:
            args += ["-c:a", "aac", "-b:a", "128k", "-ac", "2", "-shortest"]
        args += [dst]
        try:
            self._run(args, timeout=900)
        finally:
            concat.unlink(missing_ok=True)
        return dst
