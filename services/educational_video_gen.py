"""Isolated Educational Video Media Generation, Validation & Recovery Service.

Strictly scoped to Educational Video:
- Enforces the two-category visual policy: Images vs Videos (no extra categories).
- Uses affordable non-Kling FAL video models exclusively:
    Primary:   minimax/h3-max-turbo/text-to-video ($0.025/s)
               minimax/h3-max-turbo/image-to-video ($0.025/s)
    Secondary: fal-ai/wan/v2.2-a14b/text-to-video/turbo ($0.10/video)
               fal-ai/wan/v2.2-a14b/image-to-video/turbo ($0.10/video)
- Hard-blocks Kling everywhere in Educational Video.
- Persists every FAL job (EduMediaGenerationJob) for idempotency, worker recovery,
  bounded retries with exponential backoff, and scene-level recovery.
- Validates every generated video via FFprobe/FFmpeg (stream, codec, resolution,
  duration, FPS, decodability, real motion vs static image, browser playback, and
  Supabase MIME/byte-range headers).
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

import fal_client
import requests
from flask import current_app, has_app_context

from models import EduAIUsageLog, EduMediaGenerationJob, EduSceneAsset, db
from services.ai_products import redact_secrets
from services.educational_prompt import record_educational_ai_usage

logger = logging.getLogger(__name__)

# Verified live via https://api.fal.ai/v1/models and /v1/models/pricing
EDU_FAL_PRIMARY_T2V_MODEL = "minimax/h3-max-turbo/text-to-video"
EDU_FAL_PRIMARY_I2V_MODEL = "minimax/h3-max-turbo/image-to-video"
EDU_FAL_SECONDARY_T2V_MODEL = "fal-ai/wan/v2.2-a14b/text-to-video/turbo"
EDU_FAL_SECONDARY_I2V_MODEL = "fal-ai/wan/v2.2-a14b/image-to-video/turbo"

# Pricing verified from FAL API ($/sec for per_second models, $/video for flat models)
EDU_FAL_MODEL_PRICING: Dict[str, Tuple[str, float]] = {
    EDU_FAL_PRIMARY_T2V_MODEL: ("per_second", 0.025),
    EDU_FAL_PRIMARY_I2V_MODEL: ("per_second", 0.025),
    EDU_FAL_SECONDARY_T2V_MODEL: ("per_video", 0.10),
    EDU_FAL_SECONDARY_I2V_MODEL: ("per_video", 0.10),
    "fal-ai/wan/v2.2-5b/text-to-video/fast-wan": ("per_video", 0.025),
    "fal-ai/ltx-2.3/text-to-video/fast": ("per_second", 0.06),
    "fal-ai/ltx-2.3/image-to-video/fast": ("per_second", 0.06),
}

BLOCKED_MODEL_SUBSTRINGS = ("kling", "veo", "sora", "runway", "gen-3", "gen3")

MAX_DOWNLOAD_BYTES = 250 * 1024 * 1024
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_POLL_TIMEOUT_SECONDS = 600
DEFAULT_POLL_INTERVAL_SECONDS = 5.0
DEFAULT_RETRY_BASE_SECONDS = 2.0


class EducationalVideoGenerationError(RuntimeError):
    """Raised when an Educational Video media generation or validation fails."""

    def __init__(self, message: str, *, recoverable: bool = True, job_id: Optional[int] = None):
        super().__init__(message)
        self.recoverable = recoverable
        self.job_id = job_id


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def assert_allowed_educational_video_model(model_id: str) -> str:
    """Hard-block Kling and unapproved expensive video models in Educational Video."""
    cleaned = (model_id or "").strip()
    if not cleaned:
        raise ValueError("Educational video model identifier cannot be empty.")
    lowered = cleaned.lower()
    for blocked in BLOCKED_MODEL_SUBSTRINGS:
        if blocked in lowered:
            raise ValueError(
                f"Blocked video model '{cleaned}' for Educational Video (Kling and expensive models are prohibited)."
            )
    return cleaned


def get_educational_fal_models(mode: str = "text_to_video") -> Tuple[str, str]:
    """Return (primary_model, secondary_recovery_model) for Educational Video."""
    if mode == "image_to_video":
        primary = os.environ.get("EDUCATIONAL_FAL_PRIMARY_I2V_MODEL") or EDU_FAL_PRIMARY_I2V_MODEL
        secondary = os.environ.get("EDUCATIONAL_FAL_SECONDARY_I2V_MODEL") or EDU_FAL_SECONDARY_I2V_MODEL
    else:
        primary = os.environ.get("EDUCATIONAL_FAL_PRIMARY_T2V_MODEL") or EDU_FAL_PRIMARY_T2V_MODEL
        secondary = os.environ.get("EDUCATIONAL_FAL_SECONDARY_T2V_MODEL") or EDU_FAL_SECONDARY_T2V_MODEL
    return (
        assert_allowed_educational_video_model(primary),
        assert_allowed_educational_video_model(secondary),
    )


def estimate_educational_fal_cost_usd(model_id: str, duration_seconds: float = 5.0) -> float:
    """Estimate FAL spend in USD for an Educational Video generation."""
    cleaned = assert_allowed_educational_video_model(model_id)
    kind, rate = EDU_FAL_MODEL_PRICING.get(cleaned, ("per_second", 0.025))
    dur = max(1.0, float(duration_seconds or 5.0))
    if kind == "per_video":
        return round(rate, 4)
    return round(rate * dur, 4)


def is_educational_fal_enabled() -> bool:
    """Determine if Educational Video FAL generation should execute."""
    if not (os.environ.get("FAL_KEY") or "").strip():
        return False
    if has_app_context() and current_app.config.get("TESTING"):
        return bool(current_app.config.get("ENABLE_EDU_FAL_IN_TESTS", False))
    return True


# ---------------------------------------------------------------------------
# Strict Two-Category Scene Media Classifier (Images vs Videos)
# ---------------------------------------------------------------------------

_IMAGE_STRONG_KEYWORDS = (
    "equation", "equations", "formula", "formulas", "algebra", "calculus",
    "theorem", "geometry", "graph", "chart", "charts", "bar chart", "pie chart",
    "line graph", "histogram", "diagram", "diagrams", "schematic", "schematics",
    "infographic", "table", "matrix", "timeline", "map", "labeled", "labelled",
    "anatomy chart", "flowchart", "blueprint", "formula card", "slide",
    "static", "definition", "summary board", "comparison chart",
)

_VIDEO_STRONG_KEYWORDS = (
    "demonstrat", "human", "person", "people", "student", "teacher", "instructor",
    "technician", "worker", "farmer", "barber", "artisan", "chef", "nurse",
    "doctor", "scientist", "hands", "walking", "running", "pouring", "mixing",
    "cutting", "assembling", "soldering", "welding", "tightening", "calibrating",
    "operating", "machine", "machinery", "engine", "motor", "rotor", "turbine",
    "pump", "gear", "clipper", "experiment", "process", "reaction", "boiling",
    "flowing", "moving", "motion", "traffic", "river", "ocean", "historical",
    "recreation", "reenactment", "workshop", "factory", "laboratory", "lab",
    "cooking", "planting", "harvesting", "cycling", "spinning", "rotating",
    "real-world", "real world", "live action", "footage",
)


def classify_educational_scene_media(
    scene: Dict[str, Any],
    *,
    explicit_hint: Optional[str] = None,
) -> str:
    """Strictly classify an educational scene as 'image' or 'video'.

    Two categories ONLY:
      - 'image': equations, charts, diagrams, illustrations, static explanations.
      - 'video': human activities, demonstrations, machinery/processes,
                 environmental or historical recreations, essential motion.
    """
    hint = (explicit_hint or scene.get("media_type") or scene.get("media_category") or "").strip().lower()
    title = str(scene.get("title") or "").strip()
    visual = str(scene.get("visual_direction") or scene.get("description") or "").strip()
    callout = str(scene.get("callout") or "").strip()
    vo = str(scene.get("vo_en") or scene.get("vo_pcm") or "").strip()

    visual_corpus = f"{title} {visual} {callout}".lower()
    full_corpus = f"{visual_corpus} {vo}".lower()

    image_hits = sum(1 for kw in _IMAGE_STRONG_KEYWORDS if kw in visual_corpus)
    video_hits = sum(1 for kw in _VIDEO_STRONG_KEYWORDS if kw in visual_corpus)

    # Strong deterministic visual signals take priority over ambiguous hints.
    if image_hits >= 1 and video_hits == 0:
        return "image"
    if video_hits >= 1 and image_hits == 0:
        return "video"

    # Mixed signals: inspect whether static graphic terminology leads visual direction.
    if any(w in visual_corpus for w in ("equation", "formula", "chart", "graph", "diagram", "schematic", "table", "infographic")):
        if not any(w in visual_corpus for w in ("demonstrating", "operating", "technician", "person", "hands", "machinery", "recreation")):
            return "image"

    if video_hits > image_hits:
        return "video"
    if image_hits > video_hits:
        return "image"

    if hint in {"image", "video"}:
        return hint

    # Check broader narration context when visual_direction alone is neutral.
    vo_video_hits = sum(1 for kw in _VIDEO_STRONG_KEYWORDS if kw in full_corpus)
    vo_image_hits = sum(1 for kw in _IMAGE_STRONG_KEYWORDS if kw in full_corpus)
    if vo_video_hits > vo_image_hits:
        return "video"
    return "image"


def build_educational_video_prompt(
    scene: Dict[str, Any],
    *,
    course: str = "",
    lesson: str = "",
) -> str:
    """Build a concise, motion-focused FAL video prompt for a single scene."""
    visual = re.sub(r"\s+", " ", str(scene.get("visual_direction") or scene.get("description") or "")).strip()
    title = re.sub(r"\s+", " ", str(scene.get("title") or "")).strip()
    core = visual or title or lesson or "Educational real-world demonstration"
    context = re.sub(r"\s+", " ", str(lesson or course or "")).strip()[:100]
    prompt = f"{core}."
    if context and context.lower() not in core.lower():
        prompt += f" Context: {context}."
    prompt += " Natural smooth real-world motion, clear educational framing, crisp 16:9 lighting, no on-screen text or watermarks."
    return prompt[:950]


def build_educational_image_prompt(
    scene: Dict[str, Any],
    *,
    course: str = "",
    lesson: str = "",
) -> str:
    """Build a concise prompt for static educational diagrams, equations, or illustrations."""
    visual = re.sub(r"\s+", " ", str(scene.get("visual_direction") or scene.get("description") or "")).strip()
    title = re.sub(r"\s+", " ", str(scene.get("title") or "")).strip()
    core = visual or title or lesson or "Educational diagram"
    context = re.sub(r"\s+", " ", str(lesson or course or "")).strip()[:100]
    prompt = f"{core}."
    if context and context.lower() not in core.lower():
        prompt += f" Topic: {context}."
    prompt += " Wide 16:9 clean educational visual, high contrast, accurate proportions, studio clarity, no garbled text or watermarks."
    return prompt[:950]


def compute_scene_content_hash(
    *,
    prompt: str,
    media_category: str,
    generation_mode: str,
    duration_seconds: float,
    aspect_ratio: str,
    source_image_url: str = "",
) -> str:
    """Stable hash to reuse unchanged scene footage without paying FAL again."""
    raw = json.dumps({
        "prompt": re.sub(r"\s+", " ", (prompt or "").strip()),
        "media_category": media_category,
        "generation_mode": generation_mode,
        "duration_seconds": round(float(duration_seconds or 5.0), 1),
        "aspect_ratio": aspect_ratio or "16:9",
        "source_image_url": (source_image_url or "").strip(),
    }, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# FAL Payload Builders & Status/URL Helpers
# ---------------------------------------------------------------------------

def build_fal_video_arguments(
    model_id: str,
    *,
    prompt: str,
    duration_seconds: int = 5,
    aspect_ratio: str = "16:9",
    image_url: Optional[str] = None,
) -> Dict[str, Any]:
    """Build verified request arguments for supported non-Kling FAL video models."""
    cleaned = assert_allowed_educational_video_model(model_id)
    ar = aspect_ratio if aspect_ratio in ("16:9", "9:16", "1:1") else "16:9"
    dur = max(2, min(15, int(duration_seconds or 5)))

    if cleaned.startswith("minimax/h3-max-turbo/"):
        args: Dict[str, Any] = {
            "prompt": prompt,
            "prompt_expansion_mode": "balanced",
            "duration": dur,
            "aspect_ratio": ar,
            "resolution": "768P",
            "enable_safety_checker": True,
        }
        if image_url:
            args["image_url"] = str(image_url)
        return args

    if cleaned.startswith("fal-ai/wan/v2.2-"):
        args = {
            "prompt": prompt,
            "aspect_ratio": ar,
            "resolution": "720p",
            "video_quality": "high",
        }
        if "a14b" in cleaned:
            args["acceleration"] = "regular"
        if image_url:
            args["image_url"] = str(image_url)
        return args

    if cleaned.startswith("fal-ai/ltx-2.3/"):
        ltx_dur = 10 if dur >= 9 else 6
        args = {
            "prompt": prompt,
            "aspect_ratio": "9:16" if ar == "9:16" else "16:9",
            "resolution": "1080p",
            "duration": ltx_dur,
            "fps": 25,
            "generate_audio": False,
            "enable_safety_checker": True,
        }
        if image_url:
            args["image_url"] = str(image_url)
        return args

    args = {
        "prompt": prompt,
        "aspect_ratio": ar,
        "duration": dur,
    }
    if image_url:
        args["image_url"] = str(image_url)
    return args


def _extract_fal_video_url(result: Any, _depth: int = 0, _seen: Optional[set] = None) -> Optional[str]:
    if result is None or _depth > 6:
        return None
    if _seen is None:
        _seen = set()
    obj_id = id(result)
    if obj_id in _seen:
        return None
    _seen.add(obj_id)

    def _read(obj: Any, key: str) -> Any:
        return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)

    direct_url = _read(result, "url")
    if isinstance(direct_url, str) and direct_url.startswith("https://"):
        return direct_url
    for key in ("video", "data", "output", "result"):
        nested = _read(result, key)
        if nested is not None:
            found = _extract_fal_video_url(nested, _depth=_depth + 1, _seen=_seen)
            if found:
                return found
    return None


def _parse_fal_status(status: Any) -> Tuple[str, Optional[str]]:
    if status is None:
        return "PENDING", None
    error_detail = status.get("error") if isinstance(status, dict) else getattr(status, "error", None)
    if error_detail:
        return "FAILED", str(error_detail)
    raw_state = status.get("status") if isinstance(status, dict) else getattr(status, "status", None)
    if raw_state is None:
        raw_state = status if isinstance(status, str) else type(status).__name__
    state_upper = str(raw_state).upper()
    if "EXPIRED" in state_upper:
        return "EXPIRED", None
    if "FAILED" in state_upper or "ERROR" in state_upper or "CANCEL" in state_upper:
        return "FAILED", None
    if "COMPLETED" in state_upper:
        return "COMPLETED", None
    return "PENDING", None


# ---------------------------------------------------------------------------
# FFprobe / FFmpeg Video Validation & Browser Playback Compatibility
# ---------------------------------------------------------------------------

def _probe_video_metadata(local_path: str, ffmpeg_exe: str) -> Dict[str, Any]:
    """Inspect stream codec, resolution, fps, pix_fmt, and duration via ffprobe or ffmpeg."""
    ffprobe_exe = shutil.which("ffprobe")
    if ffprobe_exe:
        proc = subprocess.run(
            [
                ffprobe_exe,
                "-v", "quiet",
                "-print_format", "json",
                "-show_format",
                "-show_streams",
                local_path,
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode == 0 and proc.stdout:
            try:
                data = json.loads(proc.stdout)
                streams = data.get("streams") or []
                v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
                if not v_stream:
                    return {"has_video_stream": False}
                fps_raw = str(v_stream.get("avg_frame_rate") or v_stream.get("r_frame_rate") or "0/1")
                fps = 0.0
                if "/" in fps_raw:
                    num, den = fps_raw.split("/", 1)
                    if float(den or 0) > 0:
                        fps = float(num) / float(den)
                else:
                    fps = float(fps_raw or 0)
                fmt = data.get("format") or {}
                dur = float(v_stream.get("duration") or fmt.get("duration") or 0.0)
                return {
                    "has_video_stream": True,
                    "codec": str(v_stream.get("codec_name") or "").lower(),
                    "pix_fmt": str(v_stream.get("pix_fmt") or "").lower(),
                    "width": int(v_stream.get("width") or 0),
                    "height": int(v_stream.get("height") or 0),
                    "fps": round(fps, 2),
                    "duration": round(dur, 3),
                    "probe_tool": "ffprobe",
                }
            except Exception:
                pass

    # Fallback: parse `ffmpeg -i` (always available via imageio_ffmpeg)
    proc = subprocess.run(
        [ffmpeg_exe, "-i", local_path],
        capture_output=True,
        text=True,
        timeout=30,
    )
    stderr = proc.stderr or ""
    dur_m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", stderr)
    duration = 0.0
    if dur_m:
        duration = int(dur_m.group(1)) * 3600 + int(dur_m.group(2)) * 60 + float(dur_m.group(3))

    vid_m = re.search(
        r"Stream\s+#\d+:\d+[^:]*:\s*Video:\s*([a-zA-Z0-9_]+).*?,\s*([a-zA-Z0-9_]+)(?:\([^)]*\))?,\s*(\d+)x(\d+)",
        stderr,
    )
    if not vid_m:
        return {"has_video_stream": False, "duration": round(duration, 3), "probe_tool": "ffmpeg"}

    fps_m = re.search(r"(\d+(?:\.\d+)?)\s*fps", stderr)
    fps = float(fps_m.group(1)) if fps_m else 0.0
    return {
        "has_video_stream": True,
        "codec": vid_m.group(1).lower(),
        "pix_fmt": vid_m.group(2).lower(),
        "width": int(vid_m.group(3)),
        "height": int(vid_m.group(4)),
        "fps": round(fps, 2),
        "duration": round(duration, 3),
        "probe_tool": "ffmpeg",
    }


def _verify_video_decodable(local_path: str, ffmpeg_exe: str) -> Tuple[bool, str]:
    """Decode the entire video stream to verify there are no corrupt frames."""
    proc = subprocess.run(
        [ffmpeg_exe, "-v", "error", "-i", local_path, "-map", "0:v:0", "-f", "null", "-"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    stderr = (proc.stderr or "").strip()
    if proc.returncode != 0:
        return False, stderr[-500:] or f"FFmpeg decode exited with code {proc.returncode}"
    return True, ""


def _measure_video_motion(local_path: str, duration: float, ffmpeg_exe: str) -> Tuple[float, float]:
    """Sample frames across the clip and measure inter-frame pixel motion.

    Returns (max_mean_abs_diff, max_changed_pixel_ratio).
    A frozen / static image encoded as a video produces near-zero diffs (~0.0).
    """
    sample_w, sample_h = 160, 90
    frame_bytes = sample_w * sample_h * 3
    dur = max(1.0, float(duration or 2.0))
    timestamps = [
        round(max(0.05, dur * ratio), 3)
        for ratio in (0.10, 0.35, 0.65, 0.90)
    ]

    frames: List[bytes] = []
    for ts in timestamps:
        proc = subprocess.run(
            [
                ffmpeg_exe,
                "-v", "error",
                "-ss", str(ts),
                "-i", local_path,
                "-frames:v", "1",
                "-f", "rawvideo",
                "-pix_fmt", "rgb24",
                "-s", f"{sample_w}x{sample_h}",
                "pipe:1",
            ],
            capture_output=True,
            timeout=30,
        )
        if proc.returncode == 0 and len(proc.stdout) >= frame_bytes:
            frames.append(proc.stdout[:frame_bytes])

    if len(frames) < 2:
        # Fallback: grab first N frames sequentially
        proc = subprocess.run(
            [
                ffmpeg_exe,
                "-v", "error",
                "-i", local_path,
                "-vf", f"fps=2,scale={sample_w}:{sample_h}",
                "-frames:v", "4",
                "-f", "rawvideo",
                "-pix_fmt", "rgb24",
                "pipe:1",
            ],
            capture_output=True,
            timeout=30,
        )
        buf = proc.stdout or b""
        frames = [buf[i:i + frame_bytes] for i in range(0, len(buf) - frame_bytes + 1, frame_bytes)]

    if len(frames) < 2:
        return 0.0, 0.0

    max_mad = 0.0
    max_changed_ratio = 0.0
    pixel_count = sample_w * sample_h
    for idx in range(len(frames) - 1):
        a = frames[idx]
        b = frames[idx + 1]
        total_diff = 0
        changed_pixels = 0
        for p in range(0, frame_bytes, 3):
            d = abs(a[p] - b[p]) + abs(a[p + 1] - b[p + 1]) + abs(a[p + 2] - b[p + 2])
            total_diff += d
            if d > 18:  # > ~6 per RGB channel
                changed_pixels += 1
        mad = total_diff / float(frame_bytes)
        ratio = changed_pixels / float(pixel_count)
        if mad > max_mad:
            max_mad = mad
        if ratio > max_changed_ratio:
            max_changed_ratio = ratio
    return round(max_mad, 3), round(max_changed_ratio, 4)


def _ensure_browser_compatible_mp4(local_path: str, meta: Dict[str, Any], ffmpeg_exe: str) -> str:
    """Transcode non-H.264 or incompatible pixel formats to H.264 yuv420p +faststart."""
    codec = (meta.get("codec") or "").lower()
    pix_fmt = (meta.get("pix_fmt") or "").lower()
    if codec == "h264" and pix_fmt in {"yuv420p", "yuvj420p"}:
        return local_path

    fd, normalized_path = tempfile.mkstemp(prefix="afrigen_edu_compat_", suffix=".mp4")
    os.close(fd)
    cmd = [
        ffmpeg_exe, "-y",
        "-i", local_path,
        "-map", "0:v:0", "-an",
        "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p",
        "-c:v", "libx264", "-profile:v", "high", "-level:v", "4.1",
        "-preset", "fast", "-crf", "22",
        "-movflags", "+faststart",
        "-threads", "1",
        normalized_path,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=240)
    if proc.returncode != 0 or not os.path.isfile(normalized_path) or os.path.getsize(normalized_path) < 10_000:
        if os.path.exists(normalized_path):
            try:
                os.remove(normalized_path)
            except OSError:
                pass
        raise EducationalVideoGenerationError(
            f"Could not normalize video for browser playback: {(proc.stderr or '')[-400:]}"
        )
    return normalized_path


def validate_educational_video_file(
    local_path: str,
    *,
    min_bytes: int = 10_000,
    min_width: int = 320,
    min_height: int = 240,
    min_duration: float = 1.5,
    min_fps: float = 12.0,
    require_motion: bool = True,
    normalize_browser_compat: bool = True,
) -> Dict[str, Any]:
    """Thoroughly validate a generated or downloaded video file before acceptance."""
    if not local_path or not os.path.isfile(local_path):
        raise EducationalVideoGenerationError("Video validation failed: file does not exist.")
    file_size = os.path.getsize(local_path)
    if file_size < min_bytes:
        raise EducationalVideoGenerationError(
            f"Video validation failed: file size {file_size} bytes is below minimum {min_bytes} bytes."
        )

    import imageio_ffmpeg
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    meta = _probe_video_metadata(local_path, ffmpeg_exe)
    if not meta.get("has_video_stream"):
        raise EducationalVideoGenerationError("Video validation failed: no video stream found.")

    codec = (meta.get("codec") or "").lower()
    if codec not in {"h264", "hevc", "h265", "vp8", "vp9", "av1", "mpeg4"}:
        raise EducationalVideoGenerationError(f"Video validation failed: unsupported codec '{codec}'.")

    width = int(meta.get("width") or 0)
    height = int(meta.get("height") or 0)
    if width < min_width or height < min_height:
        raise EducationalVideoGenerationError(
            f"Video validation failed: resolution {width}x{height} is below minimum {min_width}x{min_height}."
        )

    duration = float(meta.get("duration") or 0.0)
    if duration < min_duration:
        raise EducationalVideoGenerationError(
            f"Video validation failed: duration {duration:.2f}s is below minimum {min_duration:.2f}s."
        )

    fps = float(meta.get("fps") or 0.0)
    if fps < min_fps:
        raise EducationalVideoGenerationError(
            f"Video validation failed: frame rate {fps:.2f} fps is below minimum {min_fps:.2f} fps."
        )

    decodable, decode_err = _verify_video_decodable(local_path, ffmpeg_exe)
    if not decodable:
        raise EducationalVideoGenerationError(
            f"Video validation failed: stream decode error ({decode_err})."
        )

    max_mad, max_changed_ratio = _measure_video_motion(local_path, duration, ffmpeg_exe)
    if require_motion and (max_mad < 0.8 or max_changed_ratio < 0.005):
        raise EducationalVideoGenerationError(
            "Video validation failed: clip contains no real motion (static image disguised as video)."
        )

    validated_path = local_path
    if normalize_browser_compat:
        compat_path = _ensure_browser_compatible_mp4(local_path, meta, ffmpeg_exe)
        if compat_path != local_path:
            validated_path = compat_path
            meta = _probe_video_metadata(validated_path, ffmpeg_exe)
            file_size = os.path.getsize(validated_path)

    return {
        "valid": True,
        "path": validated_path,
        "file_size_bytes": file_size,
        "codec": meta.get("codec"),
        "pix_fmt": meta.get("pix_fmt"),
        "width": meta.get("width"),
        "height": meta.get("height"),
        "duration_seconds": meta.get("duration"),
        "fps": meta.get("fps"),
        "motion_mad": max_mad,
        "motion_changed_ratio": max_changed_ratio,
        "browser_compatible": (meta.get("codec") == "h264" and meta.get("pix_fmt") in {"yuv420p", "yuvj420p"}),
        "probe_tool": meta.get("probe_tool"),
    }


def upload_and_verify_educational_video(
    local_path: str,
    *,
    object_prefix: str = "instructional-videos/scenes",
    verify_http_range: bool = True,
) -> Dict[str, Any]:
    """Upload a validated MP4 to Supabase Storage with video/mp4 MIME and verify playback."""
    supabase_url = (os.environ.get("SUPABASE_URL") or "").strip().rstrip("/")
    service_key = (os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
    bucket = (os.environ.get("SUPABASE_STORAGE_BUCKET") or "generated-media").strip()

    if not supabase_url or not service_key or not bucket:
        raise EducationalVideoGenerationError(
            "Supabase Storage configuration (SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY, SUPABASE_STORAGE_BUCKET) is required.",
            recoverable=True,
        )

    filename = f"edu_scene_{uuid.uuid4().hex}.mp4"
    object_path = f"{object_prefix.strip('/')}/{filename}"
    endpoint = f"{supabase_url}/storage/v1/object/{bucket}/{object_path}"
    with open(local_path, "rb") as media_file:
        resp = requests.post(
            endpoint,
            data=media_file,
            headers={
                "apikey": service_key,
                "Authorization": f"Bearer {service_key}",
                "Content-Type": "video/mp4",
                "Cache-Control": "31536000",
                "x-upsert": "true",
            },
            timeout=(30, 300),
        )
    resp.raise_for_status()
    public_url = f"{supabase_url}/storage/v1/object/public/{bucket}/{object_path}"

    playback_info: Dict[str, Any] = {
        "storage_url": public_url,
        "content_type": "video/mp4",
        "range_supported": None,
    }
    if verify_http_range and not (has_app_context() and current_app.config.get("TESTING")):
        try:
            range_resp = requests.get(
                public_url,
                headers={"Range": "bytes=0-1023"},
                timeout=(15, 30),
                stream=True,
            )
            try:
                ct = (range_resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                accept_ranges = (range_resp.headers.get("Accept-Ranges") or "").lower()
                content_range = range_resp.headers.get("Content-Range") or ""
                if range_resp.status_code not in (200, 206):
                    raise EducationalVideoGenerationError(
                        f"Supabase video delivery returned HTTP {range_resp.status_code}."
                    )
                if not ct.startswith("video/"):
                    raise EducationalVideoGenerationError(
                        f"Supabase video MIME mismatch: expected video/*, got '{ct}'."
                    )
                playback_info["content_type"] = ct
                playback_info["range_supported"] = (
                    range_resp.status_code == 206 or "bytes" in accept_ranges or bool(content_range)
                )
            finally:
                range_resp.close()
        except EducationalVideoGenerationError:
            raise
        except Exception as exc:
            raise EducationalVideoGenerationError(
                f"Could not verify Supabase video playback: {exc}"
            ) from exc

    return playback_info


# ---------------------------------------------------------------------------
# Persistent FAL Job Orchestration, Retries & Secondary Recovery
# ---------------------------------------------------------------------------

def _download_remote_video(url: str, destination: str) -> str:
    resp = requests.get(url, timeout=(20, 240), stream=True)
    resp.raise_for_status()
    total = 0
    with open(destination, "wb") as handle:
        for chunk in resp.iter_content(chunk_size=1024 * 1024):
            if not chunk:
                continue
            total += len(chunk)
            if total > MAX_DOWNLOAD_BYTES:
                raise EducationalVideoGenerationError("Downloaded FAL video exceeded 250 MB limit.")
            handle.write(chunk)
    if total < 10_000:
        raise EducationalVideoGenerationError("Downloaded FAL video is empty or truncated.")
    return destination


def _poll_existing_fal_job(
    model_id: str,
    provider_job_id: str,
    *,
    poll_timeout_seconds: float,
    poll_interval_seconds: float,
) -> Tuple[str, Optional[str], Optional[str]]:
    """Poll an already-submitted FAL request ID without resubmitting.

    Returns (outcome, video_url, error_detail) where outcome is:
      'COMPLETED' | 'FAILED' | 'EXPIRED' | 'TIMEOUT'
    """
    assert_allowed_educational_video_model(model_id)
    deadline = time.monotonic() + max(1.0, float(poll_timeout_seconds))
    while True:
        status = fal_client.status(model_id, provider_job_id)
        state, status_error = _parse_fal_status(status)
        if state == "COMPLETED":
            result = fal_client.result(model_id, provider_job_id)
            video_url = _extract_fal_video_url(result)
            if not video_url:
                return "FAILED", None, "FAL completed without returning a video URL."
            return "COMPLETED", video_url, None
        if state in ("FAILED", "EXPIRED"):
            return state, None, status_error or f"FAL job {state.lower()}"
        if time.monotonic() >= deadline:
            return "TIMEOUT", None, "FAL polling window elapsed; provider job remains active."
        time.sleep(max(0.05, float(poll_interval_seconds)))


def _is_definitive_non_retryable_error(error_str: str) -> bool:
    if re.search(r"(?:HTTP\s*)?(?:400|401|402|403|422)\b", error_str or "", re.IGNORECASE):
        return True
    lowered = (error_str or "").lower()
    return any(tok in lowered for tok in ("exhausted balance", "invalid api key", "unauthorized"))


def _is_rate_limit_or_transient_error(error_str: str) -> bool:
    if re.search(r"(?:HTTP\s*)?(?:429|500|502|503|504)\b", error_str or "", re.IGNORECASE):
        return True
    lowered = (error_str or "").lower()
    return any(
        tok in lowered
        for tok in ("rate limit", "too many requests", "timeout", "timed out", "connection", "temporarily unavailable")
    )


def _finalize_fal_video_result(
    job: EduMediaGenerationJob,
    video_url: str,
    *,
    model_used: str,
    persist_to_supabase: bool = True,
) -> Dict[str, Any]:
    """Download, validate, upload to Supabase, and mark persistent job completed."""
    temp_dir = tempfile.mkdtemp(prefix="afrigen_edu_val_")
    raw_path = os.path.join(temp_dir, "fal_raw.mp4")
    validated_path = None
    try:
        _download_remote_video(video_url, raw_path)
        validation = validate_educational_video_file(raw_path, require_motion=True, normalize_browser_compat=True)
        validated_path = validation["path"]

        playback = {"storage_url": video_url, "content_type": "video/mp4", "range_supported": None}
        if persist_to_supabase and os.environ.get("SUPABASE_URL") and os.environ.get("SUPABASE_SERVICE_ROLE_KEY"):
            playback = upload_and_verify_educational_video(validated_path)

        est_cost = estimate_educational_fal_cost_usd(
            model_used, float(validation.get("duration_seconds") or job.duration_seconds or 5.0)
        )
        validation_summary = {
            k: v for k, v in validation.items() if k != "path"
        }
        validation_summary.update({
            "content_type": playback.get("content_type"),
            "range_supported": playback.get("range_supported"),
        })

        job.provider_video_url = video_url
        job.storage_url = playback["storage_url"]
        job.model_id = model_used
        job.status = "completed"
        job.error_message = None
        job.next_retry_at = None
        job.estimated_cost_usd = est_cost
        job.validation_json = json.dumps(validation_summary)
        job.completed_at = _utcnow()
        job.updated_at = _utcnow()
        db.session.commit()

        record_educational_ai_usage(
            task_type="video_generation",
            provider="fal_ai",
            model_id=model_used,
            estimated_cost_usd=est_cost,
            status="success",
            user_id=job.user_id,
            project_id=job.project_id,
            scene_id=job.scene_id,
            metadata={"duration": validation.get("duration_seconds"), "job_id": job.id},
        )
        return {
            "success": True,
            "job_id": job.id,
            "provider_job_id": job.provider_job_id,
            "model_id": model_used,
            "video_url": job.storage_url,
            "provider_video_url": video_url,
            "validation": validation_summary,
            "estimated_cost_usd": est_cost,
            "reused": False,
        }
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def generate_educational_video_persistent(
    *,
    user_id: int,
    prompt: str,
    idempotency_key: str,
    scene_number: int = 1,
    project_id: Optional[int] = None,
    scene_id: Optional[int] = None,
    user_content_id: Optional[int] = None,
    edu_production_job_id: Optional[int] = None,
    duration_seconds: int = 5,
    aspect_ratio: str = "16:9",
    source_image_url: Optional[str] = None,
    credit_cost: int = 0,
    credit_charged: bool = False,
    reuse_unchanged: bool = True,
    max_attempts: Optional[int] = None,
    poll_timeout_seconds: float = DEFAULT_POLL_TIMEOUT_SECONDS,
    poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
    retry_base_seconds: float = DEFAULT_RETRY_BASE_SECONDS,
    persist_to_supabase: bool = True,
) -> Dict[str, Any]:
    """Submit, poll, validate, and persist one Educational Video scene clip via FAL.ai.

    Guarantees:
    - Never calls Kling.
    - Reuses valid unchanged completed assets when content_hash matches.
    - Never submits duplicate requests when idempotency_key or provider_job_id exists.
    - Retries transient failures/429s with exponential backoff up to max_attempts.
    - Falls back only to the secondary affordable non-Kling model if primary fails.
    - Leaves failed/timed-out accepted jobs in 'pending_recovery' for worker recovery.
    """
    generation_mode = "image_to_video" if source_image_url else "text_to_video"
    primary_model, secondary_model = get_educational_fal_models(generation_mode)
    clean_prompt = re.sub(r"\s+", " ", str(prompt or "")).strip()[:950]
    if not clean_prompt:
        raise EducationalVideoGenerationError("Scene video prompt cannot be empty.", recoverable=False)

    content_hash = compute_scene_content_hash(
        prompt=clean_prompt,
        media_category="video",
        generation_mode=generation_mode,
        duration_seconds=float(duration_seconds or 5),
        aspect_ratio=aspect_ratio,
        source_image_url=source_image_url or "",
    )

    # 1. Check idempotency key first (exact job replay / worker restart)
    job = EduMediaGenerationJob.query.filter_by(idempotency_key=idempotency_key).first()
    if job and job.status == "completed" and job.storage_url:
        return {
            "success": True,
            "job_id": job.id,
            "provider_job_id": job.provider_job_id,
            "model_id": job.model_id,
            "video_url": job.storage_url,
            "validation": json.loads(job.validation_json or "{}"),
            "estimated_cost_usd": float(job.estimated_cost_usd or 0.0),
            "reused": True,
        }

    # 2. Check unchanged scene content_hash reuse (prevents regenerating unchanged scenes)
    if not job and reuse_unchanged:
        reusable = (
            EduMediaGenerationJob.query.filter_by(
                user_id=user_id,
                content_hash=content_hash,
                media_category="video",
                status="completed",
            )
            .filter(EduMediaGenerationJob.storage_url.isnot(None))
            .order_by(EduMediaGenerationJob.completed_at.desc())
            .first()
        )
        if reusable and reusable.storage_url:
            return {
                "success": True,
                "job_id": reusable.id,
                "provider_job_id": reusable.provider_job_id,
                "model_id": reusable.model_id,
                "video_url": reusable.storage_url,
                "validation": json.loads(reusable.validation_json or "{}"),
                "estimated_cost_usd": 0.0,
                "reused": True,
            }

    attempts_limit = max(1, int(max_attempts or os.environ.get("EDU_FAL_MAX_ATTEMPTS") or DEFAULT_MAX_ATTEMPTS))
    if not job:
        job = EduMediaGenerationJob(
            project_id=project_id,
            scene_id=scene_id,
            user_content_id=user_content_id,
            edu_production_job_id=edu_production_job_id,
            user_id=user_id,
            scene_number=int(scene_number or 1),
            media_category="video",
            generation_mode=generation_mode,
            idempotency_key=idempotency_key,
            content_hash=content_hash,
            provider="fal_ai",
            model_id=primary_model,
            fallback_model_id=secondary_model,
            status="pending",
            attempt_count=0,
            max_attempts=attempts_limit,
            prompt=clean_prompt,
            source_image_url=source_image_url,
            duration_seconds=float(duration_seconds or 5),
            aspect_ratio=aspect_ratio or "16:9",
            credit_cost=int(credit_cost or 0),
            credit_charged=bool(credit_charged),
            credit_refunded=False,
        )
        db.session.add(job)
        db.session.commit()

    # 3. If an accepted provider_job_id already exists, ALWAYS reconcile its status first.
    if job.provider_job_id:
        active_model = assert_allowed_educational_video_model(job.model_id or primary_model)
        outcome, video_url, detail = _poll_existing_fal_job(
            active_model,
            job.provider_job_id,
            poll_timeout_seconds=poll_timeout_seconds,
            poll_interval_seconds=poll_interval_seconds,
        )
        if outcome == "COMPLETED" and video_url:
            try:
                return _finalize_fal_video_result(
                    job, video_url, model_used=active_model, persist_to_supabase=persist_to_supabase
                )
            except Exception as val_exc:
                # Validation failure of returned media: allow fresh generation attempt if budget remains
                job.error_message = redact_secrets(str(val_exc))[:1500]
                job.provider_job_id = None
                job.status = "pending_recovery"
                db.session.commit()
        elif outcome == "TIMEOUT":
            job.status = "processing"
            job.error_message = detail
            job.next_retry_at = _utcnow() + timedelta(seconds=30)
            db.session.commit()
            raise EducationalVideoGenerationError(detail or "FAL job still processing", recoverable=True, job_id=job.id)
        else:
            # Provider reported FAILED or EXPIRED for the old request_id: safe to retry cleanly
            job.error_message = redact_secrets(detail or f"Previous FAL job {outcome}")[:1500]
            job.provider_job_id = None
            job.status = "pending_recovery"
            db.session.commit()

    # 4. Attempt primary model, then secondary affordable non-Kling recovery model
    models_to_try = [primary_model]
    if secondary_model and secondary_model != primary_model:
        models_to_try.append(secondary_model)

    last_error = job.error_message or "Video generation failed."
    for model_idx, model_id in enumerate(models_to_try):
        assert_allowed_educational_video_model(model_id)
        args = build_fal_video_arguments(
            model_id,
            prompt=clean_prompt,
            duration_seconds=int(duration_seconds or 5),
            aspect_ratio=aspect_ratio,
            image_url=source_image_url,
        )

        # Respect remaining total attempts across primary + secondary
        while int(job.attempt_count or 0) < int(job.max_attempts or attempts_limit):
            # Reserve primary's last attempt slot for secondary fallback when multiple models exist
            if model_idx == 0 and len(models_to_try) > 1 and int(job.attempt_count or 0) >= max(1, int(job.max_attempts or attempts_limit) - 1):
                break

            job.attempt_count = int(job.attempt_count or 0) + 1
            job.model_id = model_id
            job.status = "submitted"
            job.updated_at = _utcnow()
            db.session.commit()

            request_id = None
            try:
                handler = fal_client.submit(model_id, arguments=args)
                request_id = (
                    handler.get("request_id")
                    if isinstance(handler, dict)
                    else getattr(handler, "request_id", None)
                )
                if not request_id:
                    raise RuntimeError("FAL accepted submission without returning request_id.")

                job.provider_job_id = str(request_id)
                job.status = "processing"
                job.submitted_at = _utcnow()
                job.updated_at = _utcnow()
                db.session.commit()

                outcome, video_url, detail = _poll_existing_fal_job(
                    model_id,
                    str(request_id),
                    poll_timeout_seconds=poll_timeout_seconds,
                    poll_interval_seconds=poll_interval_seconds,
                )
                if outcome == "COMPLETED" and video_url:
                    return _finalize_fal_video_result(
                        job, video_url, model_used=model_id, persist_to_supabase=persist_to_supabase
                    )
                if outcome == "TIMEOUT":
                    # Never resubmit an active timed-out job; preserve provider_job_id for worker recovery!
                    job.status = "pending_recovery"
                    job.error_message = detail
                    job.next_retry_at = _utcnow() + timedelta(seconds=30)
                    db.session.commit()
                    raise EducationalVideoGenerationError(detail or "FAL render timed out", recoverable=True, job_id=job.id)

                last_error = detail or f"FAL returned {outcome}"
                job.provider_job_id = None
                job.error_message = redact_secrets(last_error)[:1500]
                job.status = "pending_recovery"
                db.session.commit()
            except EducationalVideoGenerationError as gen_exc:
                # If job has active provider_job_id (timeout), propagate recoverable pause without resubmitting
                if job.provider_job_id:
                    raise
                last_error = str(gen_exc)
                job.error_message = redact_secrets(last_error)[:1500]
                job.status = "pending_recovery"
                db.session.commit()
            except Exception as exc:
                err_text = redact_secrets(str(exc))
                last_error = err_text
                job.error_message = err_text[:1500]
                if job.provider_job_id:
                    # Accepted by provider before polling failure -> keep provider_job_id!
                    job.status = "pending_recovery"
                    job.next_retry_at = _utcnow() + timedelta(seconds=30)
                    db.session.commit()
                    raise EducationalVideoGenerationError(err_text, recoverable=True, job_id=job.id) from exc

                if _is_definitive_non_retryable_error(err_text):
                    # Definitive model/auth/validation rejection before acceptance: switch to secondary or fail
                    job.status = "pending_recovery"
                    db.session.commit()
                    break

                job.status = "pending_recovery"
                db.session.commit()

            if int(job.attempt_count or 0) < int(job.max_attempts or attempts_limit):
                delay = min(30.0, float(retry_base_seconds) * (2 ** max(0, int(job.attempt_count) - 1)))
                if _is_rate_limit_or_transient_error(last_error):
                    delay = max(delay, float(retry_base_seconds) * 2)
                if retry_base_seconds > 0:
                    time.sleep(delay)

    # Exhausted configured attempts across primary & secondary
    job.status = "failed" if int(job.attempt_count or 0) >= int(job.max_attempts or attempts_limit) else "pending_recovery"
    job.error_message = redact_secrets(last_error)[:1500]
    job.updated_at = _utcnow()
    db.session.commit()

    record_educational_ai_usage(
        task_type="video_generation",
        provider="fal_ai",
        model_id=job.model_id or primary_model,
        estimated_cost_usd=0.0,
        status=job.status,
        user_id=job.user_id,
        project_id=job.project_id,
        scene_id=job.scene_id,
        metadata={"error": job.error_message[:300], "job_id": job.id},
    )
    raise EducationalVideoGenerationError(
        f"Educational video generation failed for scene {job.scene_number}: {last_error}",
        recoverable=(job.status == "pending_recovery"),
        job_id=job.id,
    )


def recover_pending_educational_media_jobs(limit: int = 10) -> int:
    """Reconcile abandoned or pending_recovery Educational Video FAL jobs after worker restarts."""
    now = _utcnow()
    stale_cutoff = now - timedelta(minutes=10)
    candidates = (
        EduMediaGenerationJob.query
        .filter(
            EduMediaGenerationJob.media_category == "video",
            (
                (EduMediaGenerationJob.status == "pending_recovery")
                | (
                    EduMediaGenerationJob.status.in_(("submitted", "processing"))
                    & (EduMediaGenerationJob.updated_at <= stale_cutoff)
                )
            ),
        )
        .order_by(EduMediaGenerationJob.created_at.asc())
        .limit(limit)
        .all()
    )
    recovered_count = 0
    for job in candidates:
        if job.next_retry_at:
            nra = job.next_retry_at
            if nra.tzinfo is None:
                nra = nra.replace(tzinfo=timezone.utc)
            if nra > now:
                continue
        if not job.provider_job_id and int(job.attempt_count or 0) >= int(job.max_attempts or DEFAULT_MAX_ATTEMPTS):
            job.status = "failed"
            db.session.commit()
            continue

        try:
            res = generate_educational_video_persistent(
                user_id=job.user_id,
                prompt=job.prompt or "",
                idempotency_key=job.idempotency_key,
                scene_number=job.scene_number,
                project_id=job.project_id,
                scene_id=job.scene_id,
                user_content_id=job.user_content_id,
                edu_production_job_id=job.edu_production_job_id,
                duration_seconds=int(job.duration_seconds or 5),
                aspect_ratio=job.aspect_ratio or "16:9",
                source_image_url=job.source_image_url,
                credit_cost=job.credit_cost,
                credit_charged=job.credit_charged,
                reuse_unchanged=False,
                poll_timeout_seconds=60.0,
                poll_interval_seconds=2.0,
            )
            if res.get("success") and res.get("video_url"):
                _attach_recovered_asset_to_scene_and_job(job, res["video_url"])
                recovered_count += 1
        except EducationalVideoGenerationError:
            logger.warning("Recovery pass did not complete EduMediaGenerationJob %s", job.id, exc_info=True)
        except Exception:
            db.session.rollback()
            logger.exception("Unexpected error recovering EduMediaGenerationJob %s", job.id)
    return recovered_count


def _attach_recovered_asset_to_scene_and_job(job: EduMediaGenerationJob, storage_url: str) -> None:
    """Sync a recovered scene video back onto EduScene / EduSceneAsset / UserContent metadata."""
    from models import EduScene, UserContent

    if job.scene_id and job.project_id:
        scene = db.session.get(EduScene, job.scene_id)
        if scene:
            existing = EduSceneAsset.query.filter_by(
                project_id=job.project_id,
                scene_id=job.scene_id,
                url=storage_url,
            ).first()
            if not existing:
                existing = EduSceneAsset(
                    project_id=job.project_id,
                    scene_id=job.scene_id,
                    user_id=job.user_id,
                    asset_kind="video",
                    source_type="ai_video",
                    url=storage_url,
                    thumbnail_url="",
                    provider=job.model_id or "fal_ai",
                    title=(job.prompt or f"Scene {job.scene_number} Video")[:250],
                    duration_seconds=job.duration_seconds,
                    credit_cost=0,
                    is_ai_generated=True,
                )
                db.session.add(existing)
                db.session.flush()
            scene.active_asset_id = existing.id
            scene.asset_status = "ready"

    if job.user_content_id:
        uc = db.session.get(UserContent, job.user_content_id)
        if uc:
            try:
                meta = json.loads(uc.content_metadata or "{}")
            except (TypeError, ValueError):
                meta = {}
            saved = meta.get("scene_assets") or {}
            saved[str(job.scene_number)] = {
                "url": storage_url,
                "kind": "video",
                "source": "fal_ai",
                "model_id": job.model_id,
                "media_job_id": job.id,
                "provider_job_id": job.provider_job_id,
            }
            meta["scene_assets"] = saved
            uc.content_metadata = json.dumps(meta)
    db.session.commit()
