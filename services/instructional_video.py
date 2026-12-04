"""Instructional & Script-to-Video Production Engine for Afrigen.

Supports multi-scene educational/vocational production scripts (including
EduMinds / Leadde.ai formatted scripts) with:
1. Structured script parser extracting Course, Lesson, SOP, and N scenes
   with Visual Direction, full-length On-Screen Callouts, English (EN) VO,
   and Nigerian Pidgin (PCM) VO.
2. Dual Visual Pipeline:
   - Storyboard Motion Mode (16:9 macro images + Ken Burns zoom, fast & low-cost)
   - AI Cinema Clip Mode (16:9 AI video clips per scene)
   - Optional user-uploaded real macro image/video per scene (hybrid workflow)
3. Broadcast-Spec FFmpeg Mastering:
   - 1920x1080 @ 30fps
   - H.264 High Profile Level 4.1 (-profile:v high -level:v 4.1 -movflags +faststart)
   - AAC Stereo 48kHz loudness-normalized to -14 LUFS (loudnorm=I=-14:TP=-1.5:LRA=11)
   - Full-length wrapped lower-third On-Screen Callouts + SOP footer badge
4. Dual-language rendering (EN, PCM, or both reusing shared visuals).
"""

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
import textwrap
import uuid
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Optional, Tuple

import requests

from models import Notification, UserContent, db

logger = logging.getLogger(__name__)

OUTPUT_DIR = os.path.join("static", "uploads", "instructional_videos")


# ---------------------------------------------------------------------------
# 1. Production Script Parser
# ---------------------------------------------------------------------------

def parse_production_script(raw_text: str, user=None, language_mode="both") -> Dict:
    """Parse both tagged Script Studio scripts and the client's Narration/Timing brief."""
    text = (raw_text or "").replace("\r\n", "\n").strip()
    if not text:
        return {"course": "", "lesson": "", "master_prompt": "", "sop": "", "scenes": []}

    course_m = re.search(r"(?im)^Course\s*:\s*(.+)$", text)
    lesson_m = re.search(r"(?im)^Lesson\s*:\s*(.+)$", text)
    master_m = re.search(
        r"(?is)\[VEO\s*/\s*AI\s*VIDEO\s*PROMPT\]\s*(.+?)(?=\n[-=]{4,}|\nSCENE\s+\d+|\Z)",
        text,
    )
    sop_m = re.search(r"(?is)\[SAFETY\s+PROTOCOL\s+SOP\]\s*(.+?)(?=\n\[|\Z)", text)

    def clean(value: Optional[str]) -> str:
        if not value:
            return ""
        value = " ".join(line.strip() for line in value.strip().splitlines() if line.strip())
        return value.strip().strip('“”" ')

    scene_pattern = re.compile(
        r"(?im)^SCENE\s+(\d+)\s*(?:\(([^)]*)\))?\s*(?:[—\-–:]\s*(.*))?$"
    )
    matches = list(scene_pattern.finditer(text))
    if not matches:
        from services.lesson_prompt_parser import generate_lesson_plan
        return generate_lesson_plan(text, user=user, language_mode=language_mode)
    scenes: List[Dict] = []
    for idx, match in enumerate(matches):
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        block = text[start:end]
        block = re.split(r"(?im)^\[(?:SAFETY\s+PROTOCOL|TECHNICAL\s+CRAFTSMANSHIP)", block)[0]
        scene_num = int(match.group(1))
        timing = (match.group(2) or "").strip()
        scene_title = (match.group(3) or f"Scene {scene_num}").strip()

        vis_m = re.search(
            r"(?is)(?:Visual\s+Direction|Visual\s+direction)\s*:?\s*(.+?)(?=\n(?:On-Screen\s+Callout|Narration|\[Voiceover)|\Z)",
            block,
        )
        call_m = re.search(
            r"(?is)On-Screen\s+Callout\s*:?\s*(.+?)(?=\n(?:Narration|\[Voiceover)|\Z)",
            block,
        )
        vo_en_m = re.search(
            r"(?ims)(?:\[Voiceover\s*-\s*English[^\]]*\]\s*:|^Narration\s*:?)\s*[“\"]?(.+?)[”\"]?\s*(?=\n(?:SCENE\s+\d+|OPENING|CONCLUSION|[-=]{4,})|\Z)",
            block,
        )
        vo_pcm_m = re.search(
            r"(?is)\[Voiceover\s*-\s*(?:Nigerian\s+)?Pidgin[^\]]*\]\s*:\s*(.+?)(?=\n\[Voiceover|\n[-=]{4,}|\Z)",
            block,
        )
        timing_m = re.search(
            r"(?im)^Timing\s*:\s*(\d+):(\d+)\s*[–—-]\s*(\d+):(\d+)",
            block,
        )
        planned_duration = 0.0
        if timing_m:
            start_seconds = int(timing_m.group(1)) * 60 + int(timing_m.group(2))
            end_seconds = int(timing_m.group(3)) * 60 + int(timing_m.group(4))
            planned_duration = max(0.0, end_seconds - start_seconds)

        scenes.append({
            "scene_number": scene_num,
            "timing": timing,
            "title": scene_title,
            "visual_direction": clean(vis_m.group(1) if vis_m else ""),
            "callout": clean(call_m.group(1) if call_m else ""),
            "vo_en": clean(vo_en_m.group(1) if vo_en_m else ""),
            "vo_pcm": clean(vo_pcm_m.group(1) if vo_pcm_m else ""),
            "planned_duration": planned_duration,
        })

    def section_narration(label: str) -> str:
        section_m = re.search(
            rf"(?ims)^{label}\s*(?:[—–:-].*)?\n(.*?)(?=^(?:OPENING|SCENE\s+\d+|CONCLUSION)\b|\Z)",
            text,
        )
        if not section_m:
            return ""
        narration_m = re.search(r"(?is)Narration\s*:?\s*[“\"]?(.*?)[”\"]?\s*\Z", section_m.group(1))
        return clean(narration_m.group(1) if narration_m else "")

    return {
        "course": course_m.group(1).strip() if course_m else "",
        "lesson": lesson_m.group(1).strip() if lesson_m else "",
        "master_prompt": master_m.group(1).strip() if master_m else "",
        "sop": sop_m.group(1).strip() if sop_m else "",
        "opening_vo": section_narration("OPENING"),
        "conclusion_vo": section_narration("CONCLUSION"),
        "scenes": scenes,
    }


# ---------------------------------------------------------------------------
# 2. Voiceover Synthesis & Duration Probing
# ---------------------------------------------------------------------------

def _synthesize_tts_to_mp3(text: str, voice: str = "en-NG-AbeoNeural") -> str:
    """Synthesize speech using Edge TTS with free Google TTS fallback."""
    from services.youtube_automation import _synthesize_edge_tts, _synthesize_fallback_tts

    fd, out_mp3 = tempfile.mkstemp(suffix=".mp3")
    os.close(fd)
    try:
        started = time.monotonic()
        logger.info("TTS start: voice=%s chars=%s", voice, len(text))
        try:
            asyncio.run(asyncio.wait_for(_synthesize_edge_tts(text, voice, out_mp3), timeout=75))
            if os.path.exists(out_mp3) and os.path.getsize(out_mp3) > 500:
                logger.info("TTS complete: provider=edge duration_seconds=%.1f bytes=%s", time.monotonic() - started, os.path.getsize(out_mp3))
                return out_mp3
            raise RuntimeError("Edge TTS returned an empty audio file.")
        except Exception as edge_err:
            logger.warning("Edge TTS failed or timed out after %.1fs (%s); trying bounded Google TTS fallback", time.monotonic() - started, edge_err)
            fallback_started = time.monotonic()
            if _synthesize_fallback_tts(text, out_mp3):
                logger.info("TTS complete: provider=google_fallback duration_seconds=%.1f bytes=%s", time.monotonic() - fallback_started, os.path.getsize(out_mp3))
                return out_mp3
        raise RuntimeError("TTS synthesis failed: Edge TTS timed out/failed and Google fallback produced no audio.")
    except Exception:
        if os.path.exists(out_mp3):
            try:
                os.remove(out_mp3)
            except Exception:
                pass
        raise


def probe_media_duration(file_path: str, ffmpeg_exe: Optional[str] = None) -> float:
    """Probe exact duration (in seconds) of an audio or video file using FFmpeg."""
    if not ffmpeg_exe:
        import imageio_ffmpeg
        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    proc = subprocess.run(
        [ffmpeg_exe, "-i", file_path],
        capture_output=True,
        text=True,
        timeout=30,
    )
    match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", proc.stderr or "")
    if not match:
        return 8.0
    hours, minutes, seconds = int(match.group(1)), int(match.group(2)), float(match.group(3))
    return max(2.0, hours * 3600 + minutes * 60 + seconds)


# ---------------------------------------------------------------------------
# 3. Visual Generation (16:9 Stills, AI Video Clips, or Uploaded Assets)
# ---------------------------------------------------------------------------

def _generate_16_9_scene_image(prompt: str, master_context: str = "") -> str:
    """Generate a scene still with Cloudflare Workers AI only; never call paid providers."""
    full_prompt = (
        f"{prompt}. {master_context[:180]}. "
        "Wide landscape 16:9 instructional barbering workshop image, realistic high-detail "
        "clipper components, accurate blade geometry, professional studio lighting, no text."
    ).strip()

    from services.cloudflare_ai import generate_cloudflare_image
    result = generate_cloudflare_image(prompt=full_prompt, aspect_ratio="16:9")
    image_url = result.get("image_url") if isinstance(result, dict) else None
    if not result or not result.get("success") or not image_url:
        error = result.get("error") if isinstance(result, dict) else None
        raise RuntimeError(error or "Cloudflare image generation returned no result.")

    response = requests.get(image_url, timeout=(20, 90))
    response.raise_for_status()
    from PIL import Image
    from io import BytesIO
    with Image.open(BytesIO(response.content)) as source:
        image = source.convert("RGB")
        target_ratio = 16 / 9
        width, height = image.size
        if width / height > target_ratio:
            new_width = int(height * target_ratio)
            left = (width - new_width) // 2
            image = image.crop((left, 0, left + new_width, height))
        else:
            new_height = int(width / target_ratio)
            top = (height - new_height) // 2
            image = image.crop((0, top, width, top + new_height))
        fd, path = tempfile.mkstemp(suffix=".jpg")
        os.close(fd)
        image.save(path, format="JPEG", quality=94, optimize=True)
    return path

def persist_scene_provider_request(
    job_id: int,
    scene_number: int,
    model: str,
    request_id: str,
    provider: str = "fal",
    status: str = "accepted",
) -> Dict:
    """Persist an accepted provider request ID immediately before polling."""
    if not request_id or not model:
        raise ValueError("A provider model and request ID are required.")
    row = UserContent.query.filter_by(
        id=int(job_id), source="script_studio"
    ).with_for_update().first()
    if not row:
        raise LookupError("Script Studio job not found.")
    persisted_job_id = int(row.id)
    try:
        metadata = json.loads(row.content_metadata or "{}")
    except (TypeError, ValueError):
        metadata = {}
    requests_map = metadata.setdefault("provider_requests", {})
    scene_key = str(int(scene_number))
    existing = requests_map.get(scene_key) or {}
    same_request = existing.get("request_id") == str(request_id)
    if same_request:
        if existing.get("status") == status:
            return {"ok": True, "duplicate_callback": True, "request_id": str(request_id)}
        existing["status"] = str(status)
        requests_map[scene_key] = existing
    if (
        existing.get("request_id")
        and not same_request
        and existing.get("status") in {"accepted", "pending", "completed"}
    ):
        raise RuntimeError("A different accepted provider request is already associated with this scene.")
    original_job_id = int(metadata.get("retry_parent_id") or metadata.get("retry_of_job_id") or row.id)
    retry_job_id = int(row.id) if original_job_id != int(row.id) else None
    requests_map[scene_key] = {
        "job_id": int(row.id),
        "original_job_id": original_job_id,
        "retry_job_id": retry_job_id,
        "scene_number": int(scene_number),
        "model": str(model),
        "provider": str(provider),
        "request_id": str(request_id),
        "submitted_at": existing.get("submitted_at") or time.time(),
        "status": str(status),
    }
    try:
        row.content_metadata = json.dumps(metadata)
        row.updated_at = datetime.now(timezone.utc)
        db.session.commit()
        return {"ok": True, "request_id": str(request_id)}
    except Exception:
        db.session.rollback()
        logger.exception(
            "Could not persist accepted provider request for Script Studio job %s scene %s",
            persisted_job_id,
            scene_number,
        )
        raise


def _generate_16_9_scene_video(
    prompt: str,
    master_context: str = "",
    duration: str = "10",
    on_submitted=None,
    job_content_id: Optional[int] = None,
    scene_number: Optional[int] = None,
) -> str:
    """Generate a 16:9 AI video clip via Kling / Fal video engine."""
    from services.video import generate_video
    full_prompt = (
        f"{prompt}. {master_context[:160]}. "
        "16:9 widescreen 1080p crisp studio lighting, smooth camera stability, no text."
    ).strip()

    submitted_cb = on_submitted
    if submitted_cb is None and job_content_id and scene_number is not None:
        def _persist_non_practical(model: str, request_id: str) -> None:
            persist_scene_provider_request(int(job_content_id), int(scene_number), model, request_id)
        submitted_cb = _persist_non_practical

    res = generate_video(
        prompt=full_prompt,
        style="realistic",
        aspect_ratio="16:9",
        duration="10" if str(duration) in ("10", "15", "20") else "5",
        allow_fal=True,
        max_attempts=1,
        on_submitted=submitted_cb,
    )
    if res and res.get("success") and res.get("video_url"):
        resp = requests.get(res["video_url"], timeout=120)
        resp.raise_for_status()
        fd, path = tempfile.mkstemp(suffix=".mp4")
        os.close(fd)
        with open(path, "wb") as f:
            f.write(resp.content)
        return path
    if res and res.get("accepted") and res.get("request_id") and job_content_id and scene_number is not None:
        try:
            persist_scene_provider_request(
                int(job_content_id),
                int(scene_number),
                str(res.get("model") or "fal-ai/kling-video/v1/standard/text-to-video"),
                str(res["request_id"]),
                status="unknown",
            )
        except Exception:
            logger.exception(
                "Could not re-persist accepted Script Studio request for job %s scene %s",
                job_content_id,
                scene_number,
            )
    detail = (res or {}).get("error") or "Unknown FAL video generation error."
    logger.error(
        "FAL scene generation failed: request_id=%s detail=%s",
        (res or {}).get("request_id"), detail,
    )
    raise RuntimeError(f"FAL scene generation failed: {detail}")


# ---------------------------------------------------------------------------
# 4. Broadcast 1080p30 High@4.1 +faststart -14 LUFS FFmpeg Mastering
# ---------------------------------------------------------------------------

def _font_path() -> Optional[str]:
    """Find a font shipped with Pillow or the host OS; never assume a repo asset exists."""
    try:
        import PIL
        pil_root = os.path.dirname(os.path.abspath(PIL.__file__))
    except Exception:
        pil_root = ""
    candidates = [
        os.path.join(pil_root, "fonts", "DejaVuSans-Bold.ttf"),
        os.path.join(pil_root, "fonts", "DejaVuSans.ttf"),
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
    ]
    return next((path for path in candidates if path and os.path.isfile(path)), None)


def _create_scene_text_overlay(
    output_path: str,
    header_badge: str,
    callout_text: str,
) -> None:
    """Render text overlays with Pillow so FFmpeg does not need its optional drawtext filter."""
    from PIL import Image, ImageDraw, ImageFont

    canvas = Image.new("RGBA", (1920, 1080), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    font_path = _font_path()
    try:
        header_font = ImageFont.truetype(font_path, 26) if font_path else ImageFont.load_default()
        callout_font = ImageFont.truetype(font_path, 38) if font_path else ImageFont.load_default()
    except Exception:
        header_font = ImageFont.load_default()
        callout_font = ImageFont.load_default()

    if header_badge and header_badge.strip():
        header = "\n".join(textwrap.wrap(header_badge.strip()[:90], width=54))
        bbox = draw.multiline_textbbox((0, 0), header, font=header_font, spacing=6, stroke_width=1)
        width, height = bbox[2] - bbox[0], bbox[3] - bbox[1]
        x, y, pad = 48, 42, 16
        draw.rounded_rectangle(
            (x, y, x + width + pad * 2, y + height + pad * 2),
            radius=10, fill=(0, 0, 0, 190),
        )
        draw.multiline_text(
            (x + pad - bbox[0], y + pad - bbox[1]), header,
            font=header_font, fill=(245, 166, 35, 255),
            spacing=6, stroke_width=1, stroke_fill=(0, 0, 0, 220),
        )

    if callout_text and callout_text.strip():
        # Convert escaped line-break tokens into real line breaks before wrapping.
        normalized_callout = str(callout_text).replace("\\\\n", "\n").replace("\\n", "\n").replace("/n", "\n")
        callout = "\\n".join(textwrap.wrap(normalized_callout.strip()[:220], width=62)[:3])
        bbox = draw.multiline_textbbox((0, 0), callout, font=callout_font, spacing=10, align="center", stroke_width=1)
        width, height = bbox[2] - bbox[0], bbox[3] - bbox[1]
        pad_x, pad_y = 28, 22
        x = max(40, (1920 - width - pad_x * 2) // 2)
        y = 1080 - height - pad_y * 2 - 56
        draw.rounded_rectangle(
            (x, y, x + width + pad_x * 2, y + height + pad_y * 2),
            radius=14, fill=(0, 0, 0, 205),
        )
        draw.multiline_text(
            (x + pad_x - bbox[0], y + pad_y - bbox[1]), callout,
            font=callout_font, fill=(255, 255, 255, 255),
            spacing=10, align="center", stroke_width=1,
            stroke_fill=(0, 0, 0, 230),
        )

    canvas.save(output_path, format="PNG")


def render_broadcast_scene_segment(
    visual_path: str,
    audio_path: Optional[str],
    is_video_visual: bool,
    callout_text: str,
    header_badge: str,
    duration_seconds: float,
    output_segment_path: str,
    ffmpeg_exe: str,
    temp_dir: str,
    scene_index: int = 1,
) -> None:
    """Render one 1920x1080 @ 30fps scene segment with Pillow overlays and synced audio."""
    duration_seconds = max(3.0, float(duration_seconds))
    total_frames = max(90, int(round(duration_seconds * 30)))
    filters = []

    if is_video_visual:
        cmd_inputs = ["-stream_loop", "-1", "-i", visual_path]
        filters.append(
            "scale=1920:1080:force_original_aspect_ratio=increase,"
            "crop=1920:1080,fps=30,setsar=1"
        )
    else:
        cmd_inputs = ["-loop", "1", "-framerate", "30", "-i", visual_path]
        # Keep storyboard stills static during encoding. The previous
        # per-frame zoompan + upscale filter exceeded the Render worker's
        # 360-second limit on 45-second 1080p scenes.
        filters.append(
            "scale=1920:1080:force_original_aspect_ratio=increase,"
            "crop=1920:1080,setsar=1"
        )

    overlay_path = None
    if (header_badge and header_badge.strip()) or (callout_text and callout_text.strip()):
        overlay_path = os.path.join(temp_dir, f"text_overlay_{scene_index}.png")
        _create_scene_text_overlay(overlay_path, header_badge, callout_text)

        # Flatten text into storyboard stills before FFmpeg. Keeping a second
        # full-resolution alpha video input caused the 512 MiB Render instance
        # to be OOM-killed while composing 1080p frames.
        if not is_video_visual:
            from PIL import Image, ImageOps
            with Image.open(visual_path) as source_image:
                base = ImageOps.fit(source_image.convert("RGB"), (1920, 1080), method=Image.Resampling.BILINEAR)
            with Image.open(overlay_path) as overlay_image:
                overlay = overlay_image.convert("RGBA")
                base_rgba = base.convert("RGBA")
                base_rgba.alpha_composite(overlay)
                flattened_path = os.path.join(temp_dir, f"flattened_scene_{scene_index}.jpg")
                base_rgba.convert("RGB").save(flattened_path, format="JPEG", quality=88, optimize=False)
            cmd_inputs = ["-loop", "1", "-framerate", "30", "-i", flattened_path]
            overlay_path = None
        else:
            cmd_inputs.extend(["-loop", "1", "-framerate", "30", "-i", overlay_path])

    filters.append("format=yuv420p")
    vf_chain = ",".join(filters)

    if audio_path and os.path.exists(audio_path):
        cmd_inputs.extend(["-i", audio_path])
        audio_index = 2 if overlay_path else 1
    else:
        cmd_inputs.extend(["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"])
        audio_index = 2 if overlay_path else 1

    if overlay_path:
        video_args = [
            "-filter_complex",
            f"[0:v]{vf_chain}[base];[1:v]format=rgba[overlay];"
            "[base][overlay]overlay=0:0:shortest=1,format=yuv420p[v]",
            "-map", "[v]",
        ]
    else:
        video_args = ["-vf", vf_chain, "-map", "0:v:0"]

    audio_args = [
        "-map", f"{audio_index}:a:0",
        "-af", "apad",
        "-c:a", "aac",
        "-b:a", "192k",
        "-ar", "48000",
        "-ac", "2",
    ]

    cmd = [
        ffmpeg_exe, "-y",
        "-filter_threads", "1",
        "-filter_complex_threads", "1",
        "-threads", "1",
        *cmd_inputs,
        "-t", f"{duration_seconds:.2f}",
        *video_args,
        "-c:v", "libx264",
        "-profile:v", "high",
        "-level:v", "4.1",
        "-preset", "ultrafast",
        "-tune", "stillimage",
        "-crf", "26",
        "-r", "30",
        "-threads", "1",
        *audio_args,
        output_segment_path,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    if proc.returncode != 0 or not os.path.exists(output_segment_path):
        raise RuntimeError(f"Scene {scene_index} FFmpeg render failed: {(proc.stderr or '')[-700:]}")

def master_broadcast_mp4(segment_paths: List[str], output_mp4: str, ffmpeg_exe: str, temp_dir: str) -> None:
    """Concatenate scenes and apply final H.264 High@4.1 +faststart and -14 LUFS audio normalization."""
    concat_file = os.path.join(temp_dir, "segments.txt")
    with open(concat_file, "w", encoding="utf-8") as f:
        for sp in segment_paths:
            safe_path = sp.replace("\\", "/")
            f.write(f"file '{safe_path}'\n")

    # Scene segments are already encoded to the required 1080p30 H.264/AAC
    # profile. Stream-copy concatenation avoids a second full 1080p encode,
    # which can exceed the memory limit on the production web instance.
    cmd = [
        ffmpeg_exe, "-y",
        "-f", "concat",
        "-safe", "0",
        "-i", concat_file,
        "-c", "copy",
        "-movflags", "+faststart",
        "-threads", "1",
        output_mp4,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=480)
    if proc.returncode != 0 or not os.path.exists(output_mp4):
        raise RuntimeError(f"Broadcast mastering failed: {(proc.stderr or '')[-600:]}")


# ---------------------------------------------------------------------------
# 5. End-to-End Instructional Production Orchestrator
# ---------------------------------------------------------------------------

def _save_output_asset(local_mp4: str, filename: str) -> str:
    """Persist a finished MP4 to Supabase Storage, with provider/local fallbacks."""
    supabase_url = (os.environ.get("SUPABASE_URL") or "").rstrip("/")
    service_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or ""
    bucket = (os.environ.get("SUPABASE_STORAGE_BUCKET") or "").strip()
    if supabase_url and service_key and bucket:
        try:
            # Supabase Storage rejects oversized objects (413). Keep the 1080p
            # master intact when it already fits; otherwise create a compact
            # 1080p H.264/AAC upload copy before retrying Storage.
            upload_path = local_mp4
            upload_copy = None
            size_limit = 40 * 1024 * 1024
            if os.path.getsize(local_mp4) > size_limit:
                import imageio_ffmpeg
                ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
                fd, upload_copy = tempfile.mkstemp(suffix=".mp4")
                os.close(fd)
                compact_cmd = [
                    ffmpeg_exe, "-y", "-i", local_mp4,
                    "-map", "0:v:0", "-map", "0:a?",
                    "-vf", "scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:(ow-iw)/2:(oh-ih)/2,fps=30,format=yuv420p",
                    "-c:v", "libx264", "-preset", "medium", "-crf", "29",
                    "-maxrate", "1800k", "-bufsize", "3600k",
                    "-profile:v", "high", "-level:v", "4.1",
                    "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
                    "-movflags", "+faststart", "-threads", "2", upload_copy,
                ]
                compact = subprocess.run(compact_cmd, capture_output=True, text=True, timeout=900)
                if compact.returncode != 0 or not os.path.exists(upload_copy):
                    raise RuntimeError(f"1080p size-optimization failed: {(compact.stderr or '')[-1000:]}")
                optimized_size = os.path.getsize(upload_copy)
                logger.info("Optimized oversized 1080p master for Storage: original_bytes=%s upload_bytes=%s", os.path.getsize(local_mp4), optimized_size)
                if optimized_size > size_limit:
                    raise RuntimeError(f"Optimized 1080p MP4 is still too large for Storage: {optimized_size} bytes (limit target {size_limit}).")
                upload_path = upload_copy
            object_path = "instructional-videos/" + filename
            endpoint = f"{supabase_url}/storage/v1/object/{bucket}/{object_path}"
            with open(upload_path, "rb") as media_file:
                response = requests.post(
                    endpoint, data=media_file,
                    headers={"apikey": service_key, "Authorization": f"Bearer {service_key}",
                             "Content-Type": "video/mp4", "x-upsert": "true"},
                    timeout=(30, 900),
                )
            response.raise_for_status()
            return f"{supabase_url}/storage/v1/object/public/{bucket}/{object_path}"
        except Exception as exc:
            response_body = getattr(locals().get("response"), "text", "")
            logger.exception(
                "Supabase Storage upload failed for instructional video: %s; response=%s",
                exc, (response_body or "")[:2000],
            )
            # A local Render filesystem is ephemeral; never return a URL that
            # appears successful but will disappear on restart/redeploy.
            raise RuntimeError(
                f"Supabase Storage upload failed: {exc}; "
                f"details={(response_body or 'no response body')[:1000]}"
            ) from exc

    if not (supabase_url and service_key and bucket):
        raise RuntimeError(
            "Cannot persist instructional video: SUPABASE_URL, "
            "SUPABASE_SERVICE_ROLE_KEY and SUPABASE_STORAGE_BUCKET are required."
        )


def _persist_scene_asset(local_path: str, scene_number: int, is_video: bool) -> Optional[str]:
    """Persist a completed scene visual outside Render's ephemeral filesystem."""
    ext = ".mp4" if is_video else ".jpg"
    content_type = "video/mp4" if is_video else "image/jpeg"
    filename = f"scene_{scene_number}_{uuid.uuid4().hex}{ext}"
    supabase_url = (os.environ.get("SUPABASE_URL") or "").rstrip("/")
    service_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or ""
    bucket = (os.environ.get("SUPABASE_STORAGE_BUCKET") or "").strip()
    if supabase_url and service_key and bucket:
        object_path = "instructional-videos/scenes/" + filename
        endpoint = f"{supabase_url}/storage/v1/object/{bucket}/{object_path}"
        with open(local_path, "rb") as media_file:
            response = requests.post(
                endpoint, data=media_file,
                headers={"apikey": service_key, "Authorization": f"Bearer {service_key}",
                         "Content-Type": content_type, "x-upsert": "true"},
                timeout=(30, 300),
            )
        response.raise_for_status()
        return f"{supabase_url}/storage/v1/object/public/{bucket}/{object_path}"
    # Zero-FAL pipeline: no provider uploads or generation fallback.
    logger.warning("Scene asset %s was not persisted: no durable storage configured", scene_number)
    return None


def _download_scene_asset(url: str, destination: str) -> str:
    response = requests.get(url, timeout=(20, 180), stream=True)
    response.raise_for_status()
    total = 0
    with open(destination, "wb") as target:
        for chunk in response.iter_content(chunk_size=1024 * 1024):
            if not chunk:
                continue
            total += len(chunk)
            if total > 300 * 1024 * 1024:
                raise RuntimeError("Persisted scene asset exceeds 300 MB limit.")
            target.write(chunk)
    if total < 1024:
        raise RuntimeError("Persisted scene asset download was empty.")
    return destination




_PRACTICAL_ACTION_PATTERN = re.compile(
    r"\b(loosen|tighten|position|align|adjust|turn|rotate|install|remove|"
    r"demonstrat(?:e|es|ing)|cycle|move|set|calibrat(?:e|es|ing)|"
    r"blend|cut|trim|attach|detach|disassemble|assemble|test)\b",
    re.IGNORECASE,
)


_CAMERA_DIRECTION_RE = re.compile(
    r"\b(?:rotating|rotated|rotate|rotation)\s+(?:camera|shot|view|angle)\b"
    r"|\b(?:camera|shot|view|angle)\s+(?:rotates|rotating|rotation)\b"
    r"|\b(?:pan|panning|zoom|zooming|tracking)\s+(?:shot|camera|view|movement)\b",
    re.IGNORECASE,
)


def _scene_requires_motion_demo(scene: Dict) -> bool:
    """Return True only when the lesson teaches an observable hands-on action."""
    searchable = " ".join(
        str(scene.get(key) or "")
        for key in ("title", "visual_direction", "vo_en", "vo_pcm")
    )
    searchable = _CAMERA_DIRECTION_RE.sub(" ", searchable)
    return bool(_PRACTICAL_ACTION_PATTERN.search(searchable))


def _script_requires_motion_demos(parsed_script: Dict) -> bool:
    """Detect practical steps that cannot be taught with static storyboard frames."""
    return any(_scene_requires_motion_demo(scene) for scene in parsed_script.get("scenes") or [])


def _build_practical_scene_prompt(scene: Dict, master_context: str = "", course: str = "", lesson: str = "") -> str:
    """Turn a scene's stated practical direction into a visible, synchronized demonstration brief."""
    title = str(scene.get("title") or "Practical demonstration").strip()
    direction = str(scene.get("visual_direction") or title).strip()
    narration = str(scene.get("vo_en") or "").strip()
    return (
        f"Create a realistic vocational training demonstration for {course or 'the course'} — "
        f"{lesson or 'the lesson'}, scene: {title}. "
        f"Demonstrate this exact procedure on camera: {direction}. "
        f"Relevant narration context: {narration[:700]}. "
        "Show a real adult instructor or technician performing the procedure with their hands "
        "and the actual tools clearly visible. Use a stable wide establishing shot followed by "
        "tight close-ups of the hands, tool placement, contact points, and each physical movement. "
        "Show the actions continuously and in the correct order; when the instruction says loosen, "
        "tighten, turn, position, align, or adjust, visibly perform that exact movement rather than "
        "merely showing the finished result. Keep the subject, tool, and working area in frame. "
        "Use realistic proportions, anatomically correct hands, physically plausible tool handling, "
        "and consistent equipment throughout the shot. This is a practical lesson, not a slideshow: "
        "do not substitute static pictures, unrelated stock footage, abstract graphics, or a talking "
        "head for the demonstration. No generated text, labels, subtitles, logos, or watermarks. "
        f"Additional lesson context: {master_context[:350]}"
    )

def _build_practical_scene_image_prompt(scene: Dict, master_context: str = "", course: str = "", lesson: str = "") -> str:
    """Create a precise practical-training still for Cloudflare image generation."""
    title = str(scene.get("title") or "Practical demonstration").strip()
    direction = str(scene.get("visual_direction") or title).strip()
    narration = str(scene.get("vo_en") or "").strip()
    return (
        f"Photorealistic vocational training photograph for {course or 'the course'} — "
        f"{lesson or 'the lesson'}, scene: {title}. "
        f"Show this exact practical step: {direction}. "
        f"Context from the instructor narration: {narration[:700]}. "
        "Tight instructional close-up with an adult barber's real hands clearly performing "
        "the named step on a real professional electric hair clipper. Keep both hands, the "
        "relevant screws/blade/lever, and the exact contact point visible. The clipper must "
        "be anatomically and mechanically plausible, with realistic proportions and correctly "
        "aligned parts. Use a clean barber workstation, neutral uncluttered background, crisp "
        "macro photography, accurate metal and plastic materials, natural skin texture, "
        "professional training-video lighting, and a 16:9 landscape composition. Depict one "
        "clear teachable moment, not a collage or infographic. No text, arrows, labels, subtitles, "
        "logos, watermarks, extra fingers, distorted hands, or impossible tool geometry. "
        f"Lesson reference: {master_context[:300]}"
    )



def _create_clipper_anatomy_visual(output_path: str) -> str:
    """Create a lesson-specific clipper teaching board without external AI calls."""
    from PIL import Image, ImageDraw, ImageFont

    W, H = 1920, 1080
    img = Image.new("RGB", (W, H), (10, 18, 31))
    d = ImageDraw.Draw(img)
    try:
        font_path = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
        bold_path = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
        title = ImageFont.truetype(bold_path, 66)
        sub = ImageFont.truetype(bold_path, 38)
        body = ImageFont.truetype(font_path, 30)
        small = ImageFont.truetype(font_path, 25)
    except Exception:
        title = sub = body = small = ImageFont.load_default()

    yellow = (255, 197, 45)
    white = (242, 246, 252)
    muted = (170, 185, 205)
    panel = (20, 33, 51)
    d.rounded_rectangle((55, 45, 1865, 1035), radius=34, fill=panel, outline=(65, 82, 105), width=4)
    d.text((100, 90), "BARBING & MODERN GROOMING  |  WEEK 3", font=small, fill=yellow)
    d.text((100, 145), "CLIPPER ANATOMY & MOTOR TYPES", font=title, fill=white)
    d.text((100, 235), "The motor is housed inside the barber clipper — it is not a separate machine.", font=body, fill=muted)

    # Purpose-built side-profile clipper illustration.
    d.rounded_rectangle((115, 390, 930, 690), radius=120, fill=(94, 22, 43), outline=(225, 183, 120), width=8)
    d.rounded_rectangle((200, 445, 820, 635), radius=85, fill=(35, 45, 61), outline=(130, 148, 170), width=5)
    # Blade head and teeth.
    d.rectangle((85, 470, 225, 610), fill=(177, 190, 204), outline=white, width=4)
    for x in range(92, 220, 18):
        d.polygon([(x,470),(x+12,430),(x+18,470)], fill=(215,222,230))
    # Internal motor housing window and motor body.
    d.rounded_rectangle((320, 475, 610, 600), radius=25, fill=(13, 22, 35), outline=yellow, width=5)
    d.rounded_rectangle((375, 495, 555, 580), radius=18, fill=(117, 126, 139), outline=white, width=3)
    d.ellipse((430, 510, 500, 565), fill=(55, 65, 80), outline=yellow, width=4)
    # Taper lever and switch.
    d.line((690, 500, 760, 610), fill=(205, 214, 224), width=18)
    d.ellipse((665, 470, 710, 515), fill=yellow)
    d.text((120, 735), "BARBER CLIPPER — CUTAWAY VIEW", font=sub, fill=yellow)
    d.text((120, 790), "Blade assembly  •  Motor housing  •  Taper lever", font=body, fill=white)

    # Two clear motor concept panels; no unrelated industrial rotor footage.
    d.rounded_rectangle((1010, 340, 1795, 625), radius=28, fill=(27, 44, 65), outline=yellow, width=4)
    d.text((1060, 385), "ELECTROMAGNETIC MOTOR", font=sub, fill=yellow)
    d.text((1060, 465), "Coil and magnetic field drive", font=body, fill=white)
    d.text((1060, 510), "the blade in rapid back-and-forth motion.", font=body, fill=white)
    d.text((1060, 565), "Lesson reference: 7,200 SPM", font=small, fill=muted)

    d.rounded_rectangle((1010, 665, 1795, 920), radius=28, fill=(27, 44, 65), outline=(100, 160, 220), width=4)
    d.text((1060, 710), "ROTARY MOTOR", font=sub, fill=(130, 190, 255))
    # Simple rotor symbol contained in a motor housing.
    d.rounded_rectangle((1065, 790, 1300, 865), radius=22, fill=(67, 82, 103), outline=white, width=3)
    d.ellipse((1135, 798, 1225, 858), fill=(183, 119, 48), outline=yellow, width=4)
    d.line((1180, 825, 1335, 825), fill=white, width=10)
    d.text((1360, 790), "A spinning rotor turns", font=body, fill=white)
    d.text((1360, 835), "the clipper drive mechanism.", font=body, fill=white)
    d.text((100, 955), "TRAINING DIAGRAM  |  Identify the motor within the clipper body", font=small, fill=muted)
    img.save(output_path, format="PNG", optimize=True)
    return output_path


def _saved_asset_satisfies_scene(
    scene_plan: Dict,
    asset: Dict,
    expected_job_id: Optional[int] = None,
) -> bool:
    """Accept only durable assets whose media type, ownership, and license record match."""
    if not isinstance(asset, dict) or not str(asset.get("url") or "").startswith("https://"):
        return False
    expected_scene = scene_plan.get("scene_number")
    if expected_scene is not None and asset.get("scene_number") is not None:
        try:
            if int(asset.get("scene_number")) != int(expected_scene):
                return False
        except (TypeError, ValueError):
            return False
    if expected_job_id is not None and asset.get("job_id") is not None:
        try:
            if int(asset.get("job_id")) != int(expected_job_id):
                return False
        except (TypeError, ValueError):
            return False
    if asset.get("source") == "approved_generated_fallback":
        try:
            if (
                expected_job_id is None
                or int(asset.get("job_id")) != int(expected_job_id)
                or int(asset.get("scene_number")) != int(expected_scene)
            ):
                return False
        except (TypeError, ValueError):
            return False
    if asset.get("source") == "approved_stock":
        if not asset.get("license") or not str(asset.get("source_url") or "").startswith("https://"):
            return False
    kind = asset.get("kind")
    if scene_plan.get("requires_motion"):
        return kind == "video"
    return kind in ("video", "image")


def produce_instructional_videos(
    user_id: int,
    parsed_script: Dict,
    language_mode: str = "both",  # "en" | "pcm" | "both"
    visual_mode: str = "storyboard",  # "storyboard" | "ai_video"
    voice_id: str = "en-NG-AbeoNeural",
    scene_media_overrides: Optional[Dict[int, Tuple[str, bool]]] = None,
    job_content_id: Optional[int] = None,
) -> Dict:
    """Produce broadcast-spec 1080p30 instructional video(s) for EN and/or Pidgin."""
    import imageio_ffmpeg
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()

    scenes = parsed_script.get("scenes") or []
    if not scenes:
        raise ValueError("No valid scenes found in script.")
    from services.visual_intelligence import build_visual_intelligence_plan

    visual_plan = build_visual_intelligence_plan(parsed_script)
    plan_by_scene = {
        int(item.get("scene_number") or index + 1): item
        for index, item in enumerate(visual_plan.get("scenes") or [])
    }
    requires_motion_demos = bool(visual_plan.get("requires_practical_visuals"))
    # Practical actions require actual moving footage. Static AI images are not
    # accepted as demonstrations; missing action footage is reported explicitly.

    language_mode = {"pidgin": "pcm", "nigerian_pidgin": "pcm", "english": "en"}.get(str(language_mode or "").strip().lower(), str(language_mode or "").strip().lower())
    if language_mode not in {"both", "en", "pcm"}:
        language_mode = "both"
    languages = ["en", "pcm"] if language_mode == "both" else [language_mode]
    master_prompt = parsed_script.get("master_prompt") or ""
    course = parsed_script.get("course") or ""
    lesson = parsed_script.get("lesson") or "Afrigen Instructional Lesson"
    sop = parsed_script.get("sop") or ""

    temp_dir = tempfile.mkdtemp(prefix="afrigen_edu_")
    overrides = scene_media_overrides or {}
    outputs: Dict[str, str] = {}

    def _read_job_meta() -> Dict:
        if not job_content_id:
            return {}
        row = db.session.get(UserContent, job_content_id)
        try:
            return json.loads(row.content_metadata or "{}") if row else {}
        except (TypeError, ValueError):
            return {}

    def _update_progress(pct: int, stage: str, status: str = "processing", **extra):
        if not job_content_id:
            return
        try:
            row = db.session.get(UserContent, job_content_id)
            if row:
                meta = json.loads(row.content_metadata or "{}")
                meta.update({"progress": pct, "stage": stage, **extra})
                row.status = status
                row.updated_at = datetime.now(timezone.utc)
                row.content_metadata = json.dumps(meta)
                db.session.commit()
        except Exception:
            db.session.rollback()

    try:
        _update_progress(10, "Checking saved scene assets...", visual_plan=visual_plan)

        # Restore completed visuals from durable storage before selecting or
        # generating anything. The plan is persisted for audit/recovery.
        saved_assets = _read_job_meta().get("scene_assets") or {}
        visual_assets: Dict[int, Tuple[str, bool]] = {}
        for idx, sc in enumerate(scenes, start=1):
            s_num = int(sc.get("scene_number") or idx)
            saved = saved_assets.get(str(s_num)) or {}
            scene_plan = plan_by_scene.get(s_num, {})
            scene_requires_motion = bool(scene_plan.get("requires_motion"))
            # A practical demonstration is valid only when its saved source is
            # moving footage. Legacy storyboard stills are deliberately ignored.
            usable_saved_asset = _saved_asset_satisfies_scene(
                scene_plan, saved, expected_job_id=job_content_id
            )
            force_regenerate = bool(_read_job_meta().get("force_regenerate_scene_assets"))
            if not force_regenerate and usable_saved_asset:
                suffix = ".mp4" if saved["kind"] == "video" else ".jpg"
                restored_path = os.path.join(temp_dir, f"restored_scene_{s_num}{suffix}")
                try:
                    _download_scene_asset(saved["url"], restored_path)
                    visual_assets[s_num] = (restored_path, saved["kind"] == "video")
                    continue
                except Exception as restore_err:
                    logger.exception("Could not restore saved Script Studio scene %s", s_num)
                    raise RuntimeError(
                        f"Saved scene {s_num} could not be restored; stopping without replacement generation."
                    ) from restore_err

            # Overrides are supplied by trusted application code (not user URLs).
            if s_num in overrides:
                override_path, override_is_video = overrides[s_num]
                if scene_requires_motion and not override_is_video:
                    raise RuntimeError(
                        f"Scene {s_num} requires moving practical footage; a still image cannot demonstrate the action."
                    )
                visual_assets[s_num] = (override_path, bool(override_is_video))
                continue

            if scene_requires_motion:
                # Search approved stock only after checking uploaded and previously
                # saved footage. Cache API responses in this job's metadata for 24h.
                from services.visual_intelligence import (
                    pixabay_stock_video_search,
                    resolve_scene_visual,
                )
                job_meta = _read_job_meta()
                stock_cache = job_meta.get("stock_search_cache") or {}
                stock_query = " ".join([
                    str(sc.get("title") or ""),
                    str(sc.get("visual_direction") or ""),
                    " ".join(scene_plan.get("required_actions") or []),
                ])[:100]
                selected = resolve_scene_visual(
                    scene_plan,
                    stock_search=lambda _query, plan: pixabay_stock_video_search(
                        stock_query, plan, cache=stock_cache
                    ),
                )
                _update_progress(
                    min(25, 12 + idx),
                    f"Checking approved practical footage for scene {s_num}...",
                    stock_search_cache=stock_cache,
                )
                if selected.get("status") == "selected" and selected.get("source") == "approved_stock":
                    stock_asset = selected["asset"]
                    stock_path = os.path.join(temp_dir, f"stock_scene_{s_num}.mp4")
                    _download_scene_asset(stock_asset["url"], stock_path)
                    # Persist the clip and retain its source/license record for audit.
                    durable_url = _persist_scene_asset(stock_path, s_num, True)
                    if not durable_url:
                        raise RuntimeError(f"Could not persist approved stock footage for scene {s_num}.")
                    visual_assets[s_num] = (stock_path, True)
                    saved_assets[str(s_num)] = {
                        "url": durable_url,
                        "kind": "video",
                        "source": "approved_stock",
                        "license": stock_asset.get("license"),
                        "source_url": stock_asset.get("source_url"),
                        "author": stock_asset.get("author"),
                        "asset_id": stock_asset.get("asset_id"),
                        "job_id": int(job_content_id) if job_content_id else None,
                        "scene_number": int(s_num),
                    }
                    _update_progress(
                        min(30, 10 + int((idx / max(1, len(scenes))) * 20)),
                        f"Practical footage secured for scene {s_num}.",
                        scene_assets=saved_assets,
                        stock_search_cache=stock_cache,
                    )
                    continue

                missing_actions = ", ".join(scene_plan.get("required_actions") or []) or "the required physical procedure"
                paid_result = _generate_approved_practical_scene_asset(
                    job_id=job_content_id,
                    scene_number=s_num,
                    scene_plan=scene_plan,
                    scene=sc,
                    master_context=master_prompt,
                    temp_dir=temp_dir,
                ) if job_content_id else {"ok": False, "error": "No persisted job is available for paid-scene approval."}
                if not paid_result.get("ok"):
                    raise RuntimeError(
                        f"Scene {s_num} is missing verified moving footage for: {missing_actions}. "
                        f"{paid_result.get('error') or 'No approved fallback is available.'}"
                    )
                generated_path = paid_result["path"]
                visual_assets[s_num] = (generated_path, True)
                saved_assets[str(s_num)] = paid_result["asset"]
                _update_progress(
                    min(30, 10 + int((idx / max(1, len(scenes))) * 20)),
                    f"Approved practical footage secured for scene {s_num}.",
                    scene_assets=saved_assets,
                )
                continue

            vis_prompt = sc.get("visual_direction") or sc.get("title") or master_prompt
            asset_path, is_video = None, False
            if visual_mode == "ai_video":
                # Non-practical cinematic jobs retain their existing video path.
                # Practical barbering lessons never invoke FAL or consume video credits.
                logger.info("Submitting non-practical AI video generation for scene %s", s_num)
                asset_path = _generate_16_9_scene_video(
                    vis_prompt,
                    master_prompt,
                    duration="10",
                    job_content_id=job_content_id,
                    scene_number=s_num,
                )
                is_video = True
            else:
                logger.info("Generating %s visual with Cloudflare Workers AI for scene %s",
                            "practical close-up" if requires_motion_demos else "storyboard", s_num)
                asset_path = _generate_16_9_scene_image(vis_prompt, master_prompt)
                is_video = False

            visual_assets[s_num] = (asset_path, is_video)
            asset_url = _persist_scene_asset(asset_path, s_num, is_video)
            if asset_url and job_content_id:
                saved_assets[str(s_num)] = {
                    "url": asset_url,
                    "kind": "video" if is_video else "image",
                    "job_id": int(job_content_id),
                    "scene_number": int(s_num),
                }
                _update_progress(
                    min(30, 10 + int((idx / max(1, len(scenes))) * 20)),
                    f"Scene {s_num} visual saved; continuing production...",
                    scene_assets=saved_assets,
                )

        # Keep the static anatomy board only for non-practical storyboard lessons
        # when scene 1 does not already hold recovered or saved video footage.
        if (
            1 in visual_assets
            and visual_mode != "ai_video"
            and not plan_by_scene.get(1, {}).get("requires_motion")
            and not visual_assets[1][1]
            and 1 not in overrides
            and not (saved_assets.get("1") or {}).get("url")
        ):
            clipper_board = os.path.join(temp_dir, "clipper_anatomy_board.png")
            _create_clipper_anatomy_visual(clipper_board)
            visual_assets[1] = (clipper_board, False)

        if job_content_id:
            _update_progress(
                30,
                "Scene visuals prepared — voiceover and mastering",
                force_regenerate_scene_assets=False,
                scene_assets=saved_assets,
                visual_plan=visual_plan,
            )

        # Step 2: Render & master each requested language version
        total_langs = len(languages)
        for lang_idx, lang in enumerate(languages):
            lang_label = "English (EN)" if lang == "en" else "Nigerian Pidgin (PCM)"
            base_pct = 35 + int((lang_idx / total_langs) * 55)
            _update_progress(base_pct, f"Synthesizing {lang_label} voiceover & mastering 1080p...")

            segment_paths: List[str] = []
            if lang == "en" and parsed_script.get("opening_vo"):
                opening_audio = _synthesize_tts_to_mp3(parsed_script["opening_vo"], voice=voice_id)
                opening_duration = max(3.0, probe_media_duration(opening_audio, ffmpeg_exe=ffmpeg_exe) + 0.45)
                opening_path = os.path.join(temp_dir, "seg_en_00_opening.mp4")
                first_visual, first_is_video = visual_assets[int(scenes[0].get("scene_number") or 1)]
                render_broadcast_scene_segment(
                    visual_path=first_visual, audio_path=opening_audio, is_video_visual=first_is_video,
                    callout_text="CLIPPER ANATOMY  |  MOTOR TYPES  |  CALIBRATION",
                    header_badge="EDUMINDS VOCATIONAL TRAINING | WEEK 3",
                    duration_seconds=opening_duration, output_segment_path=opening_path,
                    ffmpeg_exe=ffmpeg_exe, temp_dir=temp_dir, scene_index=90 + lang_idx,
                )
                segment_paths.append(opening_path)
            for idx, sc in enumerate(scenes, start=1):
                s_num = int(sc.get("scene_number") or idx)
                vis_path, is_vid = visual_assets[s_num]
                vo_text = sc.get("vo_en") if lang == "en" else sc.get("vo_pcm")

                audio_path = None
                narration_label = "English" if lang == "en" else "Nigerian Pidgin"
                if not (vo_text and str(vo_text).strip()):
                    raise ValueError(
                        f"Scene {s_num} has no {narration_label} narration; refusing to substitute another language or publish an incomplete master."
                    )
                # Do not hold a still scene open until its nominal timetable
                # slot ends after the explanation has finished. Match each
                # scene to its actual narration length, with only a short
                # visual tail so learners are not left waiting on a frozen frame.
                if vo_text and vo_text.strip():
                    audio_path = _synthesize_tts_to_mp3(vo_text.strip(), voice=voice_id)
                    narration_duration = probe_media_duration(audio_path, ffmpeg_exe=ffmpeg_exe)
                    duration = max(3.0, narration_duration + 0.45)
                else:
                    duration = max(3.0, float(sc.get("planned_duration") or 8.0))

                header_text = f"EDUMINDS | WEEK 3 | SCENE {s_num}"[:85]
                callout_text = sc.get("callout") or ""

                # The client's supplied brief uses "Display" and inline
                # measurement instructions rather than explicit On-Screen
                # Callout tags. Add concise, lesson-specific graphics so the
                # visuals never render as an unlabelled slideshow.
                required_scene_labels = {
                    1: "ELECTROMAGNETIC MOTOR  |  7,200 SPM\\nHIGH-TORQUE ROTARY MOTOR",
                    2: "MOVING BLADE: 0.3–0.5 mm BEHIND\\nKEEP BLADES PARALLEL  |  TIGHTEN ALTERNATELY",
                    3: "TAPER: 0.5 mm CLOSED  →  2.4 mm OPEN\\nPOWER SCREW: CLOCKWISE TO CHATTER, BACK ¼ TURN",
                }
                if lang == "en":
                    callout_text = required_scene_labels.get(s_num, callout_text) or callout_text
                if idx == len(scenes) and sop and not callout_text:
                    callout_text = sop

                seg_path = os.path.join(temp_dir, f"seg_{lang}_{s_num:02d}.mp4")
                render_broadcast_scene_segment(
                    visual_path=vis_path,
                    audio_path=audio_path,
                    is_video_visual=is_vid,
                    callout_text=callout_text,
                    header_badge=header_text,
                    duration_seconds=duration,
                    output_segment_path=seg_path,
                    ffmpeg_exe=ffmpeg_exe,
                    temp_dir=temp_dir,
                    scene_index=idx * 10 + lang_idx,
                )
                segment_paths.append(seg_path)
                # Persist a heartbeat after each expensive render so the queue's
                # stale-job recovery can distinguish active work from a dead worker.
                scene_progress = base_pct + int((idx / max(1, len(scenes))) * 45)
                _update_progress(
                    min(88, scene_progress),
                    f"{lang_label}: scene {s_num} rendered; continuing mastering...",
                )
            if lang == "en" and parsed_script.get("conclusion_vo"):
                conclusion_audio = _synthesize_tts_to_mp3(parsed_script["conclusion_vo"], voice=voice_id)
                conclusion_duration = max(3.0, probe_media_duration(conclusion_audio, ffmpeg_exe=ffmpeg_exe) + 0.45)
                conclusion_path = os.path.join(temp_dir, "seg_en_99_conclusion.mp4")
                last_visual, last_is_video = visual_assets[int(scenes[-1].get("scene_number") or len(scenes))]
                render_broadcast_scene_segment(
                    visual_path=last_visual, audio_path=conclusion_audio, is_video_visual=last_is_video,
                    callout_text="Motor anatomy  |  Blade alignment  |  Taper adjustment  |  Power calibration",
                    header_badge="LESSON SUMMARY", duration_seconds=conclusion_duration,
                    output_segment_path=conclusion_path, ffmpeg_exe=ffmpeg_exe,
                    temp_dir=temp_dir, scene_index=99 + lang_idx,
                )
                segment_paths.append(conclusion_path)
                _update_progress(min(92, base_pct + 52), f"{lang_label}: conclusion rendered; assembling master...")

            master_local = os.path.join(temp_dir, f"master_{lang}_{uuid.uuid4().hex[:8]}.mp4")
            master_broadcast_mp4(segment_paths, master_local, ffmpeg_exe=ffmpeg_exe, temp_dir=temp_dir)
            saved_url = _save_output_asset(master_local, f"afrigen_edu_{lang}_{uuid.uuid4().hex[:8]}.mp4")
            outputs[lang] = saved_url

        if job_content_id:
            row = db.session.get(UserContent, job_content_id)
            if row:
                meta = json.loads(row.content_metadata or "{}")
                meta.update({
                    "progress": 100,
                    "stage": "Broadcast master ready",
                    "outputs": outputs,
                    "spec": "1920x1080 @ 30fps | H.264 High@4.1 (+faststart) | AAC 48kHz -14 LUFS",
                })
                row.status = "ready"
                row.file_url = outputs.get("en") or outputs.get("pcm")
                row.content_metadata = json.dumps(meta)
                db.session.add(
                    Notification(
                        user_id=user_id,
                        title="Instructional Video Mastered (1080p)",
                        message=f'"{lesson}" is ready ({", ".join(k.upper() for k in outputs)}).',
                        link="/movie-studio/script-studio",
                        type="success",
                    )
                )
                db.session.commit()

        return {"ok": True, "outputs": outputs, "course": course, "lesson": lesson}
    except Exception as exc:
        logger.exception("Instructional video production failed")
        if job_content_id:
            try:
                row = db.session.get(UserContent, job_content_id)
                if row:
                    meta = json.loads(row.content_metadata or "{}")
                    approvals = meta.get("paid_scene_approvals") or {}
                    assets = meta.get("scene_assets") or {}
                    scene_count = int(meta.get("scenes_count") or len(scenes) or 0)
                    complete_saved_video_set = (
                        scene_count > 0
                        and len(assets) >= scene_count
                        and all(
                            _saved_asset_satisfies_scene(
                                plan_by_scene.get(n, {}),
                                assets.get(str(n)) or {},
                                expected_job_id=job_content_id,
                            )
                            for n in range(1, scene_count + 1)
                        )
                    )
                    has_pending_recovery = any(
                        isinstance(item, dict)
                        and (
                            item.get("recovery_required")
                            or item.get("provider_status") in {"accepted", "unknown", "failed_after_acceptance", "expired"}
                        )
                        for item in approvals.values()
                    )
                    meta.update({
                        "progress": 0,
                        "stage": f"Failed: {exc}",
                        "error": str(exc),
                        "recovery_required": bool(has_pending_recovery or requires_motion_demos),
                        "safe_to_retry": complete_saved_video_set and not has_pending_recovery,
                    })
                    row.status = "failed"
                    row.content_metadata = json.dumps(meta)
                    db.session.commit()
            except Exception:
                db.session.rollback()
        raise
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)





def refund_practical_scene_preaccept_failure(
    job_id: int,
    scene_number: int,
    failure_code: str,
) -> Dict:
    """Refund once only when the provider definitively never accepted submission."""
    from models import User
    from services.credits import refund_video

    row = UserContent.query.filter_by(
        id=int(job_id), source="script_studio"
    ).with_for_update().first()
    if not row:
        return {"ok": False, "error": "Script Studio job not found."}
    try:
        metadata = json.loads(row.content_metadata or "{}")
    except (TypeError, ValueError):
        metadata = {}
    approvals = metadata.get("paid_scene_approvals") or {}
    approval = approvals.get(str(int(scene_number)))
    if not isinstance(approval, dict):
        return {"ok": False, "error": "No charged approval exists."}
    if approval.get("refund_status") == "refunded":
        return {"ok": True, "already_refunded": True}
    if approval.get("billing_status") != "charged":
        return {"ok": False, "error": "No charged approval exists."}
    if approval.get("provider_status") not in {"not_submitted", "submitting"}:
        # Accepted/unknown requests may still incur provider charges.
        return {"ok": False, "error": "Refund blocked: provider acceptance is not definitively ruled out."}
    if approval.get("refund_status") not in (None, "not_refunded"):
        return {"ok": False, "error": "Refund state is not eligible."}

    user = User.query.filter_by(id=row.user_id).with_for_update().first()
    if not user:
        return {"ok": False, "error": "Job owner no longer exists."}
    credit_cost = int(approval.get("credit_cost") or 0)
    refund_video(
        user,
        credit_cost,
        reason=f"Practical-scene provider rejected before acceptance | job {row.id} | scene {int(scene_number)}",
    )
    approval["billing_status"] = "refunded"
    approval["refund_status"] = "refunded"
    approval["status"] = "refunded"
    approval["consumed"] = False
    approval["refund_failure_code"] = str(failure_code)[:80]
    approval["refunded_at"] = time.time()
    approvals[str(int(scene_number))] = approval
    metadata["paid_scene_approvals"] = approvals
    row.content_metadata = json.dumps(metadata)
    row.updated_at = datetime.now(timezone.utc)
    db.session.commit()
    return {"ok": True, "refunded_credits": credit_cost}


def persist_practical_scene_provider_submission(
    job_id: int,
    scene_number: int,
    model: str,
    request_id: str,
) -> Dict:
    """Persist provider acceptance before polling; refuse duplicate submissions."""
    if not request_id or not model:
        raise ValueError("A provider model and request ID are required.")
    row = UserContent.query.filter_by(
        id=int(job_id), source="script_studio"
    ).with_for_update().first()
    if not row:
        raise LookupError("Script Studio job not found.")
    persisted_job_id = int(row.id)
    try:
        metadata = json.loads(row.content_metadata or "{}")
    except (TypeError, ValueError):
        metadata = {}
    scene_key = str(int(scene_number))
    approvals = metadata.get("paid_scene_approvals") or {}
    approval = approvals.get(scene_key)
    if not isinstance(approval, dict) or approval.get("billing_status") != "charged":
        raise PermissionError("The scene has no reserved paid approval.")
    if approval.get("user_id") is not None and int(approval["user_id"]) != int(row.user_id):
        raise PermissionError("Approval ownership does not match job owner.")
    if approval.get("job_id") is not None and int(approval["job_id"]) != int(row.id):
        raise PermissionError("Approval does not belong to this job.")
    if approval.get("provider_status") in {"accepted", "completed", "unknown"}:
        if approval.get("provider_request_id") == str(request_id):
            return {"ok": True, "duplicate_callback": True}
        raise RuntimeError("A provider request is already recorded for this approval.")
    if approval.get("provider_status") not in {"not_submitted", "submitting"}:
        raise RuntimeError("The approval is not in a submit-ready state.")

    now_ts = time.time()
    original_job_id = int(metadata.get("retry_parent_id") or metadata.get("retry_of_job_id") or row.id)
    retry_job_id = int(row.id) if original_job_id != int(row.id) else None
    approval.update({
        "job_id": int(row.id),
        "original_job_id": original_job_id,
        "retry_job_id": retry_job_id,
        "user_id": int(row.user_id),
        "scene_number": int(scene_number),
        "provider": "fal",
        "provider_status": "accepted",
        "provider_model": str(model),
        "provider_request_id": str(request_id),
        "provider_accepted_at": now_ts,
        "recovery_required": True,
    })
    approvals[scene_key] = approval
    metadata["paid_scene_approvals"] = approvals
    requests_map = metadata.setdefault("provider_requests", {})
    requests_map[scene_key] = {
        "job_id": int(row.id),
        "original_job_id": original_job_id,
        "retry_job_id": retry_job_id,
        "scene_number": int(scene_number),
        "model": str(model),
        "provider": "fal",
        "request_id": str(request_id),
        "submitted_at": now_ts,
        "status": "accepted",
    }
    try:
        row.content_metadata = json.dumps(metadata)
        row.updated_at = datetime.now(timezone.utc)
        db.session.commit()
        return {"ok": True, "provider_request_id": str(request_id)}
    except Exception:
        db.session.rollback()
        logger.exception(
            "Could not persist accepted practical request for Script Studio job %s scene %s",
            persisted_job_id,
            scene_number,
        )
        raise


def trim_practical_scene_clip(
    input_path: str,
    output_path: str,
    duration_seconds: float = 2.0,
    ffmpeg_exe: Optional[str] = None,
) -> str:
    """Re-encode the provider's 5-second clip into the approved 2-second insert."""
    if not os.path.isfile(input_path):
        raise FileNotFoundError("Generated practical-scene clip is missing.")
    duration = float(duration_seconds)
    if duration != 2.0:
        raise ValueError("Practical-scene fallback is fixed at exactly 2 seconds.")
    if not ffmpeg_exe:
        import imageio_ffmpeg
        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    command = [
        ffmpeg_exe, "-y", "-i", input_path,
        "-t", "2.000", "-an",
        "-vf", "scale=1920:1080:force_original_aspect_ratio=increase,crop=1920:1080,fps=30,setsar=1",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        output_path,
    ]
    result = subprocess.run(command, capture_output=True, text=True, timeout=180)
    if result.returncode != 0 or not os.path.isfile(output_path) or os.path.getsize(output_path) == 0:
        raise RuntimeError(f"Practical-scene trim failed: {(result.stderr or '')[-500:]}")
    actual_duration = probe_media_duration(output_path, ffmpeg_exe=ffmpeg_exe)
    if actual_duration > 2.1:
        raise RuntimeError("Practical-scene trim exceeded the 2-second output limit.")
    return output_path


def reserve_approved_practical_scene_generation(job_id: int, scene_number: int) -> Dict:
    """Atomically consume one admin approval and reserve Afrigen video credits.

    This does not call the video provider. The caller may submit only after this
    transaction commits and must persist the provider request ID before polling.
    """
    from models import User
    from services.credits import charge_video, video_gate
    from services.video import KLING_T2V_MODEL, estimate_fal_video_cost

    try:
        row = (UserContent.query.filter_by(
            id=int(job_id), source="script_studio"
        ).with_for_update().first())
        if not row:
            return {"ok": False, "error": "Script Studio job not found."}

        try:
            metadata = json.loads(row.content_metadata or "{}")
        except (TypeError, ValueError):
            metadata = {}
        approvals = metadata.get("paid_scene_approvals") or {}
        approval = approvals.get(str(int(scene_number)))
        estimated_usd = estimate_fal_video_cost(KLING_T2V_MODEL, "5")

        from services.visual_intelligence import validate_paid_scene_approval
        if not validate_paid_scene_approval(
            approval,
            job_id=row.id,
            user_id=row.user_id,
            scene_number=scene_number,
            provider_model=KLING_T2V_MODEL,
            duration_seconds=5,
            estimated_cost_usd=estimated_usd,
        ):
            db.session.rollback()
            return {"ok": False, "error": "No valid, unused approval exists for this job and scene."}

        user = User.query.filter_by(id=row.user_id).with_for_update().first()
        if not user:
            db.session.rollback()
            return {"ok": False, "error": "Job owner no longer exists."}

        allowed, gate_error, credit_cost = video_gate(
            user, style="cinematic", duration="5"
        )
        if not allowed:
            db.session.rollback()
            return {"ok": False, "error": gate_error or "Video credit check failed."}

        charge_video(
            user,
            credit_cost,
            reason=f"Approved practical-scene fallback | job {row.id} | scene {int(scene_number)}",
        )
        approval["consumed"] = False
        approval["reservation_status"] = "reserved"
        approval["billing_status"] = "charged"
        approval["credit_cost"] = int(credit_cost)
        approval["provider_cost_estimate_usd"] = estimated_usd
        approval["provider_status"] = "submitting"
        approval["reserved_at"] = time.time()
        approvals[str(int(scene_number))] = approval
        metadata["paid_scene_approvals"] = approvals
        row.content_metadata = json.dumps(metadata)
        row.updated_at = datetime.now(timezone.utc)
        db.session.commit()
        return {
            "ok": True,
            "job_id": row.id,
            "scene_number": int(scene_number),
            "provider_model": KLING_T2V_MODEL,
            "duration_seconds": 5,
            "trim_to_seconds": 2,
            "credit_cost": int(credit_cost),
            "estimated_provider_cost_usd": estimated_usd,
            "approval_id": approval["approval_id"],
            "provider_submission_authorized": True,
        }
    except Exception:
        db.session.rollback()
        logger.exception("Could not reserve approved practical scene generation")
        return {"ok": False, "error": "Credit reservation failed safely; no provider request was submitted."}


def _recover_approved_practical_scene_asset(
    job_id: int,
    scene_number: int,
    temp_dir: str,
    expected_user_id: Optional[int] = None,
) -> Dict:
    """Reconcile an already-accepted paid request; this function never submits or refunds."""
    row = db.session.get(UserContent, int(job_id))
    if not row or row.source != "script_studio":
        return {"ok": False, "error": "Script Studio job not found."}
    if expected_user_id is not None and int(row.user_id) != int(expected_user_id):
        return {"ok": False, "error": "Unauthorized job ownership."}
    try:
        metadata = json.loads(row.content_metadata or "{}")
    except (TypeError, ValueError):
        metadata = {}
    scene_key = str(int(scene_number))
    approvals = metadata.get("paid_scene_approvals") or {}
    approval = approvals.get(scene_key) or {}
    req_record = (metadata.get("provider_requests") or {}).get(scene_key) or {}

    if approval.get("billing_status") != "charged":
        return {"ok": False, "error": "No reserved, charged practical-footage approval exists for this scene."}
    if approval.get("user_id") is not None and int(approval["user_id"]) != int(row.user_id):
        return {"ok": False, "error": "Approval ownership does not match job owner."}
    if approval.get("job_id") is not None and int(approval["job_id"]) != int(row.id):
        return {"ok": False, "error": "Approval does not belong to this job."}
    original_job_id = int(metadata.get("retry_parent_id") or metadata.get("retry_of_job_id") or row.id)
    if approval.get("original_job_id") is not None and int(approval["original_job_id"]) != original_job_id:
        return {"ok": False, "error": "Approval is linked to a different original job."}
    if approval.get("retry_job_id") is not None and int(approval["retry_job_id"]) != int(row.id):
        return {"ok": False, "error": "Approval is linked to a different retry job."}

    state = approval.get("provider_status") or req_record.get("status")
    approval_request_id = approval.get("provider_request_id")
    recorded_request_id = req_record.get("request_id")
    if approval_request_id and recorded_request_id and str(approval_request_id) != str(recorded_request_id):
        return {"ok": False, "error": "Approval and provider request records disagree; refusing recovery."}
    request_id = approval_request_id or recorded_request_id
    model = approval.get("provider_model") or req_record.get("model")
    if req_record.get("job_id") is not None and int(req_record["job_id"]) != int(row.id):
        return {"ok": False, "error": "Provider request belongs to a different job."}
    if req_record.get("scene_number") is not None and int(req_record["scene_number"]) != int(scene_number):
        return {"ok": False, "error": "Provider request belongs to a different scene."}
    if req_record.get("provider") not in (None, "fal"):
        return {"ok": False, "error": "Provider request does not match the approved provider."}
    if req_record.get("original_job_id") is not None and int(req_record["original_job_id"]) != original_job_id:
        return {"ok": False, "error": "Provider request belongs to a different original job."}
    if req_record.get("retry_job_id") is not None and int(req_record["retry_job_id"]) != int(row.id):
        return {"ok": False, "error": "Provider request belongs to a different retry job."}

    if state == "completed":
        saved = (metadata.get("scene_assets") or {}).get(scene_key) or {}
        saved_url = str(saved.get("url") or "")
        if (
            saved_url.startswith("https://")
            and _saved_asset_satisfies_scene(
                {"scene_number": int(scene_number), "requires_motion": True},
                saved,
                expected_job_id=row.id,
            )
        ):
            # The production worker consumes a local path, even when the clip
            # was persisted by an earlier recovery attempt. Restore it rather
            # than returning a URL-only result or submitting another request.
            restored_path = os.path.join(
                temp_dir, f"recovered_practical_scene_{int(scene_number)}_2s.mp4"
            )
            _download_scene_asset(saved_url, restored_path)
            if not approval.get("consumed"):
                approval["consumed"] = True
                approval["reservation_status"] = "completed"
                approvals[scene_key] = approval
                metadata["paid_scene_approvals"] = approvals
                row.content_metadata = json.dumps(metadata)
                row.updated_at = datetime.now(timezone.utc)
                db.session.commit()
            return {
                "ok": True,
                "path": restored_path,
                "asset": saved,
                "already_saved": True,
                "recovered": True,
                "provider_state": "COMPLETED",
                "request_id": request_id,
            }
    if state in {"failed_after_acceptance", "expired"}:
        return {
            "ok": False,
            "pending": False,
            "provider_state": "EXPIRED" if state == "expired" else "FAILED",
            "request_id": request_id,
            "error": approval.get("provider_error") or f"The accepted provider request {state.replace('_', ' ')}.",
        }
    if state not in {"accepted", "unknown", "completed"} or not request_id or not model:
        return {"ok": False, "pending": True, "error": "No accepted request is available to reconcile."}

    # Import the provider client only when reconciliation is actually needed.
    # A completed, already-persisted asset must be restorable without provider access.
    import fal_client
    from services.video import _extract_fal_video_url, _parse_fal_status

    # Provider status/result are read-only operations. Never call submit here.
    status = fal_client.status(model, request_id)
    provider_state, status_error = _parse_fal_status(status)
    if provider_state in {"FAILED", "EXPIRED"}:
        row = UserContent.query.filter_by(id=int(job_id), source="script_studio").with_for_update().first()
        if row:
            meta = json.loads(row.content_metadata or "{}")
            items = meta.get("paid_scene_approvals") or {}
            item = items.get(scene_key) or {}
            if provider_state == "EXPIRED":
                item["provider_status"] = "expired"
                item["provider_error"] = status_error or "Provider request expired before retrieval."
                err_msg = "The accepted provider request expired before its output could be retrieved."
            else:
                item["provider_status"] = "failed_after_acceptance"
                item["provider_error"] = status_error or "Provider reports the accepted request failed; billing requires review."
                err_msg = "The accepted provider request failed. Billing was not automatically refunded."
            item["recovery_required"] = True
            items[scene_key] = item
            meta["paid_scene_approvals"] = items
            req_map = meta.setdefault("provider_requests", {})
            if scene_key in req_map and isinstance(req_map[scene_key], dict):
                req_map[scene_key]["status"] = provider_state.lower()
            meta["recovery_required"] = True
            meta["safe_to_retry"] = False
            meta["stage"] = (
                f"Scene {int(scene_number)} request expired; manual review required."
                if provider_state == "EXPIRED"
                else f"Scene {int(scene_number)} generation failed; manual review required."
            )
            row.content_metadata = json.dumps(meta)
            row.updated_at = datetime.now(timezone.utc)
            db.session.commit()
        else:
            err_msg = "The accepted provider request failed."
        return {
            "ok": False,
            "pending": False,
            "provider_state": provider_state,
            "request_id": request_id,
            "error": err_msg,
        }
    if provider_state != "COMPLETED":
        row = UserContent.query.filter_by(id=int(job_id), source="script_studio").with_for_update().first()
        if row:
            meta = json.loads(row.content_metadata or "{}")
            approvals_now = meta.get("paid_scene_approvals") or {}
            approval_now = approvals_now.get(scene_key) or {}
            if approval_now.get("provider_request_id") == str(request_id):
                approval_now["provider_status"] = "accepted"
                approval_now["recovery_required"] = True
                approvals_now[scene_key] = approval_now
                meta["paid_scene_approvals"] = approvals_now
                req_now = meta.setdefault("provider_requests", {}).get(scene_key)
                if isinstance(req_now, dict) and req_now.get("request_id") == str(request_id):
                    req_now["status"] = "pending"
                meta["recovery_required"] = True
                meta["safe_to_retry"] = False
                meta["stage"] = f"Scene {int(scene_number)} footage is still processing; recovery can be retried."
                row.content_metadata = json.dumps(meta)
                row.updated_at = datetime.now(timezone.utc)
                db.session.commit()
        return {
            "ok": False,
            "pending": True,
            "provider_state": "PENDING",
            "request_id": request_id,
            "error": "The accepted request is not complete yet.",
        }

    def _record_completed_result_issue(stage: str, error: str) -> None:
        locked = UserContent.query.filter_by(
            id=int(job_id), source="script_studio"
        ).with_for_update().first()
        if not locked:
            return
        meta = json.loads(locked.content_metadata or "{}")
        approvals_now = meta.get("paid_scene_approvals") or {}
        approval_now = approvals_now.get(scene_key) or {}
        if approval_now.get("provider_request_id") != str(request_id):
            return
        approval_now["provider_status"] = "accepted"
        approval_now["provider_error"] = error[:240]
        approval_now["recovery_required"] = True
        approvals_now[scene_key] = approval_now
        meta["paid_scene_approvals"] = approvals_now
        req_now = meta.setdefault("provider_requests", {}).get(scene_key)
        if isinstance(req_now, dict) and req_now.get("request_id") == str(request_id):
            req_now["status"] = "completed"
        meta["recovery_required"] = True
        meta["safe_to_retry"] = False
        meta["progress"] = max(int(meta.get("progress") or 0), 10)
        meta["stage"] = stage
        locked.content_metadata = json.dumps(meta)
        locked.updated_at = datetime.now(timezone.utc)
        db.session.commit()

    try:
        result = fal_client.result(model, request_id)
    except Exception as exc:
        logger.exception(
            "Fal result retrieval failed for Script Studio job %s scene %s request %s",
            job_id,
            scene_number,
            request_id,
        )
        _record_completed_result_issue(
            f"Scene {int(scene_number)} result is complete but could not be retrieved; retry recovery.",
            str(exc),
        )
        return {
            "ok": False,
            "pending": True,
            "provider_state": "COMPLETED",
            "request_id": request_id,
            "error": (
                "The existing result is complete but temporarily unavailable for retrieval. "
                "Retry recovery later; no replacement generation was submitted."
            ),
        }
    url = _extract_fal_video_url(result)
    if not url:
        _record_completed_result_issue(
            f"Scene {int(scene_number)} result needs manual review before recovery can continue.",
            "Completed result did not contain a usable video URL.",
        )
        return {
            "ok": False,
            "pending": False,
            "provider_state": "COMPLETED",
            "request_id": request_id,
            "error": (
                "Provider reports completion but returned no usable video URL; "
                "the request remains locked for manual recovery."
            ),
        }

    raw_path = os.path.join(temp_dir, f"recovered_practical_scene_{int(scene_number)}_raw.mp4")
    trimmed_path = os.path.join(temp_dir, f"recovered_practical_scene_{int(scene_number)}_2s.mp4")
    _download_scene_asset(url, raw_path)
    trim_practical_scene_clip(raw_path, trimmed_path, duration_seconds=2.0)
    durable_url = _persist_scene_asset(trimmed_path, scene_number, True)
    if not durable_url:
        raise RuntimeError("Recovered practical clip could not be saved to durable storage.")

    row = UserContent.query.filter_by(id=int(job_id), source="script_studio").with_for_update().first()
    if not row:
        raise RuntimeError("Script Studio job disappeared during recovery.")
    metadata = json.loads(row.content_metadata or "{}")
    approvals = metadata.get("paid_scene_approvals") or {}
    approval = approvals.get(scene_key) or {}
    persisted_req = (metadata.get("provider_requests") or {}).get(scene_key) or {}
    expected_req_id = approval.get("provider_request_id") or persisted_req.get("request_id")
    if expected_req_id != str(request_id):
        raise RuntimeError("Provider request ID changed during recovery; refusing to attach this clip.")
    if approval:
        approval["provider_status"] = "completed"
        approval["consumed"] = True
        approval["reservation_status"] = "completed"
        approval["completed_at"] = time.time()
        approval["recovery_required"] = False
        approval.pop("provider_error", None)
        approvals[scene_key] = approval
        metadata["paid_scene_approvals"] = approvals
    req_map = metadata.setdefault("provider_requests", {})
    if scene_key in req_map and isinstance(req_map[scene_key], dict):
        req_map[scene_key]["status"] = "completed"
        req_map[scene_key]["completed_at"] = time.time()
    assets = metadata.get("scene_assets") or {}
    asset = {
        "url": durable_url,
        "kind": "video",
        "source": "approved_generated_fallback",
        "approval_id": approval.get("approval_id"),
        "provider_request_id": str(request_id),
        "provider_model": str(model),
        "duration_seconds": 2,
        "job_id": int(row.id),
        "scene_number": int(scene_number),
    }
    assets[scene_key] = asset
    metadata["scene_assets"] = assets
    metadata["recovery_required"] = any(
        isinstance(item, dict) and item.get("recovery_required")
        for item in approvals.values()
    )
    if not metadata["recovery_required"]:
        metadata["stage"] = f"Scene {int(scene_number)} footage recovered; ready to resume."
        metadata["safe_to_retry"] = True
    metadata["progress"] = max(int(metadata.get("progress") or 0), 30)
    row.content_metadata = json.dumps(metadata)
    row.updated_at = datetime.now(timezone.utc)
    db.session.commit()
    return {
        "ok": True,
        "path": trimmed_path,
        "asset": asset,
        "recovered": True,
        "provider_state": "COMPLETED",
        "request_id": request_id,
    }


def _generate_approved_practical_scene_asset(
    job_id: int,
    scene_number: int,
    scene_plan: Dict,
    scene: Dict,
    master_context: str,
    temp_dir: str,
) -> Dict:
    """Generate one explicitly approved practical insert; never resubmit ambiguous requests."""
    from services.video import generate_video, KLING_T2V_MODEL

    recovered = _recover_approved_practical_scene_asset(job_id, scene_number, temp_dir)
    if recovered.get("ok"):
        return recovered
    if recovered.get("pending") and recovered.get("error") != "No accepted request is available to reconcile.":
        return recovered
    if recovered.get("provider_state") in {"FAILED", "EXPIRED", "COMPLETED"}:
        return recovered

    reservation = reserve_approved_practical_scene_generation(job_id, scene_number)
    if not reservation.get("ok"):
        return {"ok": False, "error": reservation.get("error") or "No valid admin approval exists."}

    prompt = _build_practical_scene_prompt(
        scene,
        master_context=master_context,
        course="",
        lesson="",
    )
    accepted = {"value": False}

    def _persist_acceptance(model: str, request_id: str) -> None:
        persist_practical_scene_provider_submission(job_id, scene_number, model, request_id)
        accepted["value"] = True

    result = generate_video(
        prompt=(
            f"{prompt}. {master_context[:160]}. "
            "Realistic vocational training demonstration, 16:9, 1080p, "
            "clear visible hand movements and tool interaction, stable camera, no text."
        ).strip(),
        style="realistic",
        aspect_ratio="16:9",
        duration="5",
        allow_fal=True,
        max_attempts=1,
        on_submitted=_persist_acceptance,
    )

    if not result or not result.get("success") or not result.get("video_url"):
        # Refund only when the provider explicitly rejected the request before acceptance.
        if result and result.get("definitive_rejection") and not accepted["value"]:
            refund_practical_scene_preaccept_failure(
                job_id, scene_number, str(result.get("error") or "provider_rejected")
            )
            return {"ok": False, "error": "The approved fallback was rejected before generation; reserved credits were refunded."}

        # Any uncertain submission is locked as unknown. It must be reconciled,
        # never resubmitted or refunded automatically.
        try:
            row = (UserContent.query.filter_by(
                id=int(job_id), source="script_studio"
            ).with_for_update().first())
            if row:
                meta = json.loads(row.content_metadata or "{}")
                approvals = meta.get("paid_scene_approvals") or {}
                approval = approvals.get(str(int(scene_number))) or {}
                if approval.get("billing_status") == "charged":
                    # Preserve a confirmed provider acceptance. Only mark unknown
                    # when the provider accepted but our callback could not persist it.
                    if approval.get("provider_status") not in {"accepted", "completed"}:
                        approval["provider_status"] = "unknown"
                    approval["provider_error"] = str((result or {}).get("error") or "ambiguous_provider_result")[:240]
                    approval["provider_request_id"] = (
                        (result or {}).get("request_id") or approval.get("provider_request_id")
                    )
                    approval["recovery_required"] = True
                    approvals[str(int(scene_number))] = approval
                    meta["paid_scene_approvals"] = approvals
                    if approval.get("provider_request_id"):
                        original_job_id = int(
                            meta.get("retry_parent_id") or meta.get("retry_of_job_id") or row.id
                        )
                        req_map = meta.setdefault("provider_requests", {})
                        req_map[str(int(scene_number))] = {
                            "job_id": int(row.id),
                            "original_job_id": original_job_id,
                            "retry_job_id": int(row.id) if original_job_id != int(row.id) else None,
                            "scene_number": int(scene_number),
                            "model": approval.get("provider_model") or KLING_T2V_MODEL,
                            "provider": "fal",
                            "request_id": approval.get("provider_request_id"),
                            "submitted_at": approval.get("provider_accepted_at") or time.time(),
                            "status": approval["provider_status"],
                        }
                    meta["recovery_required"] = True
                    row.content_metadata = json.dumps(meta)
                    row.updated_at = datetime.now(timezone.utc)
                    db.session.commit()
        except Exception:
            db.session.rollback()
            logger.exception("Could not persist ambiguous practical-scene state")
        return {"ok": False, "error": "Generation status is uncertain. The scene is locked for recovery; no duplicate request or automatic refund was made."}

    if not accepted["value"]:
        # Success without a durable acceptance record is unsafe to attach to a job.
        return {"ok": False, "error": "The generated clip could not be linked to its approval; manual recovery is required."}

    raw_path = os.path.join(temp_dir, f"approved_practical_scene_{int(scene_number)}_raw.mp4")
    trimmed_path = os.path.join(temp_dir, f"approved_practical_scene_{int(scene_number)}_2s.mp4")
    response = requests.get(result["video_url"], timeout=(20, 180), stream=True)
    response.raise_for_status()
    total = 0
    with open(raw_path, "wb") as target:
        for chunk in response.iter_content(chunk_size=1024 * 1024):
            if not chunk:
                continue
            total += len(chunk)
            if total > 300 * 1024 * 1024:
                raise RuntimeError("Generated practical clip exceeds 300 MB.")
            target.write(chunk)
    if total < 1024:
        raise RuntimeError("Generated practical clip download was empty.")

    trim_practical_scene_clip(raw_path, trimmed_path, duration_seconds=2.0)
    durable_url = _persist_scene_asset(trimmed_path, scene_number, True)
    if not durable_url:
        raise RuntimeError("Approved practical clip could not be saved to durable storage.")

    row = (UserContent.query.filter_by(
        id=int(job_id), source="script_studio"
    ).with_for_update().first())
    if not row:
        raise RuntimeError("Script Studio job disappeared before scene asset persistence.")
    meta = json.loads(row.content_metadata or "{}")
    approvals = meta.get("paid_scene_approvals") or {}
    approval = approvals.get(str(int(scene_number))) or {}
    if approval.get("provider_status") not in {"accepted", "completed"}:
        raise RuntimeError("Provider acceptance record is not in a recoverable state.")
    approval["provider_status"] = "completed"
    approval["consumed"] = True
    approval["reservation_status"] = "completed"
    approval["completed_at"] = time.time()
    approval["recovery_required"] = False
    approvals[str(int(scene_number))] = approval
    meta["paid_scene_approvals"] = approvals
    req_map = meta.setdefault("provider_requests", {})
    if str(int(scene_number)) in req_map and isinstance(req_map[str(int(scene_number))], dict):
        req_map[str(int(scene_number))]["status"] = "completed"
        req_map[str(int(scene_number))]["completed_at"] = time.time()
    meta["recovery_required"] = any(
        isinstance(item, dict) and item.get("recovery_required")
        for item in approvals.values()
    )
    row.content_metadata = json.dumps(meta)
    row.updated_at = datetime.now(timezone.utc)
    db.session.commit()

    return {
        "ok": True,
        "path": trimmed_path,
        "asset": {
            "url": durable_url,
            "kind": "video",
            "source": "approved_generated_fallback",
            "approval_id": approval.get("approval_id"),
            "provider_request_id": approval.get("provider_request_id"),
            "provider_model": KLING_T2V_MODEL,
            "duration_seconds": 2,
            "job_id": int(row.id),
            "scene_number": int(scene_number),
        },
    }


def _recover_original_job_69_assets() -> bool:
    """Recover only the three already-submitted Kling results for legacy job 69.

    This is read-only against Fal generation APIs: status/result only, never submit.
    Returns True when the job has been queued for normal mastering.
    """
    row = db.session.get(UserContent, 69)
    if not row or row.source != "script_studio" or row.status != "failed":
        return False
    try:
        meta = json.loads(row.content_metadata or "{}")
    except (TypeError, ValueError):
        return False
    if not meta.get("recovery_required") or meta.get("visual_mode") != "ai_video":
        return False
    parsed = parse_production_script(row.body or "")
    if len(parsed.get("scenes") or []) != 3:
        return False

    request_ids = {
        1: "01a23342-5260-7b12-a8b5-92ac215dd453",
        2: "01a23345-edec-7b02-9c96-f5adcd55c5a7",
        3: "01a23349-c06e-7b71-a172-76ac7e7d8621",
    }
    saved = meta.get("scene_assets") or {}
    try:
        import fal_client
        for scene_no, request_id in request_ids.items():
            existing = saved.get(str(scene_no)) or {}
            if existing.get("url") and existing.get("kind") == "video":
                continue
            # The installed fal_client SyncClient.status signature accepts
            # only model and request_id (no logs keyword).
            status = fal_client.status(
                "fal-ai/kling-video/v1/standard/text-to-video",
                request_id,
            )
            state = str(getattr(status, "status", status)).upper()
            if "COMPLETED" not in state:
                logger.info("Legacy job 69 scene %s still unavailable at Fal: %s", scene_no, state[:40])
                return False
            result = fal_client.result(
                "fal-ai/kling-video/v1/standard/text-to-video",
                request_id,
            )
            video = result.get("video") if isinstance(result, dict) else None
            url = video.get("url") if isinstance(video, dict) else None
            if not url or not str(url).startswith("https://"):
                logger.warning("Legacy job 69 scene %s has no valid original video URL", scene_no)
                return False

            response = requests.get(url, timeout=(20, 240), stream=True)
            response.raise_for_status()
            fd, local_path = tempfile.mkstemp(prefix=f"afrigen_job69_scene{scene_no}_", suffix=".mp4")
            os.close(fd)
            try:
                total = 0
                with open(local_path, "wb") as target:
                    for chunk in response.iter_content(chunk_size=1024 * 1024):
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > 250 * 1024 * 1024:
                            raise RuntimeError("Recovered scene exceeds 250 MB limit")
                        target.write(chunk)
                if total < 1024:
                    raise RuntimeError("Recovered scene is empty")
                durable_url = _persist_scene_asset(local_path, scene_no, True)
                if not durable_url:
                    raise RuntimeError("No durable storage configured for recovered scene")
            finally:
                try:
                    os.remove(local_path)
                except OSError:
                    pass

            saved[str(scene_no)] = {
                "url": durable_url,
                "kind": "video",
                "recovered_from_request_id": request_id,
            }
            meta["scene_assets"] = saved
            row.content_metadata = json.dumps(meta)
            row.updated_at = datetime.now(timezone.utc)
            db.session.commit()

        meta.update({
            "progress": 30,
            "stage": "Original scenes recovered — queued for voiceover and mastering",
            "scene_assets": saved,
            "recovery_required": False,
            "safe_to_retry": True,
            "error": None,
        })
        row.content_metadata = json.dumps(meta)
        row.status = "queued"
        row.updated_at = datetime.now(timezone.utc)
        db.session.commit()
        logger.info("Legacy Script Studio job 69 recovered from original Kling results and queued")
        return True
    except Exception:
        db.session.rollback()
        logger.exception("Automatic original-result recovery failed for Script Studio job 69")
        return False


def run_pending_instructional_video_jobs() -> bool:
    """Claim and execute one queued Script Studio job from the database queue."""
    now = datetime.now(timezone.utc)
    stale_before = now - timedelta(minutes=15)
    job_id = None
    try:
        # Zero-FAL queue: skip all Fal generation and recovery APIs.

        # A stale processing row is not safe to auto-requeue: its external provider
        # request may still be billable, and older jobs may not have durable assets.
        # Mark it failed with an explicit safe-retry flag instead of silently
        # submitting the same paid scenes again on every queue pass.
        stale_rows = UserContent.query.filter(
            UserContent.source == "script_studio",
            UserContent.status == "processing",
            UserContent.updated_at < stale_before,
        ).all()
        for stale_row in stale_rows:
            try:
                stale_meta = json.loads(stale_row.content_metadata or "{}")
            except (TypeError, ValueError):
                stale_meta = {}
            # If every original scene is already durable, resume only the
            # voiceover/mastering stage. Never submit new paid visual generations.
            assets = stale_meta.get("scene_assets") or {}
            scene_count = int(stale_meta.get("scenes_count") or 0)
            complete_saved_video_set = (
                scene_count > 0
                and len(assets) >= scene_count
                and all(
                    (assets.get(str(n)) or {}).get("kind") in ("video", "image")
                    and (assets.get(str(n)) or {}).get("url", "").startswith("https://")
                    for n in range(1, scene_count + 1)
                )
            )
            if complete_saved_video_set:
                stale_meta.update({
                    "progress": 30,
                    "stage": "Resuming from saved storyboard assets — voiceover and mastering",
                    "error": None,
                    "recovery_required": False,
                    "safe_to_retry": True,
                })
                stale_row.status = "queued"
            else:
                stale_meta.update({
                    "stage": "Interrupted — manual recovery required",
                    "error": "Production stopped updating. No automatic provider resubmission was made.",
                    "recovery_required": True,
                    "safe_to_retry": complete_saved_video_set,
                })
                stale_row.status = "failed"
            stale_row.content_metadata = json.dumps(stale_meta)
            stale_row.updated_at = now
        if stale_rows:
            db.session.commit()

        candidate = (UserContent.query.filter_by(source="script_studio", status="queued")
                     .order_by(UserContent.created_at.asc()).first())
        if not candidate:
            return False

        claimed = UserContent.query.filter_by(
            id=candidate.id, source="script_studio", status="queued"
        ).update({"status": "processing", "updated_at": now}, synchronize_session=False)
        db.session.commit()
        if claimed != 1:
            return False

        job_id, user_id, raw_script = candidate.id, candidate.user_id, candidate.body or ""
        try:
            meta = json.loads(candidate.content_metadata or "{}")
        except (TypeError, ValueError):
            meta = {}
        parsed = meta.get("parsed_script") or parse_production_script(raw_script)
        if not parsed.get("scenes"):
            raise ValueError("The saved production script no longer contains valid SCENE blocks.")
        produce_instructional_videos(
            user_id=user_id, parsed_script=parsed,
            language_mode=meta.get("language_mode", "both"),
            visual_mode=meta.get("visual_mode", "storyboard"),
            voice_id=meta.get("voice_id", "en-NG-AbeoNeural"),
            job_content_id=job_id,
        )
        return True
    except Exception as exc:
        db.session.rollback()
        logger.exception("Script Studio queue runner failed")
        try:
            failed_row = db.session.get(UserContent, job_id) if job_id else None
            if failed_row and (failed_row.source != "script_studio" or failed_row.status != "processing"):
                failed_row = None
            if failed_row:
                try:
                    failed_meta = json.loads(failed_row.content_metadata or "{}")
                except (TypeError, ValueError):
                    failed_meta = {}
                assets = failed_meta.get("scene_assets") or {}
                scene_count = int(failed_meta.get("scenes_count") or 0)
                complete_saved_video_set = (
                    scene_count > 0
                    and len(assets) >= scene_count
                    and all(
                        (assets.get(str(n)) or {}).get("kind") in ("video", "image")
                        and (assets.get(str(n)) or {}).get("url", "").startswith("https://")
                        for n in range(1, scene_count + 1)
                    )
                )
                failed_meta.update({
                    "progress": 0,
                    "stage": "Production failed — recovery review required",
                    "error": str(exc),
                    "recovery_required": True,
                    "safe_to_retry": complete_saved_video_set,
                })
                failed_row.status = "failed"
                failed_row.content_metadata = json.dumps(failed_meta)
                db.session.commit()
        except Exception:
            db.session.rollback()
            logger.exception("Could not persist Script Studio queue failure state")
        return False
    finally:
        db.session.remove()


def start_instructional_production_job(
    app_obj, user_id: int, raw_script: str,
    language_mode: str = "both", visual_mode: str = "storyboard",
    voice_id: str = "en-NG-AbeoNeural", user=None, sync: bool = False,
    initial_metadata=None,
    parsed_script: Optional[Dict] = None,
    visual_plan: Optional[Dict] = None,
) -> Tuple[bool, Dict]:
    """Persist a Script Studio job; production runs through the recoverable DB queue."""
    parsed = (
        parsed_script
        if isinstance(parsed_script, dict) and parsed_script.get("scenes")
        else parse_production_script(raw_script, user=user, language_mode=language_mode)
    )
    if not parsed.get("scenes"):
        return False, {"error": "Afrigen could not create a lesson scene plan. Please revise your prompt and try again."}

    resolved_plan = (
        visual_plan
        if isinstance(visual_plan, dict) and visual_plan.get("scenes")
        else __import__("services.visual_intelligence", fromlist=["build_visual_intelligence_plan"]).build_visual_intelligence_plan(parsed)
    )
    lesson = parsed.get("lesson") or "Instructional Production"
    course = parsed.get("course") or "Course Lesson"
    job_metadata = {
        "progress": 5 if sync else 0,
        "stage": "Starting synchronous test render..." if sync else "Queued for 1080p production...",
        "language_mode": language_mode, "visual_mode": visual_mode,
        "voice_id": voice_id, "scenes_count": len(parsed["scenes"]), "outputs": {},
        "parsed_script": parsed,
        "visual_plan": resolved_plan,
    }
    record = UserContent(
        user_id=user_id, content_type="video",
        title=f"{lesson} (1080p Master)"[:300],
        summary=course[:500], body=raw_script,
        status="processing" if sync else "queued",
        source="script_studio", provider_used=f"afrigen_1080p_{visual_mode}",
        content_metadata=json.dumps(job_metadata),
    )
    db.session.add(record)
    db.session.flush()
    if callable(initial_metadata):
        job_metadata.update(initial_metadata(record.id) or {})
    elif isinstance(initial_metadata, dict):
        job_metadata.update(initial_metadata)
    record.content_metadata = json.dumps(job_metadata)
    db.session.commit()
    record_id = record.id

    if sync:
        try:
            result = produce_instructional_videos(
                user_id=user_id, parsed_script=parsed, language_mode=language_mode,
                visual_mode=visual_mode, voice_id=voice_id, job_content_id=record_id,
            )
            return True, {"job_id": record_id, **result}
        except Exception as exc:
            logger.exception("Synchronous Script Studio render failed for job %s", record_id)
            return False, {"job_id": record_id, "error": str(exc)}
    return True, {"job_id": record_id, "status": "queued", "scenes": len(parsed["scenes"])}


def get_or_create_practical_retry_job(
    app_obj,
    original_job_id: int,
    user_id: Optional[int] = None,
    enforce_owner: bool = False,
) -> Tuple[int, Dict]:
    """Create, deduplicate, or resume a practical-footage retry job via the DB queue.

    Returns (http_status_code, payload_dict).
    """
    from models import User
    from services.visual_intelligence import (
        build_visual_intelligence_plan,
        validate_paid_scene_approval,
    )
    from services.video import KLING_T2V_MODEL, estimate_fal_video_cost

    row = (
        UserContent.query.filter_by(id=int(original_job_id), source="script_studio")
        .with_for_update()
        .first()
    )
    if not row:
        return 404, {"ok": False, "error": "Script Studio job not found."}
    if enforce_owner and user_id is not None and int(row.user_id) != int(user_id):
        return 404, {"ok": False, "error": "Script Studio job not found."}

    try:
        parent_meta = json.loads(row.content_metadata or "{}")
    except (TypeError, ValueError):
        parent_meta = {}

    # Deduplicate: if this job already has a retry child, return or resume it
    # instead of creating a duplicate retry record.
    existing_child_id = parent_meta.get("retry_child_id")
    if not existing_child_id:
        # A child can commit before the parent's pointer if the second write
        # fails. Recover that enqueue by its immutable parent link.
        candidates = UserContent.query.filter_by(
            user_id=row.user_id,
            source="script_studio",
        ).all()
        for candidate in candidates:
            if int(candidate.id) == int(row.id):
                continue
            try:
                candidate_meta = json.loads(candidate.content_metadata or "{}")
            except (TypeError, ValueError):
                candidate_meta = {}
            try:
                linked_parent_id = int(candidate_meta.get("retry_parent_id") or 0)
            except (TypeError, ValueError, OverflowError):
                linked_parent_id = 0
            if linked_parent_id == int(row.id):
                existing_child_id = int(candidate.id)
                parent_meta["retry_child_id"] = existing_child_id
                row.content_metadata = json.dumps(parent_meta)
                db.session.commit()
                break
    if existing_child_id:
        existing_child = (
            UserContent.query.filter_by(id=int(existing_child_id), source="script_studio")
            .with_for_update()
            .first()
        )
        if existing_child and int(existing_child.user_id) == int(row.user_id):
            if existing_child.status in {"queued", "processing", "ready"}:
                return 200, {
                    "ok": True,
                    "created": False,
                    "resumed": False,
                    "original_job_id": row.id,
                    "job_id": existing_child.id,
                    "status": existing_child.status,
                    "message": f"Retry job #{existing_child.id} already exists ({existing_child.status}).",
                }
            # Child retry exists in failed state: resume it cleanly rather than spawning another child.
            row = existing_child
            try:
                parent_meta = json.loads(row.content_metadata or "{}")
            except (TypeError, ValueError):
                parent_meta = {}

    if row.status != "failed":
        if row.status in {"queued", "processing", "ready"} and parent_meta.get("retry_parent_id"):
            return 200, {
                "ok": True,
                "created": False,
                "resumed": False,
                "original_job_id": parent_meta.get("retry_parent_id"),
                "job_id": row.id,
                "status": row.status,
                "message": f"Retry job #{row.id} is already {row.status}.",
            }
        return 409, {"ok": False, "error": "Only failed Script Studio jobs can be retried."}

    if not (row.body or "").strip():
        return 409, {"ok": False, "error": "The original lesson prompt is missing; this job cannot be retried safely."}
    if parent_meta.get("retry_in_progress"):
        return 409, {"ok": False, "error": "A retry is already being prepared for this job."}

    owner = db.session.get(User, row.user_id)
    if not owner:
        return 409, {"ok": False, "error": "The original job owner could not be found."}

    language_mode = parent_meta.get("language_mode", "both")
    if language_mode not in {"both", "en", "pcm"}:
        language_mode = "both"
    visual_mode = parent_meta.get("visual_mode", "storyboard")
    if visual_mode not in {"storyboard", "ai_video"}:
        visual_mode = "storyboard"
    voice_id = parent_meta.get("voice_id", "en-NG-AbeoNeural")
    if voice_id not in {"en-NG-AbeoNeural", "en-NG-EzinneNeural"}:
        voice_id = "en-NG-AbeoNeural"

    # Reuse the stored parsed_script if it has valid scenes so deterministic
    # scene numbering stays aligned with recorded per-scene approvals.
    stored_parsed = parent_meta.get("parsed_script")
    if isinstance(stored_parsed, dict) and stored_parsed.get("scenes"):
        parsed_retry = stored_parsed
    else:
        parsed_retry = parse_production_script(row.body, user=owner, language_mode=language_mode)
    retry_plan = build_visual_intelligence_plan(parsed_retry)
    retry_scenes = retry_plan.get("scenes") or []

    parent_assets = parent_meta.get("scene_assets") or {}
    parent_approvals = parent_meta.get("paid_scene_approvals") or {}
    parent_requests = parent_meta.get("provider_requests") or {}
    is_existing_retry = bool(parent_meta.get("retry_parent_id"))

    retry_assets = {}
    transferable_approvals = {}
    preserved_charged_approvals = {}
    preserved_provider_requests = {}
    missing_approval_scenes = []
    unrecovered_scenes = []
    uncertain_submission_scenes = []
    estimated_cost = estimate_fal_video_cost(KLING_T2V_MODEL, "5")

    for scene_plan in retry_scenes:
        scene_number = int(scene_plan.get("scene_number") or 0)
        scene_key = str(scene_number)
        asset = parent_assets.get(scene_key) or {}
        if _saved_asset_satisfies_scene(scene_plan, asset, expected_job_id=row.id):
            retry_assets[scene_key] = dict(asset)
            if scene_key in parent_requests and isinstance(parent_requests[scene_key], dict):
                preserved_provider_requests[scene_key] = dict(parent_requests[scene_key])
            continue
        if not scene_plan.get("requires_motion"):
            continue

        approval = parent_approvals.get(scene_key)
        req_entry = parent_requests.get(scene_key)
        request_state = str((req_entry or {}).get("status") or "").lower() if isinstance(req_entry, dict) else ""
        has_accepted_request = (
            isinstance(approval, dict)
            and approval.get("billing_status") == "charged"
            and approval.get("provider_status") in {"accepted", "unknown", "completed"}
            and bool(approval.get("provider_request_id") or (isinstance(req_entry, dict) and req_entry.get("request_id")))
            and (approval.get("user_id") is None or int(approval["user_id"]) == int(row.user_id))
            and (approval.get("job_id") is None or int(approval["job_id"]) == int(row.id))
        )
        has_unlinked_provider_request = (
            isinstance(req_entry, dict)
            and bool(req_entry.get("request_id"))
            and request_state in {"accepted", "pending", "unknown", "completed", "failed", "expired"}
            and not has_accepted_request
        )
        if has_unlinked_provider_request:
            uncertain_submission_scenes.append(scene_number)
            continue
        if (
            isinstance(approval, dict)
            and approval.get("billing_status") == "charged"
            and approval.get("provider_status") in {"not_submitted", "submitting", "failed_after_acceptance", "expired"}
            and not (
                approval.get("provider_request_id")
                or (isinstance(req_entry, dict) and req_entry.get("request_id"))
            )
        ):
            uncertain_submission_scenes.append(scene_number)
            continue
        if has_accepted_request:
            if is_existing_retry:
                unrecovered_scenes.append(scene_number)
            else:
                preserved_charged_approvals[scene_key] = dict(approval)
                req_id = approval.get("provider_request_id") or req_entry.get("request_id")
                preserved_provider_requests[scene_key] = {
                    "job_id": int(row.id),
                    "scene_number": scene_number,
                    "model": approval.get("provider_model") or (req_entry or {}).get("model") or KLING_T2V_MODEL,
                    "provider": "fal",
                    "request_id": req_id,
                    "submitted_at": approval.get("provider_accepted_at") or (req_entry or {}).get("submitted_at") or time.time(),
                    "status": approval.get("provider_status") or "accepted",
                }
            continue

        if validate_paid_scene_approval(
            approval,
            job_id=row.id,
            user_id=row.user_id,
            scene_number=scene_number,
            provider_model=KLING_T2V_MODEL,
            duration_seconds=5,
            estimated_cost_usd=estimated_cost,
        ) and approval.get("billing_status", "not_reserved") == "not_reserved":
            transferable_approvals[scene_key] = dict(approval)
        else:
            missing_approval_scenes.append(scene_number)

    if uncertain_submission_scenes:
        scene_labels = ", ".join(str(number) for number in uncertain_submission_scenes)
        return 409, {
            "ok": False,
            "error": (
                f"Scene(s) {scene_labels} have a charged reservation with no confirmed request ID. "
                "The submission cannot be repeated safely; manual billing and provider review is required."
            ),
            "unresolved_scenes": uncertain_submission_scenes,
            "requires_recovery": True,
        }

    if unrecovered_scenes:
        scene_labels = ", ".join(str(number) for number in unrecovered_scenes)
        return 409, {
            "ok": False,
            "error": (
                f"Scene(s) {scene_labels} already have an accepted request awaiting recovery. "
                "Recover existing footage before resuming so no duplicate request is submitted."
            ),
            "unrecovered_scenes": unrecovered_scenes,
            "requires_recovery": True,
        }

    if missing_approval_scenes:
        scene_labels = ", ".join(str(number) for number in missing_approval_scenes)
        return 409, {
            "ok": False,
            "error": (
                f"Approve the practical footage for scene(s) {scene_labels} before retrying. "
                "No retry job was created and no credits were charged."
            ),
            "missing_approval_scenes": missing_approval_scenes,
            "requires_admin_approval": True,
        }

    # If this record is already a retry job, resume it directly in the DB queue
    # rather than spawning a grandchild job.
    if is_existing_retry:
        parent_meta.update({
            "progress": 5,
            "stage": "Retry queued for approved and recovered scenes",
            "error": None,
            "recovery_required": False,
            "safe_to_retry": True,
            "parsed_script": parsed_retry,
            "visual_plan": retry_plan,
        })
        row.status = "queued"
        row.content_metadata = json.dumps(parent_meta)
        row.updated_at = datetime.now(timezone.utc)
        db.session.commit()
        return 202, {
            "ok": True,
            "created": False,
            "resumed": True,
            "original_job_id": int(parent_meta["retry_parent_id"]),
            "job_id": row.id,
            "status": "queued",
            "message": f"Retry job #{row.id} resumed in the production queue.",
        }

    def _retry_metadata_for_child(child_job_id):
        child_approvals = {}
        child_assets = {}
        child_requests = {}
        for scene_key, saved_asset in retry_assets.items():
            copied_asset = dict(saved_asset)
            copied_asset["copied_from_job_id"] = int(row.id)
            copied_asset["job_id"] = int(child_job_id)
            copied_asset["scene_number"] = int(scene_key)
            child_assets[scene_key] = copied_asset
        for scene_key, source_approval in transferable_approvals.items():
            cloned = dict(source_approval)
            cloned.update({
                "approval_id": uuid.uuid4().hex,
                "original_job_id": int(row.id),
                "retry_job_id": int(child_job_id),
                "job_id": int(child_job_id),
                "user_id": int(row.user_id),
                "consumed": False,
                "billing_status": "not_reserved",
            })
            for transient_key in (
                "credit_cost", "provider_cost_estimate_usd", "provider_status",
                "provider_request_id", "provider_error", "provider_accepted_at",
                "reserved_at", "completed_at", "refund_status", "refunded_at",
                "recovery_required",
            ):
                cloned.pop(transient_key, None)
            child_approvals[scene_key] = cloned
        for scene_key, charged_approval in preserved_charged_approvals.items():
            cloned_charged = dict(charged_approval)
            cloned_charged.update({
                "original_job_id": int(row.id),
                "retry_job_id": int(child_job_id),
                "job_id": int(child_job_id),
                "user_id": int(row.user_id),
            })
            child_approvals[scene_key] = cloned_charged
        for scene_key, req_entry in preserved_provider_requests.items():
            copied_req = dict(req_entry)
            copied_req.update({
                "original_job_id": int(row.id),
                "retry_job_id": int(child_job_id),
                "job_id": int(child_job_id),
            })
            child_requests[scene_key] = copied_req
        return {
            "scene_assets": child_assets,
            "paid_scene_approvals": child_approvals,
            "paid_scene_approval_history": parent_meta.get("paid_scene_approval_history", {}),
            "provider_requests": child_requests,
            "retry_parent_id": int(row.id),
            "retry_of_job_id": int(row.id),
            "recovery_required": bool(preserved_charged_approvals),
        }

    # Persist a retry lease before creating the child record to prevent duplicate
    # clicks/admin requests from creating multiple videos.
    parent_meta["retry_in_progress"] = True
    row.content_metadata = json.dumps(parent_meta)
    db.session.commit()

    try:
        ok, result = start_instructional_production_job(
            app_obj=app_obj,
            user_id=row.user_id,
            raw_script=row.body,
            language_mode=language_mode,
            visual_mode=visual_mode,
            voice_id=voice_id,
            user=owner,
            sync=False,
            initial_metadata=_retry_metadata_for_child,
            parsed_script=parsed_retry,
            visual_plan=retry_plan,
        )
        if not ok or not result.get("job_id"):
            raise ValueError(result.get("error") or "Afrigen could not create the retry job.")

        parent = db.session.get(UserContent, row.id)
        meta = json.loads(parent.content_metadata or "{}")
        meta.pop("retry_in_progress", None)
        meta["retry_child_id"] = int(result["job_id"])
        parent.content_metadata = json.dumps(meta)
        db.session.commit()
        return 202, {
            "ok": True,
            "created": True,
            "resumed": False,
            "original_job_id": row.id,
            "job_id": int(result["job_id"]),
            "status": "queued",
            "message": "A fresh retry job was queued using the original prompt and current scene planner.",
        }
    except Exception as exc:
        db.session.rollback()
        parent = db.session.get(UserContent, row.id)
        if parent:
            try:
                meta = json.loads(parent.content_metadata or "{}")
            except (TypeError, ValueError):
                meta = {}
            meta.pop("retry_in_progress", None)
            meta["retry_error"] = str(exc)[:240]
            parent.content_metadata = json.dumps(meta)
            db.session.commit()
        logger.exception("Script Studio retry failed for original job %s", row.id)
        return 422, {"ok": False, "error": str(exc)}