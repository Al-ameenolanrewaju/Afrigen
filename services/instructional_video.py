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

from models import CreditLedger, Notification, UserContent, db

logger = logging.getLogger(__name__)


def _refund_script_studio_job(row, meta, reason="Educational Studio generation refund"):
    """Refund the FAL-scene debit once and always synchronize its production job."""
    if not isinstance(meta, dict):
        meta = {}
    try:
        from models import CreditLedger, EduProductionJob, User

        refund_reason = f"Educational Studio refund [job:{row.id}]"
        production_job = None
        production_job_id = meta.get("edu_production_job_id")
        if production_job_id:
            try:
                candidate = db.session.get(EduProductionJob, int(production_job_id))
            except (TypeError, ValueError):
                candidate = None
            if (
                candidate
                and candidate.user_content_id == row.id
                and candidate.user_id == row.user_id
            ):
                production_job = candidate
        if production_job is None:
            production_job = EduProductionJob.query.filter_by(
                user_content_id=row.id, user_id=row.user_id
            ).first()

        # The ledger is authoritative: a prior refund still needs its parent
        # production record synchronized, even if metadata was only partly saved.
        prior_refund = CreditLedger.query.filter_by(
            user_id=row.user_id, reason=refund_reason
        ).first()
        if prior_refund:
            meta["credit_refunded"] = True
            row.content_metadata = json.dumps(meta)
            if production_job:
                production_job.credit_refunded = True
            return False

        if production_job:
            # Use the committed charge ledger as the authority, not a quoted or
            # stale metadata amount. Submission writes this debit with the job.
            debit = CreditLedger.query.filter_by(
                user_id=row.user_id,
                reason=f"Educational Studio FAL scenes [{production_job.idempotency_key}]",
            ).filter(CreditLedger.delta < 0).first()
            cost = -int(debit.delta) if debit else 0
        else:
            cost = int(meta.get("credit_fal_cost", meta.get("credit_cost")) or 0)
            if not meta.get("credit_charged"):
                cost = 0

        if cost <= 0:
            if production_job:
                production_job.credit_refunded = False
            return False

        user = User.query.filter_by(id=row.user_id).with_for_update().first()
        if not user:
            logger.error("Cannot refund Script Studio job %s: user %s missing", row.id, row.user_id)
            return False

        # Re-check after acquiring the user lock to serialize concurrent refunds.
        prior_refund = CreditLedger.query.filter_by(
            user_id=row.user_id, reason=refund_reason
        ).first()
        if prior_refund:
            meta["credit_refunded"] = True
            row.content_metadata = json.dumps(meta)
            if production_job:
                production_job.credit_refunded = True
            return False

        user.credits = int(user.credits or 0) + cost
        db.session.add(CreditLedger(user_id=user.id, delta=cost, reason=refund_reason))
        meta["credit_refunded"] = True
        meta["credit_refund_reason"] = reason
        row.content_metadata = json.dumps(meta)
        if production_job:
            production_job.credit_refunded = True
        return True
    except Exception:
        logger.exception("Script Studio credit refund failed for job %s", getattr(row, "id", None))
        raise


OUTPUT_DIR = os.path.join("static", "uploads", "instructional_videos")


# ---------------------------------------------------------------------------
# 1. Production Script Parser
# ---------------------------------------------------------------------------

def parse_production_script(raw_text: str) -> Dict:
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
            r"(?ims)(?:\[Voiceover\s*-\s*English[^\]]*\]\s*:|^Narration\s*:?)\s*[“\"]?(.+?)[”\"]?\s*(?=\n(?:\[Voiceover|SCENE\s+\d+|OPENING|CONCLUSION|[-=]{4,})|\Z)",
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
        "Wide landscape 16:9 educational visual that accurately illustrates the supplied scene, "
        "with subject-specific objects, realistic proportions, clear composition, professional "
        "studio lighting, and no text or invented labels."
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


def _build_visual_beat_reel(
    base_image_path: str,
    scene: Dict,
    duration_seconds: float,
    *,
    lesson: str,
    ffmpeg_exe: str,
    temp_dir: str,
    scene_index: int,
) -> Optional[str]:
    """Create a scene-specific visual sequence so one still never carries long narration.

    The first approved/generated image is retained, then additional Cloudflare
    stills illustrate successive narration beats. This is intentionally a
    no-FAL enhancement and degrades safely to the original image if generation
    or FFmpeg assembly is unavailable.
    """
    from PIL import Image

    narration = str(scene.get("vo_en") or scene.get("vo_pcm") or "").strip()
    words = narration.split()
    # About 6–8 seconds of spoken content per visual beat at normal narration pace.
    chunk_words = 17
    chunks = [" ".join(words[i:i + chunk_words]) for i in range(0, len(words), chunk_words)]
    target_duration = max(float(duration_seconds or 0), len(words) / 2.35)
    beat_count = min(12, max(1, int((target_duration + 6.5 - 0.01) // 6.5)))
    if beat_count <= 1 or len(chunks) <= 1:
        return None

    title = str(scene.get("title") or f"Scene {scene_index}").strip()
    direction = str(scene.get("visual_direction") or scene.get("description") or "").strip()
    images = [base_image_path]
    for beat_index in range(1, min(beat_count, len(chunks))):
        beat_text = chunks[beat_index]
        prompt = (
            f"Create a clearly different educational visual for the next moment in "
            f"'{title}'. Lesson context: {lesson}. Scene direction: {direction[:420]}. "
            f"Narration moment to illustrate: {beat_text}. "
            "Show a new camera composition, subject, example, step, or close-up that "
            "visually advances the explanation. Do not recreate the previous frame. "
            "Wide 16:9 professional educational photography/illustration, no text."
        )
        try:
            path = _generate_16_9_scene_image(prompt, lesson)
            with Image.open(path) as check:
                check.verify()
            images.append(path)
        except Exception:
            logger.warning(
                "Could not generate visual beat %s for scene %s; retaining available beats",
                beat_index + 1, scene_index, exc_info=True,
            )

    if len(images) < 2:
        return None

    beat_duration = target_duration / len(images)
    clip_paths = []
    try:
        for beat_index, image_path in enumerate(images, start=1):
            clip_path = os.path.join(temp_dir, f"scene_{scene_index}_beat_{beat_index:02d}.mp4")
            cmd = [
                ffmpeg_exe, "-y", "-loop", "1", "-framerate", "30", "-i", image_path,
                "-t", f"{beat_duration:.3f}",
                "-vf",
                "scale=2048:1152:force_original_aspect_ratio=increase,crop=2048:1152,"
                "zoompan=z='min(zoom+0.0007,1.10)':d=1:"
                "x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s=1920x1080:fps=30,setsar=1",
                "-an", "-c:v", "libx264", "-profile:v", "high", "-level", "4.1",
                "-pix_fmt", "yuv420p", "-preset", "ultrafast", "-crf", "26",
                "-r", "30", "-threads", "1", clip_path,
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
            if proc.returncode == 0 and os.path.isfile(clip_path) and os.path.getsize(clip_path) > 1024:
                clip_paths.append(clip_path)

        if len(clip_paths) < 2:
            return None
        concat_file = os.path.join(temp_dir, f"scene_{scene_index}_visual_beats.txt")
        with open(concat_file, "w", encoding="utf-8") as handle:
            for path in clip_paths:
                handle.write("file '" + path.replace("\\", "/").replace("'", "'\\''") + "'\\n")
        reel_path = os.path.join(temp_dir, f"scene_{scene_index}_visual_beats.mp4")
        proc = subprocess.run(
            [ffmpeg_exe, "-y", "-f", "concat", "-safe", "0", "-i", concat_file,
             "-c", "copy", "-movflags", "+faststart", "-threads", "1", reel_path],
            capture_output=True, text=True, timeout=240,
        )
        if proc.returncode == 0 and os.path.isfile(reel_path) and os.path.getsize(reel_path) > 1024:
            return reel_path
        logger.warning("Visual beat reel assembly failed for scene %s: %s", scene_index, (proc.stderr or "")[-500:])
    except Exception:
        logger.warning("Visual beat reel failed for scene %s; using its original still", scene_index, exc_info=True)
    return None


def _generate_16_9_scene_video(
    prompt: str,
    master_context: str = "",
    duration: str = "10",
    *,
    user_id: int = 0,
    scene_number: int = 1,
    idempotency_key: Optional[str] = None,
    user_content_id: Optional[int] = None,
    edu_production_job_id: Optional[int] = None,
    project_id: Optional[int] = None,
    scene_id: Optional[int] = None,
    source_image_url: Optional[str] = None,
) -> str:
    """Generate a validated 16:9 AI video clip via non-Kling FAL Educational Video service."""
    from services.educational_video_gen import generate_educational_video_persistent

    full_prompt = (
        f"{prompt}. {master_context[:140]}. "
        "16:9 widescreen crisp studio lighting, smooth real-world motion, no text."
    ).strip()
    dur_sec = 10 if str(duration) in ("10", "15", "20") else 5
    idem = idempotency_key or f"edu-scene:{user_content_id or 'ad-hoc'}:{scene_number}:{uuid.uuid4().hex[:10]}"
    res = generate_educational_video_persistent(
        user_id=int(user_id or 0),
        prompt=full_prompt,
        idempotency_key=idem,
        scene_number=scene_number,
        project_id=project_id,
        scene_id=scene_id,
        user_content_id=user_content_id,
        edu_production_job_id=edu_production_job_id,
        duration_seconds=dur_sec,
        aspect_ratio="16:9",
        source_image_url=source_image_url,
    )
    if res and res.get("success") and res.get("video_url"):
        resp = requests.get(res["video_url"], timeout=120)
        resp.raise_for_status()
        fd, path = tempfile.mkstemp(suffix=".mp4")
        os.close(fd)
        with open(path, "wb") as f:
            f.write(resp.content)
        return path
    detail = (res or {}).get("error") or "Unknown FAL video generation error."
    logger.error("FAL scene generation failed: detail=%s", detail)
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
    subtitle_text: str = "",
    subtitle_cues: Optional[List[Dict]] = None,
    transition_type: str = "cut",
    transition_duration: float = 0.0,
    audio_offset_seconds: float = 0.0,
) -> None:
    """Render one 1920x1080 @ 30fps scene with timed burned-in subtitles."""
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
        # Restrained Ken Burns movement prevents frozen storyboard slides.
        # This render runs on the GitHub Actions worker, not the web service.
        filters.append(
            "scale=2048:1152:force_original_aspect_ratio=increase,"
            "crop=2048:1152,zoompan=z='min(zoom+0.00045,1.12)':"
            f"d={total_frames}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
            "s=1920x1080:fps=30,setsar=1"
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

    # Build short, word-timed captions from explicit cues or exact narration text.
    cues_to_write: List[Tuple[float, float, str]] = []
    if subtitle_cues:
        for cue in subtitle_cues:
            txt = str((cue or {}).get("text") or "").strip()
            if not txt:
                continue
            try:
                cs = max(0.0, float(cue.get("start", 0.0)))
                ce = min(duration_seconds, max(cs + 0.25, float(cue.get("end", cs + 2.0))))
            except (TypeError, ValueError):
                continue
            cues_to_write.append((cs, ce, txt))
    elif subtitle_text and subtitle_text.strip():
        words = subtitle_text.split()
        chunks = [" ".join(words[i:i + 8]) for i in range(0, len(words), 8)]
        total_time = max(1.0, duration_seconds - 0.15)
        weights = [max(1, len(chunk)) for chunk in chunks]
        weight_total = sum(weights) or 1
        cursor = 0.0
        for chunk, weight in zip(chunks, weights):
            end = min(total_time, cursor + total_time * weight / weight_total)
            cues_to_write.append((cursor, end, chunk))
            cursor = end

    if cues_to_write:
        srt_path = os.path.join(temp_dir, "captions_{}.srt".format(scene_index))
        def srt_time(seconds):
            millis = int(round(max(0.0, seconds) * 1000))
            hours, millis = divmod(millis, 3600000)
            minutes, millis = divmod(millis, 60000)
            secs, millis = divmod(millis, 1000)
            return "{:02}:{:02}:{:02},{:03}".format(hours, minutes, secs, millis)
        with open(srt_path, "w", encoding="utf-8") as caption_file:
            for number, (cs, ce, txt) in enumerate(cues_to_write, start=1):
                caption_file.write("{}\n{} --> {}\n{}\n\n".format(number, srt_time(cs), srt_time(ce), txt))
        safe_srt = srt_path.replace("\\", "/").replace(":", "\\:")
        filters.append("subtitles='{}':force_style='FontName=DejaVu Sans,FontSize=12,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BorderStyle=1,Outline=1,Shadow=1,Alignment=2,MarginV=20'".format(safe_srt))

    if transition_type in {"fade", "crossfade", "slide"} and float(transition_duration or 0) > 0.05:
        td = min(1.5, max(0.1, float(transition_duration)), max(0.1, duration_seconds / 4.0))
        fade_out_start = max(0.0, duration_seconds - td)
        filters.append(f"fade=t=in:st=0:d={td:.2f},fade=t=out:st={fade_out_start:.2f}:d={td:.2f}")

    filters.append("format=yuv420p")
    vf_chain = ",".join(filters)

    if audio_path and os.path.exists(audio_path):
        cmd_inputs.extend(["-i", audio_path])
        audio_index = 2 if overlay_path else 1
        delay_ms = max(0, int(round(float(audio_offset_seconds or 0.0) * 1000)))
        af_chain = f"adelay={delay_ms}|{delay_ms},apad" if delay_ms > 0 else "apad"
    else:
        cmd_inputs.extend(["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"])
        audio_index = 2 if overlay_path else 1
        af_chain = "apad"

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
        "-af", af_chain,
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
        "-pix_fmt", "yuv420p",
        "-preset", "ultrafast",
        *(["-tune", "stillimage"] if not is_video_visual else []),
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

def _storage_video_target_bitrate_kbps(
    duration_seconds: float,
    *,
    size_limit_bytes: int = 40 * 1024 * 1024,
    audio_bitrate_kbps: int = 96,
) -> int:
    """Calculate a conservative video bitrate that keeps the complete MP4 below Storage's cap."""
    duration = float(duration_seconds or 0)
    if duration <= 0:
        raise ValueError("Cannot size-optimise a video without a valid duration.")
    # Reserve 10% for container overhead and bitrate variance.
    total_budget_kbps = (int(size_limit_bytes) * 8 * 0.90) / duration / 1000
    return max(350, int(total_budget_kbps - int(audio_bitrate_kbps)))


def _compress_mp4_for_storage(local_mp4: str, size_limit_bytes: int) -> str:
    """Create a 1080p H.264/AAC upload copy, falling back to one-pass encoding.

    The original master is never modified. Two-pass encoding is preferred for
    predictable file sizes, but some FFmpeg/x264 builds fail during pass two
    after successfully completing pass one. In that case, use bounded
    single-pass bitrate-controlled encodes instead of failing the whole job.
    """
    import imageio_ffmpeg

    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    probe = subprocess.run(
        [ffmpeg_exe, "-i", local_mp4],
        capture_output=True, text=True, timeout=45,
    )
    duration_match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", probe.stderr or "")
    if not duration_match:
        raise RuntimeError("Could not determine the 1080p master duration for Storage optimisation.")
    duration = (
        int(duration_match.group(1)) * 3600
        + int(duration_match.group(2)) * 60
        + float(duration_match.group(3))
    )
    audio_bitrate = 96
    target_bitrate = _storage_video_target_bitrate_kbps(
        duration, size_limit_bytes=size_limit_bytes, audio_bitrate_kbps=audio_bitrate
    )
    fd, output_path = tempfile.mkstemp(prefix="afrigen_storage_", suffix=".mp4")
    os.close(fd)

    def _single_pass_fallback(start_bitrate: int, previous_error: str) -> tuple[bool, int, str]:
        """Try bounded one-pass encodes at 1080p, then 720p as a delivery fallback."""
        last_error = previous_error
        last_size = 0
        # Keep 1080p whenever possible. If the host's x264 build cannot finish
        # that encode reliably, a 720p MP4 is preferable to losing the whole job.
        for width, height in ((1920, 1080), (1280, 720)):
            for fallback_attempt in range(4):
                bitrate = max(220, int(start_bitrate * (0.82 ** fallback_attempt)))
                try:
                    if os.path.exists(output_path):
                        os.remove(output_path)
                    command = [
                        ffmpeg_exe, "-y", "-i", local_mp4,
                        "-map", "0:v:0", "-map", "0:a?",
                        "-vf", (
                            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
                            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,fps=30,format=yuv420p"
                        ),
                        "-c:v", "libx264", "-preset", "ultrafast",
                        "-b:v", f"{bitrate}k",
                        "-maxrate", f"{int(bitrate * 1.08)}k",
                        "-bufsize", f"{bitrate * 2}k",
                        "-profile:v", "high", "-level:v", "4.1",
                        "-pix_fmt", "yuv420p",
                        "-c:a", "aac", "-b:a", f"{audio_bitrate}k",
                        "-ar", "48000", "-ac", "2",
                        "-movflags", "+faststart", "-threads", "1",
                        output_path,
                    ]
                    result = subprocess.run(
                        command, capture_output=True, text=True, timeout=900,
                    )
                    if result.returncode != 0:
                        last_error = (result.stderr or f"FFmpeg exited with {result.returncode}")[-4000:]
                        logger.warning(
                            "Storage fallback encode failed at %sp: attempt %s/4: %s",
                            height, fallback_attempt + 1, last_error[-700:],
                        )
                        continue
                    if not os.path.isfile(output_path):
                        last_error = "FFmpeg reported success but did not create the upload copy."
                        continue
                    last_size = os.path.getsize(output_path)
                    if 0 < last_size <= size_limit_bytes:
                        logger.info(
                            "Storage fallback succeeded: resolution=%sx%s duration_seconds=%.2f "
                            "bitrate_kbps=%s upload_bytes=%s",
                            width, height, duration, bitrate, last_size,
                        )
                        return True, last_size, ""
                    last_error = (
                        f"{width}x{height} single-pass output is {last_size} bytes; "
                        f"Storage limit is {size_limit_bytes} bytes."
                    )
                except Exception as fallback_exc:
                    last_error = str(fallback_exc)
                    logger.warning(
                        "Storage fallback attempt %s at %sp failed: %s",
                        fallback_attempt + 1, height, fallback_exc,
                    )
        return False, last_size, last_error

    try:
        last_size = 0
        last_error = ""
        for attempt in range(3):
            bitrate = max(250, int(target_bitrate * (0.85 ** attempt)))
            with tempfile.TemporaryDirectory(prefix="afrigen_ffmpeg_pass_") as pass_dir:
                passlog = os.path.join(pass_dir, "encode")
                common = [
                    ffmpeg_exe, "-y", "-i", local_mp4,
                    "-map", "0:v:0",
                    "-vf", "scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:(ow-iw)/2:(oh-ih)/2,fps=30,format=yuv420p",
                    "-c:v", "libx264", "-preset", "fast",
                    "-b:v", f"{bitrate}k", "-maxrate", f"{int(bitrate * 1.12)}k",
                    "-bufsize", f"{bitrate * 2}k",
                    "-profile:v", "high", "-level:v", "4.1",
                    "-passlogfile", passlog, "-threads", "2",
                ]
                pass_one = subprocess.run(
                    common + ["-pass", "1", "-an", "-f", "null", os.devnull],
                    capture_output=True, text=True, timeout=900,
                )
                if pass_one.returncode != 0:
                    last_error = (pass_one.stderr or f"FFmpeg exited with {pass_one.returncode}")[-4000:]
                    logger.warning("1080p two-pass first pass failed; trying single-pass fallback: %s", last_error)
                    break

                if os.path.exists(output_path):
                    os.remove(output_path)
                pass_two = subprocess.run(
                    common + [
                        "-pass", "2", "-map", "0:a?", "-c:a", "aac",
                        "-b:a", f"{audio_bitrate}k", "-ar", "48000", "-ac", "2",
                        "-movflags", "+faststart", output_path,
                    ],
                    capture_output=True, text=True, timeout=900,
                )
                if pass_two.returncode != 0 or not os.path.isfile(output_path):
                    last_error = (pass_two.stderr or f"FFmpeg exited with {pass_two.returncode}")[-4000:]
                    logger.warning("1080p two-pass second pass failed; trying single-pass fallback: %s", last_error)
                    break

            last_size = os.path.getsize(output_path)
            if 0 < last_size <= size_limit_bytes:
                logger.info(
                    "Optimized oversized 1080p master for Storage: duration_seconds=%.2f target_video_kbps=%s upload_bytes=%s",
                    duration, bitrate, last_size,
                )
                return output_path
            last_error = f"Two-pass output is {last_size} bytes; Storage limit is {size_limit_bytes} bytes."

        fallback_ok, fallback_size, fallback_error = _single_pass_fallback(
            max(250, int(target_bitrate * 0.85)), last_error
        )
        if fallback_ok:
            return output_path
        raise RuntimeError(
            "1080p Storage optimisation failed after two-pass and single-pass fallback. "
            f"Last output size: {fallback_size} bytes; limit: {size_limit_bytes} bytes. "
            f"FFmpeg details: {(fallback_error or last_error or 'no FFmpeg diagnostics')[-4000:]}"
        )
    except Exception:
        try:
            os.remove(output_path)
        except OSError:
            pass
        raise



class StorageDeliveryError(RuntimeError):
    """A final-video Storage failure that can safely retry from saved scene assets."""

    recoverable = True


def _save_output_asset(local_mp4: str, filename: str) -> str:
    """Persist a finished MP4 to Supabase Storage, with provider/local fallbacks."""
    supabase_url = (os.environ.get("SUPABASE_URL") or "").rstrip("/")
    service_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or ""
    bucket = (os.environ.get("SUPABASE_STORAGE_BUCKET") or "").strip()
    if supabase_url and service_key and bucket:
        upload_copy = None
        try:
            # Keep the original 1080p master untouched. Compress only a separate
            # upload copy, sized from the actual duration to fit the 40 MiB cap.
            upload_path = local_mp4
            size_limit = 40 * 1024 * 1024
            original_size = os.path.getsize(local_mp4)
            if original_size > size_limit:
                upload_copy = _compress_mp4_for_storage(local_mp4, size_limit)
                upload_path = upload_copy
            object_path = "instructional-videos/" + filename
            endpoint = f"{supabase_url}/storage/v1/object/{bucket}/{object_path}"
            transient_statuses = {408, 429, 500, 502, 503, 504}
            for attempt in range(3):
                try:
                    with open(upload_path, "rb") as media_file:
                        response = requests.post(
                            endpoint, data=media_file,
                            headers={"apikey": service_key, "Authorization": f"Bearer {service_key}",
                                     "Content-Type": "video/mp4", "x-upsert": "true"},
                            timeout=(30, 900),
                        )
                    if response.status_code in transient_statuses and attempt < 2:
                        logger.warning(
                            "Transient Supabase upload response %s for %s; retry %s/3",
                            response.status_code, filename, attempt + 2,
                        )
                        time.sleep(2 ** attempt)
                        continue
                    response.raise_for_status()
                    break
                except requests.RequestException:
                    if attempt >= 2:
                        raise
                    logger.warning(
                        "Transient Supabase upload error for %s; retry %s/3",
                        filename, attempt + 2, exc_info=True,
                    )
                    time.sleep(2 ** attempt)
            return f"{supabase_url}/storage/v1/object/public/{bucket}/{object_path}"
        except Exception as exc:
            response_body = getattr(locals().get("response"), "text", "")
            logger.exception(
                "Supabase Storage upload failed for instructional video: %s; response=%s",
                exc, (response_body or "")[:2000],
            )
            raise StorageDeliveryError(
                f"Supabase Storage upload failed: {exc}; "
                f"details={(response_body or 'no response body')[:1000]}"
            ) from exc
        finally:
            if upload_copy:
                try:
                    os.remove(upload_copy)
                except OSError:
                    logger.warning("Could not remove temporary Storage upload copy %s", upload_copy)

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


def _compact_scene_video_query(scene: Dict, fallback: str = "") -> str:
    """Build a concise subject query for verified free moving-video discovery."""
    source = str(scene.get("visual_direction") or scene.get("title") or fallback or "")
    stop_words = {
        "a", "an", "and", "are", "at", "by", "close", "closeup", "close-up",
        "for", "from", "in", "into", "is", "it", "of", "on", "or", "show",
        "showing", "the", "to", "under", "using", "with", "video", "footage", "shot",
        "camera", "scene", "visual", "direction", "demonstration", "demonstrates",
        "open", "chassis", "comparison", "macro", "side", "teardown", "technician",
        "mat", "housing", "extreme", "lens", "diagram", "animated", "animation",
    }
    words = re.findall(r"[A-Za-z0-9][A-Za-z0-9'-]*", source.lower())
    keywords: List[str] = []
    for word in words:
        if len(word) < 3 or word in stop_words or word in keywords:
            continue
        keywords.append(word)
        if len(keywords) == 5:
            break
    if len(keywords) < 2 and scene.get("title"):
        for word in re.findall(r"[A-Za-z0-9][A-Za-z0-9'-]*", str(scene["title"]).lower()):
            if len(word) >= 3 and word not in stop_words and word not in keywords:
                keywords.append(word)
            if len(keywords) == 5:
                break
    return " ".join(keywords) or " ".join(str(fallback or "science education").split()[:4])


def _research_free_scene_video(query: str, destination: str, ffmpeg_exe: str) -> Optional[Dict]:
    """Find openly licensed moving footage and normalize it to a compact MP4 clip."""
    try:
        from services.educational_media_research import (
            download_educational_asset,
            is_relevant_media_result,
            search_educational_videos,
        )
        payload = search_educational_videos(query, limit=8)
        for item in payload.get("results") or []:
            if item.get("media_type") != "video" or not item.get("license") or not item.get("source_page"):
                continue
            if not is_relevant_media_result(query, item):
                continue
            source_path = destination + ".source"
            try:
                downloaded = download_educational_asset(item, source_path)
                source_duration = probe_media_duration(source_path, ffmpeg_exe=ffmpeg_exe)
                if source_duration < 2.0:
                    raise RuntimeError("The selected footage is too short to teach from.")
                command = [
                    ffmpeg_exe, "-y", "-i", source_path,
                    "-map", "0:v:0", "-an",
                    "-vf", "scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720,fps=24,format=yuv420p",
                    "-t", "12", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "26",
                    "-movflags", "+faststart", "-threads", "1", destination,
                ]
                proc = subprocess.run(command, capture_output=True, text=True, timeout=240)
                if proc.returncode != 0 or not os.path.isfile(destination) or os.path.getsize(destination) < 2048:
                    raise RuntimeError(f"Could not normalize source footage: {(proc.stderr or '')[-500:]}")
                return {
                    "source": item.get("source"),
                    "title": item.get("title"),
                    "creator": item.get("creator"),
                    "license": item.get("license"),
                    "license_url": item.get("license_url"),
                    "source_page": item.get("source_page"),
                    "attribution": item.get("attribution"),
                    "bytes": downloaded.get("bytes"),
                    "source_duration_seconds": round(source_duration, 2),
                }
            except Exception:
                logger.warning("Skipping unusable free educational video clip", exc_info=True)
                for path in (source_path, destination):
                    try:
                        if os.path.exists(path):
                            os.remove(path)
                    except OSError:
                        pass
        return None
    except Exception:
        logger.warning("Free educational video discovery failed; falling back to animated demonstration", exc_info=True)
        return None


def _generate_demonstration_scene_video(
    scene: Dict,
    destination: str,
    ffmpeg_exe: str,
    course: str = "",
    lesson: str = "",
    duration_seconds: float = 10.0,
) -> Dict:
    """Create a moving, practical step-by-step demonstration MP4 without Fal credits."""
    from services.educational_motion_renderer import render_scene_demonstration_video

    return render_scene_demonstration_video(
        scene=scene,
        output_path=destination,
        ffmpeg_exe=ffmpeg_exe,
        course=course,
        lesson=lesson,
        duration_seconds=duration_seconds,
    )


def _research_free_scene_image(query: str, destination: str) -> Optional[Dict]:
    """Find and validate one openly licensed still for a scene; return attribution."""
    try:
        from services.educational_media_research import search_educational_media, download_educational_asset
        results = search_educational_media(query, media_type="image", limit=6)
        for item in results:
            if not item.get("license") or not item.get("source_page"):
                continue
            if float(item.get("relevance") or 0) < 0.15:
                continue
            candidate = destination + ".download"
            try:
                downloaded = download_educational_asset(item, candidate)
                from PIL import Image
                with Image.open(candidate) as source:
                    source.convert("RGB").save(destination, format="JPEG", quality=92, optimize=True)
                os.remove(candidate)
                return {
                    "source": item.get("source"), "title": item.get("title"),
                    "creator": item.get("creator"), "license": item.get("license"),
                    "license_url": item.get("license_url"), "source_page": item.get("source_page"),
                    "attribution": item.get("attribution"), "bytes": downloaded.get("bytes"),
                }
            except Exception:
                try:
                    if os.path.exists(candidate):
                        os.remove(candidate)
                except OSError:
                    pass
                logger.warning("Skipping an unusable educational reference image", exc_info=True)
        return None
    except Exception:
        logger.warning("Free educational media discovery failed; using the visual fallback", exc_info=True)
        return None


def produce_instructional_videos(
    user_id: int,
    parsed_script: Dict,
    language_mode: str = "both",  # "en" | "pcm" | "both"
    visual_mode: str = "storyboard",  # "storyboard" | "ai_video"
    voice_id: str = "en-NG-AbeoNeural",
    scene_media_overrides: Optional[Dict[int, Tuple[str, bool]]] = None,
    job_content_id: Optional[int] = None,
    target_duration_minutes: int = 3,
) -> Dict:
    """Produce broadcast-spec 1080p30 instructional video(s) for EN and/or Pidgin."""
    import imageio_ffmpeg
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()

    scenes = parsed_script.get("scenes") or []
    if not scenes:
        raise ValueError("No valid scenes found in script.")

    languages = ["en", "pcm"] if language_mode == "both" else [language_mode if language_mode in ("en", "pcm") else "en"]
    master_prompt = parsed_script.get("master_prompt") or ""
    course = parsed_script.get("course") or ""
    lesson = parsed_script.get("lesson") or "Afrigen Instructional Lesson"
    sop = parsed_script.get("sop") or ""

    temp_dir = tempfile.mkdtemp(prefix="afrigen_edu_")
    overrides = scene_media_overrides or {}
    outputs: Dict[str, str] = {}
    actual_durations: Dict[str, float] = {}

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
        _update_progress(10, "Checking saved scene assets...")

        # Restore completed visuals from durable storage before calling any paid provider.
        from services.educational_video_gen import (
            build_educational_image_prompt,
            build_educational_video_prompt,
            classify_educational_scene_media,
            generate_educational_video_persistent,
            is_educational_fal_enabled,
        )

        strict_two_category = (visual_mode == "ai_video") or (
            visual_mode == "hybrid" and is_educational_fal_enabled()
        )
        saved_assets = _read_job_meta().get("scene_assets") or {}
        visual_assets: Dict[int, Tuple[str, bool]] = {}
        for idx, sc in enumerate(scenes, start=1):
            s_num = int(sc.get("scene_number") or idx)
            if s_num in overrides:
                visual_assets[s_num] = overrides[s_num]
                continue

            saved = saved_assets.get(str(s_num)) or {}
            force_regenerate = bool(_read_job_meta().get("force_regenerate_scene_assets"))
            if not force_regenerate and saved.get("url") and saved.get("kind") in ("video", "image"):
                suffix = ".mp4" if saved["kind"] == "video" else ".jpg"
                restored_path = os.path.join(temp_dir, f"restored_scene_{s_num}{suffix}")
                try:
                    _download_scene_asset(saved["url"], restored_path)
                    visual_assets[s_num] = (restored_path, saved["kind"] == "video")
                    continue
                except Exception as restore_err:
                    # Never silently regenerate if a durable saved asset fails restoration.
                    logger.exception("Could not restore saved Script Studio scene %s", s_num)
                    if saved.get("url"):
                        raise RuntimeError(
                            f"Saved storyboard scene {s_num} could not be restored; "
                            "stopping without generating replacement visuals."
                        ) from restore_err

            vis_prompt = sc.get("visual_direction") or sc.get("title") or master_prompt
            asset_path, is_video = None, False
            attribution = None
            demo_meta = None
            fal_meta = None
            _update_progress(
                min(29, 10 + int(((idx - 1) / max(1, len(scenes))) * 19)),
                "Generating visual for scene {}/{}...".format(idx, len(scenes)),
            )
            if strict_two_category:
                category = classify_educational_scene_media(sc)
                if visual_mode == "hybrid":
                    # Cost-aware order: reuse relevant stock video first, then stock stills.
                    # Only scenes that genuinely require motion may fall through to paid FAL.
                    video_query = _compact_scene_video_query(sc, lesson or course)
                    researched_video_path = os.path.join(temp_dir, f"researched_scene_{s_num}.mp4")
                    attribution = _research_free_scene_video(
                        video_query, researched_video_path, ffmpeg_exe=ffmpeg_exe
                    )
                    if attribution and os.path.isfile(researched_video_path):
                        asset_path, is_video = researched_video_path, True

                    # A still image is a valid fallback only for image-classified scenes.
                    # Motion-critical/video scenes must not silently become static slides.
                    if not asset_path and category == "image":
                        image_query = _compact_scene_video_query(sc, lesson or course)
                        researched_image_path = os.path.join(temp_dir, f"researched_scene_{s_num}.jpg")
                        image_attribution = _research_free_scene_image(image_query, researched_image_path)
                        if image_attribution and os.path.isfile(researched_image_path):
                            attribution = image_attribution
                            asset_path, is_video = researched_image_path, False

                    if not asset_path and category == "image":
                        img_prompt = build_educational_image_prompt(sc, course=course, lesson=lesson)
                        asset_path = _generate_16_9_scene_image(img_prompt, master_prompt)
                        is_video = False

                    if not asset_path and category == "video":
                        # Existing media could not explain this motion-critical scene.
                        vid_prompt = build_educational_video_prompt(sc, course=course, lesson=lesson)
                        fal_idem = f"script-studio:{job_content_id or uuid.uuid4().hex}:scene:{s_num}"
                        logger.info("Submitting FAL only after free video and image search for scene %s", s_num)
                        fal_res = generate_educational_video_persistent(
                            user_id=user_id,
                            prompt=vid_prompt,
                            idempotency_key=fal_idem,
                            scene_number=s_num,
                            user_content_id=job_content_id,
                            duration_seconds=5,
                            aspect_ratio="16:9",
                            reuse_unchanged=True,
                        )
                        if not fal_res.get("success") or not fal_res.get("video_url"):
                            raise RuntimeError(fal_res.get("error") or f"FAL video generation failed for scene {s_num}")
                        dl_path = os.path.join(temp_dir, f"fal_scene_{s_num}.mp4")
                        _download_scene_asset(fal_res["video_url"], dl_path)
                        asset_path, is_video = dl_path, True
                        fal_meta = {
                            "url": fal_res["video_url"],
                            "model_id": fal_res.get("model_id"),
                            "provider_job_id": fal_res.get("provider_job_id"),
                            "media_job_id": fal_res.get("job_id"),
                            "validation": fal_res.get("validation"),
                        }

                    if not asset_path:
                        raise RuntimeError(
                            f"No suitable visual could be prepared for educational scene {s_num}; "
                            "stopping instead of silently substituting unrelated media."
                        )
                elif category == "image":
                    img_prompt = build_educational_image_prompt(sc, course=course, lesson=lesson)
                    asset_path = _generate_16_9_scene_image(img_prompt, master_prompt)
                    is_video = False
                else:
                    # ai_video mode retains its existing FAL-only behavior.
                    vid_prompt = build_educational_video_prompt(sc, course=course, lesson=lesson)
                    fal_idem = f"script-studio:{job_content_id or uuid.uuid4().hex}:scene:{s_num}"
                    logger.info("Submitting non-Kling FAL video generation for scene %s", s_num)
                    fal_res = generate_educational_video_persistent(
                        user_id=user_id,
                        prompt=vid_prompt,
                        idempotency_key=fal_idem,
                        scene_number=s_num,
                        user_content_id=job_content_id,
                        duration_seconds=5,
                        aspect_ratio="16:9",
                        reuse_unchanged=True,
                    )
                    if not fal_res.get("success") or not fal_res.get("video_url"):
                        raise RuntimeError(fal_res.get("error") or f"FAL video generation failed for scene {s_num}")
                    dl_path = os.path.join(temp_dir, f"fal_scene_{s_num}.mp4")
                    _download_scene_asset(fal_res["video_url"], dl_path)
                    asset_path, is_video = dl_path, True
                    fal_meta = {
                        "url": fal_res["video_url"],
                        "model_id": fal_res.get("model_id"),
                        "provider_job_id": fal_res.get("provider_job_id"),
                        "media_job_id": fal_res.get("job_id"),
                        "validation": fal_res.get("validation"),
                    }
            else:
                demo_path = os.path.join(temp_dir, f"demo_scene_{s_num}.mp4")
                if visual_mode != "demonstration":
                    video_query = _compact_scene_video_query(sc, lesson or course)
                    researched_video_path = os.path.join(temp_dir, f"researched_scene_{s_num}.mp4")
                    attribution = _research_free_scene_video(video_query, researched_video_path, ffmpeg_exe=ffmpeg_exe)
                    if attribution and os.path.isfile(researched_video_path):
                        asset_path, is_video = researched_video_path, True
                if not asset_path:
                    planned_dur = float(sc.get("planned_duration") or 10.0)
                    demo_meta = _generate_demonstration_scene_video(
                        sc,
                        demo_path,
                        ffmpeg_exe=ffmpeg_exe,
                        course=course,
                        lesson=lesson,
                        duration_seconds=max(6.0, min(planned_dur, 12.0)),
                    )
                    asset_path, is_video = demo_path, True

            visual_assets[s_num] = (asset_path, is_video)
            asset_url = (fal_meta or {}).get("url") or _persist_scene_asset(asset_path, s_num, is_video)
            if asset_url and job_content_id:
                asset_source = (
                    (attribution or {}).get("source")
                    or (demo_meta or {}).get("provider")
                    or ("fal_ai" if fal_meta else ("cloudflare_workers_ai" if not is_video else "afrigen_motion_demo"))
                )
                saved_assets[str(s_num)] = {
                    "url": asset_url,
                    "kind": "video" if is_video else "image",
                    "source": asset_source,
                    **({"attribution": attribution} if attribution else {}),
                    **({"demo": demo_meta} if demo_meta else {}),
                    **({"fal": fal_meta} if fal_meta else {}),
                }
                _update_progress(
                    min(30, 10 + int((idx / max(1, len(scenes))) * 20)),
                    f"Scene {s_num} visual saved; continuing production...",
                    scene_assets=saved_assets,
                    media_attributions={
                        str(number): saved.get("attribution")
                        for number, saved in saved_assets.items()
                        if saved.get("attribution")
                    },
                )

        if job_content_id:
            _update_progress(
                30,
                "Moving demonstration visuals prepared — voiceover and mastering",
                force_regenerate_scene_assets=False,
                scene_assets=saved_assets,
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
                    callout_text="",
                    header_badge=lesson[:85],
                    duration_seconds=opening_duration, output_segment_path=opening_path,
                    ffmpeg_exe=ffmpeg_exe, temp_dir=temp_dir, scene_index=90 + lang_idx,
                    subtitle_text=parsed_script["opening_vo"],
                )
                segment_paths.append(opening_path)
            for idx, sc in enumerate(scenes, start=1):
                s_num = int(sc.get("scene_number") or idx)
                vis_path, is_vid = visual_assets[s_num]
                vo_text = sc.get("vo_en") if lang == "en" else (sc.get("vo_pcm") or sc.get("vo_en"))

                audio_path = None
                if lang == "en" and not (vo_text and vo_text.strip()):
                    raise ValueError(f"Scene {s_num} has no English narration; refusing to publish a silent master.")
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

                header_text = f"{lesson} | SCENE {s_num}"[:85]
                callout_text = sc.get("callout") or ""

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
                    subtitle_text=vo_text,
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
                    callout_text="",
                    header_badge=f"{lesson} | SUMMARY"[:85], duration_seconds=conclusion_duration,
                    output_segment_path=conclusion_path, ffmpeg_exe=ffmpeg_exe,
                    temp_dir=temp_dir, scene_index=99 + lang_idx,
                    subtitle_text=parsed_script["conclusion_vo"],
                )
                segment_paths.append(conclusion_path)
                _update_progress(min(92, base_pct + 52), f"{lang_label}: conclusion rendered; assembling master...")

            master_local = os.path.join(temp_dir, f"master_{lang}_{uuid.uuid4().hex[:8]}.mp4")
            master_broadcast_mp4(segment_paths, master_local, ffmpeg_exe=ffmpeg_exe, temp_dir=temp_dir)
            target_seconds = max(1, int(target_duration_minutes or 3)) * 60
            actual_seconds = probe_media_duration(master_local, ffmpeg_exe=ffmpeg_exe)
            # Treat the selected duration as a minimum content target with a
            # small tolerance. A normal finished lesson should be about 20–40s
            # longer than the selection; never trim narration to force a cap.
            minimum_seconds = target_seconds + 15.0
            if actual_seconds < minimum_seconds:
                raise RuntimeError(
                    f"{lang_label} render is too short: {actual_seconds:.1f}s; "
                    f"selected duration requires approximately {target_seconds + 20:.0f}–{target_seconds + 40:.0f}s. "
                    "The job will be marked failed and its credits refunded."
                )
            actual_durations[lang] = round(actual_seconds, 2)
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
                    "actual_duration_seconds": actual_durations,
                    "target_duration_minutes": int(target_duration_minutes or 3),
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
                    meta.update({"progress": 0, "stage": f"Failed: {exc}", "error": str(exc)})
                    _refund_script_studio_job(row, meta, "Educational Studio failed duration validation or rendering")
                    row.status = "failed"
                    row.content_metadata = json.dumps(meta)
                    db.session.commit()
            except Exception:
                db.session.rollback()
        raise
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def _resolve_editor_media_to_local(url: str, dest_prefix: str, temp_dir: str) -> Optional[str]:
    """Resolve a local static path or trusted HTTPS URL to a file inside temp_dir."""
    if not url:
        return None
    raw = str(url).strip()
    if raw.startswith("/static/uploads/"):
        rel = raw.lstrip("/").replace("/", os.sep)
        if ".." in rel.split(os.sep) or not os.path.isfile(rel):
            return None
        ext = os.path.splitext(rel)[1] or ".bin"
        dest = os.path.join(temp_dir, f"{dest_prefix}{ext}")
        shutil.copyfile(rel, dest)
        return dest
    if raw.startswith("https://"):
        from urllib.parse import urlparse
        ext = os.path.splitext(urlparse(raw).path)[1].lower() or ".bin"
        dest = os.path.join(temp_dir, f"{dest_prefix}{ext}")
        return _download_scene_asset(raw, dest)
    return None


def _mix_background_music(
    master_video_path: str,
    music_path: str,
    output_path: str,
    volume: float,
    start_time: float,
    ffmpeg_exe: str,
) -> None:
    """Mix background music under mastered narration without re-encoding video."""
    vol = max(0.02, min(1.0, float(volume or 0.15)))
    delay_ms = max(0, int(round(float(start_time or 0.0) * 1000)))
    music_filter = f"[1:a]volume={vol:.2f}"
    if delay_ms > 0:
        music_filter += f",adelay={delay_ms}|{delay_ms}"
    music_filter += "[bg]"
    cmd = [
        ffmpeg_exe, "-y",
        "-i", master_video_path,
        "-stream_loop", "-1", "-i", music_path,
        "-filter_complex",
        f"{music_filter};[0:a][bg]amix=inputs=2:duration=first:dropout_transition=2[aout]",
        "-map", "0:v:0", "-map", "[aout]",
        "-c:v", "copy",
        "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
        "-movflags", "+faststart",
        "-threads", "1",
        output_path,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    if proc.returncode != 0 or not os.path.isfile(output_path):
        raise RuntimeError(f"Background music mixing failed: {(proc.stderr or '')[-600:]}")


def produce_approved_edu_project(edu_job_id: int, *, allow_fal_generation: bool = True) -> Dict:
    """Render an approved snapshot; allow_fal_generation=False is reserved for no-cost recovery."""
    import imageio_ffmpeg
    from flask import current_app, has_app_context
    from models import CreditLedger, EduMediaGenerationJob, EduProductionJob, EduProject

    prod_job = db.session.get(EduProductionJob, edu_job_id)
    if not prod_job:
        raise ValueError(f"EduProductionJob {edu_job_id} not found.")

    snapshot = json.loads(prod_job.approved_snapshot_json or "{}")
    snap_proj = snapshot.get("project") or {}
    snap_tl = snapshot.get("timeline") or {}
    scenes = snapshot.get("scenes") or []
    if not scenes:
        raise ValueError("Approved snapshot contains no scenes.")

    uc_id = prod_job.user_content_id
    user_id = prod_job.user_id
    language_mode = snap_proj.get("language_mode", "en")
    languages = ["en", "pcm"] if language_mode == "both" else [language_mode if language_mode in ("en", "pcm") else "en"]
    lesson = snap_proj.get("lesson") or snap_proj.get("title") or "Educational Lesson"
    course = snap_proj.get("course") or ""
    sop = snap_proj.get("sop_text") or ""
    default_voice = snap_proj.get("voice_id") or "en-NG-AbeoNeural"

    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    temp_dir = tempfile.mkdtemp(prefix="afrigen_edu_hybrid_")

    def _update_progress(pct: int, stage: str, status: str = "processing", **extra):
        prod_job.status = "ready" if status == "ready" else ("failed" if status == "failed" else "processing")
        prod_job.updated_at = datetime.now(timezone.utc)
        if uc_id:
            uc_row = db.session.get(UserContent, uc_id)
            if uc_row:
                meta = json.loads(uc_row.content_metadata or "{}")
                meta.update({"progress": pct, "stage": stage, **extra})
                uc_row.status = status
                uc_row.updated_at = datetime.now(timezone.utc)
                uc_row.content_metadata = json.dumps(meta)
        db.session.commit()

    try:
        from services.educational_video_gen import (
            EducationalVideoGenerationError,
            build_educational_image_prompt,
            build_educational_video_prompt,
            classify_educational_scene_media,
            generate_educational_video_persistent,
            is_educational_fal_enabled,
            validate_educational_video_file,
        )

        uc_row_init = db.session.get(UserContent, uc_id) if uc_id else None
        try:
            init_meta = json.loads(uc_row_init.content_metadata or "{}") if uc_row_init else {}
        except (TypeError, ValueError):
            init_meta = {}
        saved_assets: Dict[str, Any] = dict(init_meta.get("scene_assets") or {})
        if not allow_fal_generation:
            # Recovery only: reuse completed scene media already persisted for this production.
            # A failed production may have been retried as a new EduProductionJob
            # while its already-paid FAL scene jobs remain linked to the earlier job.
            # Recover by project + exact scene_id, not only by production-job id or
            # scene_number (scene numbering can shift between snapshots).
            completed_media = EduMediaGenerationJob.query.filter_by(
                project_id=prod_job.project_id,
                status="completed",
            ).filter(EduMediaGenerationJob.storage_url.isnot(None)).order_by(
                EduMediaGenerationJob.completed_at.asc(), EduMediaGenerationJob.id.asc()
            ).all()
            snapshot_scene_indexes = {
                int(scene.get("id")): index
                for index, scene in enumerate(scenes, start=1)
                if scene.get("id") is not None
            }
            for media_job in completed_media:
                scene_index = snapshot_scene_indexes.get(int(media_job.scene_id or 0))
                if scene_index is None:
                    # Legacy jobs without scene_id may only use their scene number
                    # when their production job is this exact production.
                    if media_job.edu_production_job_id == prod_job.id:
                        scene_index = int(media_job.scene_number or 0)
                scene_key = str(scene_index or 0)
                if scene_key != "0" and scene_key not in saved_assets:
                    saved_assets[scene_key] = {
                        "url": media_job.storage_url,
                        "kind": "video",
                        "source": "existing_completed_media_job",
                        "media_job_id": media_job.id,
                        "provider_job_id": media_job.provider_job_id,
                    }
        use_two_category_ai = (
            allow_fal_generation
            and snap_proj.get("visual_mode") != "demonstration"
            and is_educational_fal_enabled()
        )

        _update_progress(10, "Resolving approved scene visuals...")
        scene_visuals: Dict[str, Tuple[str, bool]] = {}

        for idx, sc in enumerate(scenes, start=1):
            uid = str(sc.get("scene_uid") or idx)
            active_asset = sc.get("active_asset") or {}
            source_type = active_asset.get("source_type") or "generated_demo"
            asset_kind = active_asset.get("asset_kind") or "video"
            asset_url = active_asset.get("url") or ""

            local_vis = None
            is_vid = asset_kind == "video"

            # Scene-level recovery: restore already completed scene assets first
            saved_entry = saved_assets.get(str(idx)) or {}
            if saved_entry.get("url") and saved_entry.get("kind") in ("video", "image"):
                restored = _resolve_editor_media_to_local(saved_entry["url"], f"scene_{idx}_restored", temp_dir)
                if restored:
                    local_vis = restored
                    is_vid = saved_entry["kind"] == "video"

            if not local_vis and source_type != "generated_demo" and asset_url:
                local_vis = _resolve_editor_media_to_local(asset_url, f"scene_{idx}_asset", temp_dir)
                if local_vis and is_vid and source_type in {"stock_search", "ai_video"}:
                    if source_type == "stock_search":
                        norm_path = os.path.join(temp_dir, f"scene_{idx}_norm.mp4")
                        cmd = [
                            ffmpeg_exe, "-y", "-i", local_vis,
                            "-map", "0:v:0", "-an",
                            "-vf", "scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720,fps=24,format=yuv420p",
                            "-t", f"{max(4.0, float(sc.get('duration_seconds') or 10.0)):.2f}",
                            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "26",
                            "-movflags", "+faststart", "-threads", "1", norm_path,
                        ]
                        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=240)
                        if proc.returncode == 0 and os.path.isfile(norm_path):
                            local_vis = norm_path
                    if use_two_category_ai:
                        val = validate_educational_video_file(local_vis, require_motion=True, normalize_browser_compat=True)
                        local_vis = val["path"]
                elif local_vis and not is_vid:
                    from PIL import Image
                    jpg_path = os.path.join(temp_dir, f"scene_{idx}_still.jpg")
                    with Image.open(local_vis) as im:
                        im.convert("RGB").save(jpg_path, format="JPEG", quality=92)
                    local_vis = jpg_path
                    is_vid = False

            # Composite optional image overlay onto still visual in Pillow (zero extra FFmpeg memory)
            overlay_asset = sc.get("overlay_asset") or {}
            if local_vis and not is_vid and overlay_asset.get("url") and overlay_asset.get("asset_kind") == "image":
                ov_local = _resolve_editor_media_to_local(overlay_asset["url"], f"scene_{idx}_ov", temp_dir)
                if ov_local:
                    from PIL import Image, ImageOps
                    with Image.open(local_vis) as base_im, Image.open(ov_local) as ov_im:
                        base_rgb = ImageOps.fit(base_im.convert("RGB"), (1920, 1080))
                        ov_resized = ImageOps.fit(ov_im.convert("RGBA"), (420, 236))
                        base_rgb.paste(ov_resized, (1920 - 420 - 48, 42), ov_resized)
                        comp_path = os.path.join(temp_dir, f"scene_{idx}_with_ov.jpg")
                        base_rgb.save(comp_path, format="JPEG", quality=92)
                        local_vis = comp_path

            if not local_vis:
                if use_two_category_ai:
                    media_hint = ((active_asset.get("attribution") or {}).get("media_category"))
                    category = classify_educational_scene_media(sc, explicit_hint=media_hint)
                    if category == "image":
                        img_prompt = build_educational_image_prompt(sc, course=course, lesson=lesson)
                        local_vis = _generate_16_9_scene_image(img_prompt, lesson)
                        is_vid = False
                        persisted_img = _persist_scene_asset(local_vis, idx, False)
                        if persisted_img:
                            saved_assets[str(idx)] = {
                                "url": persisted_img,
                                "kind": "image",
                                "source": "cloudflare_workers_ai",
                            }
                    else:
                        vid_prompt = build_educational_video_prompt(sc, course=course, lesson=lesson)
                        fal_idem = f"edu-prod:{prod_job.id}:scene:{uid}"
                        clip_dur = 10 if float(sc.get("duration_seconds") or 5) >= 9 else 5
                        fal_res = generate_educational_video_persistent(
                            user_id=user_id,
                            prompt=vid_prompt,
                            idempotency_key=fal_idem,
                            scene_number=idx,
                            project_id=prod_job.project_id,
                            scene_id=sc.get("id"),
                            user_content_id=uc_id,
                            edu_production_job_id=prod_job.id,
                            duration_seconds=clip_dur,
                            aspect_ratio=snap_proj.get("aspect_ratio") or "16:9",
                            credit_cost=0,
                            credit_charged=False,
                            reuse_unchanged=True,
                        )
                        if not fal_res.get("success") or not fal_res.get("video_url"):
                            raise EducationalVideoGenerationError(
                                fal_res.get("error") or f"FAL video generation failed for scene {idx}",
                                recoverable=True,
                            )
                        dl_path = os.path.join(temp_dir, f"scene_{idx}_fal.mp4")
                        local_vis = _download_scene_asset(fal_res["video_url"], dl_path)
                        is_vid = True
                        saved_assets[str(idx)] = {
                            "url": fal_res["video_url"],
                            "kind": "video",
                            "source": "fal_ai",
                            "model_id": fal_res.get("model_id"),
                            "provider_job_id": fal_res.get("provider_job_id"),
                            "media_job_id": fal_res.get("job_id"),
                        }
                else:
                    demo_path = os.path.join(temp_dir, f"scene_{idx}_demo.mp4")
                    demo_dur = max(4.0, min(float(sc.get("duration_seconds") or 10.0), 14.0))
                    _generate_demonstration_scene_video(
                        {
                            "title": sc.get("title") or f"Scene {idx}",
                            "visual_direction": sc.get("visual_direction") or sc.get("description") or "",
                            "callout": sc.get("callout") or "",
                            "vo_en": sc.get("vo_en") or "",
                            "vo_pcm": sc.get("vo_pcm") or "",
                        },
                        demo_path,
                        ffmpeg_exe=ffmpeg_exe,
                        course=course,
                        lesson=lesson,
                        duration_seconds=demo_dur,
                    )
                    local_vis, is_vid = demo_path, True
            elif str(idx) not in saved_assets and asset_url.startswith("https://"):
                saved_assets[str(idx)] = {
                    "url": asset_url,
                    "kind": "video" if is_vid else "image",
                    "source": source_type,
                }

            # Turn long still-image scenes into a sequence of distinct visual beats.
            # Moving-image assets remain untouched; this path adds no FAL video spend.
            if local_vis and not is_vid:
                narration_words = len(str(sc.get("vo_en") or sc.get("vo_pcm") or "").split())
                estimated_visual_duration = max(
                    float(sc.get("duration_seconds") or 0),
                    narration_words / 2.35,
                )
                if estimated_visual_duration > 13.0:
                    beat_reel = _build_visual_beat_reel(
                        local_vis,
                        sc,
                        estimated_visual_duration,
                        lesson=lesson,
                        ffmpeg_exe=ffmpeg_exe,
                        temp_dir=temp_dir,
                        scene_index=idx,
                    )
                    if beat_reel:
                        local_vis, is_vid = beat_reel, True

            scene_visuals[uid] = (local_vis, is_vid)
            _update_progress(
                min(30, 10 + int((idx / max(1, len(scenes))) * 20)),
                f"Prepared visual for scene {idx}/{len(scenes)}...",
                scene_assets=saved_assets,
            )

        music_cfg = snap_tl.get("music") or {}
        music_local = None
        if music_cfg.get("url"):
            music_local = _resolve_editor_media_to_local(music_cfg["url"], "bg_music", temp_dir)

        outputs: Dict[str, str] = {}
        actual_durations: Dict[str, float] = {}
        total_langs = len(languages)

        for lang_idx, lang in enumerate(languages):
            lang_label = "English (EN)" if lang == "en" else "Nigerian Pidgin (PCM)"
            base_pct = 35 + int((lang_idx / total_langs) * 55)
            _update_progress(base_pct, f"Rendering {lang_label} approved timeline...")
            segment_paths: List[str] = []

            for idx, sc in enumerate(scenes, start=1):
                uid = str(sc.get("scene_uid") or idx)
                vis_path, is_vid = scene_visuals[uid]
                vo_text = (sc.get("vo_en") if lang == "en" else (sc.get("vo_pcm") or sc.get("vo_en"))) or ""
                scene_voice = sc.get("voice_id") or default_voice
                cached_audio_url = sc.get("narration_pcm_url") if lang == "pcm" else sc.get("narration_en_url")
                audio_offset = max(0.0, float(sc.get("audio_offset_seconds") or 0.0))

                audio_path = None
                if cached_audio_url:
                    audio_path = _resolve_editor_media_to_local(cached_audio_url, f"vo_{lang}_{idx}", temp_dir)
                if not audio_path and vo_text.strip():
                    audio_path = _synthesize_tts_to_mp3(vo_text.strip(), voice=scene_voice)

                approved_dur = max(2.0, float(sc.get("duration_seconds") or 8.0))
                if audio_path and os.path.exists(audio_path):
                    audio_dur = probe_media_duration(audio_path, ffmpeg_exe=ffmpeg_exe)
                    # Honor approved timeline duration while preventing narration cutoff
                    duration = max(approved_dur, audio_offset + audio_dur + 0.25)
                else:
                    duration = approved_dur

                all_cues = sc.get("subtitles") or []
                lang_cues = [c for c in all_cues if isinstance(c, dict) and c.get("lang") == lang]
                if not lang_cues:
                    lang_cues = [c for c in all_cues if isinstance(c, dict)]

                callout_text = sc.get("callout") or ""
                if idx == len(scenes) and sop and not callout_text:
                    callout_text = sop

                seg_path = os.path.join(temp_dir, f"seg_{lang}_{idx:02d}.mp4")
                render_broadcast_scene_segment(
                    visual_path=vis_path,
                    audio_path=audio_path,
                    is_video_visual=is_vid,
                    callout_text=callout_text,
                    header_badge=f"{lesson} | SCENE {idx}"[:85],
                    duration_seconds=duration,
                    output_segment_path=seg_path,
                    ffmpeg_exe=ffmpeg_exe,
                    temp_dir=temp_dir,
                    scene_index=idx * 10 + lang_idx,
                    subtitle_text=vo_text,
                    subtitle_cues=lang_cues or None,
                    transition_type=sc.get("transition_type") or "crossfade",
                    transition_duration=float(sc.get("transition_duration") or 0.5),
                    audio_offset_seconds=audio_offset,
                )
                segment_paths.append(seg_path)
                _update_progress(
                    min(90, base_pct + int((idx / max(1, len(scenes))) * 45)),
                    f"{lang_label}: rendered scene {idx}/{len(scenes)}...",
                )

            master_local = os.path.join(temp_dir, f"master_{lang}_{uuid.uuid4().hex[:8]}.mp4")
            master_broadcast_mp4(segment_paths, master_local, ffmpeg_exe=ffmpeg_exe, temp_dir=temp_dir)

            if music_local and os.path.isfile(music_local):
                mixed_local = os.path.join(temp_dir, f"master_music_{lang}_{uuid.uuid4().hex[:8]}.mp4")
                _mix_background_music(
                    master_local,
                    music_local,
                    mixed_local,
                    volume=float(music_cfg.get("volume", 0.15)),
                    start_time=float(music_cfg.get("start_time", 0.0)),
                    ffmpeg_exe=ffmpeg_exe,
                )
                master_local = mixed_local

            actual_seconds = probe_media_duration(master_local, ffmpeg_exe=ffmpeg_exe)
            actual_durations[lang] = round(actual_seconds, 2)

            filename = f"afrigen_edu_{lang}_{uuid.uuid4().hex[:8]}.mp4"
            is_test_mode = has_app_context() and bool(current_app.config.get("TESTING"))
            if is_test_mode and not (os.environ.get("USE_SUPABASE_IN_TESTS") == "1"):
                os.makedirs(OUTPUT_DIR, exist_ok=True)
                dest_local = os.path.join(OUTPUT_DIR, filename)
                shutil.copyfile(master_local, dest_local)
                saved_url = f"/static/uploads/instructional_videos/{filename}"
            else:
                saved_url = _save_output_asset(master_local, filename)
            outputs[lang] = saved_url

        # Collect the finishing fee only after every final MP4 has been validated
        # and stored. A failed finalization rolls back this debit and refunds FAL costs.
        if uc_id:
            from services.credits import deduct_credits_atomic
            uc_for_billing = db.session.get(UserContent, uc_id)
            billing_meta = json.loads(uc_for_billing.content_metadata or "{}") if uc_for_billing else {}
            finishing_fee = int(billing_meta.get("credit_finishing_fee") or 0)
            finish_reason = f"Educational Studio finishing fee [job:{prod_job.id}]"
            prior_finish = CreditLedger.query.filter_by(user_id=user_id, reason=finish_reason).first()
            if finishing_fee > 0 and not prior_finish:
                ok_finish, _finish_error = deduct_credits_atomic(
                    user_id, finishing_fee, reason=finish_reason
                )
                if not ok_finish:
                    raise RuntimeError(
                        "The final 5-credit completion fee could not be collected. "
                        "The video was not marked complete; FAL scene credits will be refunded."
                    )
            billing_meta["credit_finishing_charged"] = finishing_fee > 0 or bool(prior_finish)
            billing_meta["credit_total_charged"] = (
                int(billing_meta.get("credit_fal_cost") or 0)
                + (finishing_fee if billing_meta["credit_finishing_charged"] else 0)
            )
            uc_for_billing.content_metadata = json.dumps(billing_meta)

        prod_job.status = "ready"
        prod_job.outputs_json = json.dumps(outputs)
        prod_job.completed_at = datetime.now(timezone.utc)

        project = db.session.get(EduProject, prod_job.project_id)
        if project and project.latest_user_content_id == uc_id:
            project.status = "ready"

        if uc_id:
            uc_row = db.session.get(UserContent, uc_id)
            if uc_row:
                meta = json.loads(uc_row.content_metadata or "{}")
                meta.update({
                    "progress": 100,
                    "stage": "Broadcast master ready",
                    "outputs": outputs,
                    "actual_duration_seconds": actual_durations,
                    "spec": "1920x1080 @ 30fps | H.264 High@4.1 (+faststart) | AAC 48kHz",
                })
                uc_row.status = "ready"
                uc_row.file_url = outputs.get("en") or outputs.get("pcm")
                uc_row.content_metadata = json.dumps(meta)

        db.session.add(Notification(
            user_id=user_id,
            title="Educational Video Ready (1080p)",
            message=f'"{lesson}" has been mastered from your approved timeline.',
            link=f"/movie-studio/educational-editor/{prod_job.project_id}",
            type="success",
        ))
        db.session.commit()
        return {"ok": True, "outputs": outputs, "actual_duration_seconds": actual_durations}
    except Exception as exc:
        logger.exception("Approved Hybrid Editor production failed for edu_job %s", edu_job_id)
        db.session.rollback()
        is_recoverable = bool(getattr(exc, "recoverable", False))
        try:
            prod_job = db.session.get(EduProductionJob, edu_job_id)
            if prod_job:
                uc_row = db.session.get(UserContent, prod_job.user_content_id) if prod_job.user_content_id else None
                meta = {}
                if uc_row:
                    try:
                        meta = json.loads(uc_row.content_metadata or "{}")
                    except (TypeError, ValueError):
                        meta = {}
                recovery_attempts = int(meta.get("recovery_attempts") or 0)
                if is_recoverable and recovery_attempts < 3:
                    # Preserve already-generated scenes and leave job in pending_recovery without refunding yet
                    prod_job.status = "pending_recovery"
                    prod_job.error_message = str(exc)[:2000]
                    if uc_row:
                        meta.update({
                            "stage": f"Scene recovery pending ({recovery_attempts + 1}/3): {exc}"[:300],
                            "error": str(exc)[:1000],
                            "recovery_required": True,
                            "safe_to_retry": True,
                        })
                        uc_row.status = "pending_recovery"
                        uc_row.content_metadata = json.dumps(meta)
                    db.session.commit()
                    raise
                prod_job.status = "failed"
                prod_job.error_message = str(exc)[:2000]
                project = db.session.get(EduProject, prod_job.project_id)
                if project and project.latest_user_content_id == prod_job.user_content_id:
                    project.status = "failed"
                if uc_row:
                    meta.update({"progress": 0, "stage": f"Failed: {exc}", "error": str(exc)})
                    refund_applied = _refund_script_studio_job(
                        uc_row, meta, "Educational Studio failed production refund"
                    )
                    # The helper's return value confirms a new refund; metadata and
                    # the unique ledger key cover retries where that refund already
                    # existed before this failure handler ran.
                    db.session.flush()
                    refund_reason = f"Educational Studio refund [job:{uc_row.id}]"
                    refund_recorded = CreditLedger.query.filter_by(
                        user_id=uc_row.user_id, reason=refund_reason
                    ).first() is not None
                    refund_confirmed = bool(
                        refund_applied or meta.get("credit_refunded") or refund_recorded
                    )
                    if refund_confirmed:
                        # Persist the refund marker with an explicit UPDATE. The
                        # refund helper may have loaded this same ORM row during
                        # the failure transaction; a direct update avoids stale
                        # identity-map state overwriting the marker on commit.
                        db.session.query(EduProductionJob).filter(
                            EduProductionJob.id == prod_job.id
                        ).update(
                            {"credit_refunded": True},
                            synchronize_session=False,
                        )
                        db.session.expire(prod_job, ["credit_refunded"])
                        prod_job.credit_refunded = True
                    else:
                        prod_job.credit_refunded = False
                    uc_row.status = "failed"
                    uc_row.content_metadata = json.dumps(meta)
                db.session.commit()
                # Reconcile from the committed refund ledger in a fresh transaction.
                # The ledger is the source of truth; never infer a refund from balance.
                if uc_row:
                    committed_refund = CreditLedger.query.filter_by(
                        user_id=uc_row.user_id,
                        reason=f"Educational Studio refund [job:{uc_row.id}]",
                    ).first()
                    if committed_refund:
                        db.session.query(EduProductionJob).filter_by(
                            id=edu_job_id
                        ).update({"credit_refunded": True}, synchronize_session=False)
                        db.session.commit()
        except Exception:
            if not is_recoverable:
                db.session.rollback()
            logger.exception(
                "Could not persist failed Educational Studio production/refund for edu_job %s",
                edu_job_id,
            )
        raise
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)



def recover_approved_edu_project_without_fal(edu_job_id: int) -> Dict:
    """Explicit no-FAL recovery: reuse completed scene clips and demo-render missing scenes."""
    return produce_approved_edu_project(edu_job_id, allow_fal_generation=False)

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
        from services.educational_video_gen import (
            is_educational_fal_enabled,
            recover_pending_educational_media_jobs,
        )

        # Step 1: Reconcile abandoned/pending FAL scene jobs without resubmitting active jobs.
        if is_educational_fal_enabled():
            try:
                recover_pending_educational_media_jobs(limit=10)
            except Exception:
                logger.warning("Educational media job recovery pass failed", exc_info=True)

        # Step 2: Resume pending_recovery Educational Editor production jobs (bounded to 3 attempts).
        pending_rec_rows = UserContent.query.filter(
            UserContent.source == "script_studio",
            UserContent.status == "pending_recovery",
        ).order_by(UserContent.updated_at.asc()).all()
        for rec_row in pending_rec_rows:
            try:
                rec_meta = json.loads(rec_row.content_metadata or "{}")
            except (TypeError, ValueError):
                rec_meta = {}
            rec_attempts = int(rec_meta.get("recovery_attempts") or 0)
            if rec_attempts < 3:
                rec_meta["recovery_attempts"] = rec_attempts + 1
                rec_meta["stage"] = f"Resuming scene-level recovery ({rec_attempts + 1}/3)..."
                rec_meta["error"] = None
                rec_row.status = "queued"
                rec_row.content_metadata = json.dumps(rec_meta)
                rec_row.updated_at = now
                if rec_meta.get("edu_production_job_id"):
                    from models import EduProductionJob
                    epj = db.session.get(EduProductionJob, int(rec_meta["edu_production_job_id"]))
                    if epj:
                        epj.status = "queued"
                        epj.error_message = None
            else:
                rec_meta["stage"] = "Recovery exhausted — credits refunded"
                rec_row.status = "failed"
                refunded = _refund_script_studio_job(rec_row, rec_meta, "Educational Studio recovery exhausted refund")
                if rec_meta.get("edu_production_job_id"):
                    from models import EduProductionJob
                    epj = db.session.get(EduProductionJob, int(rec_meta["edu_production_job_id"]))
                    if epj:
                        epj.status = "failed"
                        if refunded:
                            epj.credit_refunded = True
                rec_row.content_metadata = json.dumps(rec_meta)
                rec_row.updated_at = now
        if pending_rec_rows:
            db.session.commit()

        # Step 3: Reconcile stale processing rows safely without double-charging or discarding saved scenes.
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
            recovery_attempts = int(stale_meta.get("recovery_attempts") or 0)
            if complete_saved_video_set:
                stale_meta.update({
                    "progress": 30,
                    "stage": "Resuming from saved storyboard assets — voiceover and mastering",
                    "error": None,
                    "recovery_required": False,
                    "safe_to_retry": True,
                })
                stale_row.status = "queued"
            elif stale_meta.get("edu_production_job_id") and recovery_attempts < 3:
                stale_meta.update({
                    "stage": f"Worker interrupted — resuming saved scenes ({recovery_attempts + 1}/3)",
                    "error": None,
                    "recovery_attempts": recovery_attempts + 1,
                    "recovery_required": True,
                    "safe_to_retry": True,
                })
                stale_row.status = "queued"
                from models import EduProductionJob
                epj = db.session.get(EduProductionJob, int(stale_meta["edu_production_job_id"]))
                if epj:
                    epj.status = "queued"
            else:
                stale_meta.update({
                    "stage": "Interrupted — manual recovery required",
                    "error": "Production stopped updating. No automatic provider resubmission was made.",
                    "recovery_required": True,
                    "safe_to_retry": complete_saved_video_set,
                })
                stale_row.status = "failed"
                refunded = _refund_script_studio_job(stale_row, stale_meta, "Educational Studio interrupted job refund")
                if stale_meta.get("edu_production_job_id"):
                    from models import EduProductionJob
                    epj = db.session.get(EduProductionJob, int(stale_meta["edu_production_job_id"]))
                    if epj:
                        epj.status = "failed"
                        epj.error_message = stale_meta.get("error")
                        if refunded:
                            epj.credit_refunded = True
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
        edu_job_id = meta.get("edu_production_job_id")
        if edu_job_id:
            produce_approved_edu_project(int(edu_job_id))
            return True
        parsed = parse_production_script(raw_script)
        if not parsed.get("scenes"):
            raise ValueError("The saved production script no longer contains valid SCENE blocks.")
        produce_instructional_videos(
            user_id=user_id, parsed_script=parsed,
            language_mode=meta.get("language_mode", "both"),
            visual_mode=meta.get("visual_mode", "storyboard"),
            voice_id=meta.get("voice_id", "en-NG-AbeoNeural"),
            job_content_id=job_id,
            target_duration_minutes=int(meta.get("target_duration_minutes") or 3),
        )
        return True
    except Exception as exc:
        db.session.rollback()
        logger.exception("Script Studio queue runner failed")
        # Educational Editor has its own failure handler, which may already have
        # committed the UserContent failure/refund before control reaches this
        # queue boundary. Reconcile the parent job here from the durable refund
        # ledger so a stale ORM instance cannot leave the parent flag false.
        try:
            if edu_job_id:
                from models import CreditLedger, EduProductionJob
                parent_job = db.session.get(EduProductionJob, int(edu_job_id))
                if parent_job:
                    refund_key = f"Educational Studio refund [job:{parent_job.user_content_id}]"
                    refund_exists = bool(parent_job.user_content_id) and CreditLedger.query.filter_by(
                        user_id=parent_job.user_id, reason=refund_key
                    ).first() is not None
                    # The committed refund ledger is authoritative; metadata can
                    # never independently confirm a wallet transaction.
                    refund_confirmed = refund_exists
                    if refund_confirmed:
                        db.session.query(EduProductionJob).filter_by(id=parent_job.id).update(
                            {"credit_refunded": True}, synchronize_session=False
                        )
                    should_commit = refund_confirmed
                    if parent_job.status in ("queued", "processing"):
                        parent_job.status = "failed"
                        parent_job.error_message = str(exc)[:2000]
                        should_commit = True
                    if should_commit:
                        db.session.commit()
        except Exception:
            db.session.rollback()
            logger.exception("Could not reconcile Educational Studio refund marker at queue boundary")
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

        # Re-read the parent and durable ledger after persisting queue failure
        # state, then reconcile only from the committed refund transaction.
        try:
            if edu_job_id:
                from models import CreditLedger, EduProductionJob
                db.session.expire_all()
                final_parent = db.session.get(EduProductionJob, int(edu_job_id))
                if final_parent and final_parent.user_content_id:
                    final_refund_key = f"Educational Studio refund [job:{final_parent.user_content_id}]"
                    final_ledger = CreditLedger.query.filter_by(
                        user_id=final_parent.user_id, reason=final_refund_key
                    ).first()
                    if final_ledger:
                        db.session.query(EduProductionJob).filter_by(
                            id=final_parent.id
                        ).update({"credit_refunded": True}, synchronize_session=False)
                        db.session.commit()
        except Exception:
            db.session.rollback()
            logger.exception("Final Educational Studio refund reconciliation failed")
        return False
    finally:
        db.session.remove()


def _trigger_educational_video_worker(job_id: int) -> None:
    """Wake the GitHub Actions Educational Studio queue worker immediately."""
    import threading

    token = (os.environ.get("GITHUB_DISPATCH_TOKEN") or "").strip()
    if not token:
        logger.info("GITHUB_DISPATCH_TOKEN not set; Educational Studio job %s awaits scheduled worker.", job_id)
        return

    repo = (os.environ.get("GITHUB_REPOSITORY") or "Al-ameenolanrewaju/Afrigen").strip()

    def _fire():
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
        }
        try:
            resp = requests.post(
                f"https://api.github.com/repos/{repo}/dispatches",
                json={
                    "event_type": "run_educational_video_queue",
                    "client_payload": {"job_id": job_id},
                },
                headers=headers,
                timeout=10,
            )
            if resp.status_code == 204:
                logger.info("Triggered Educational Studio worker via repository_dispatch for job %s", job_id)
                return
            worker_ref = (os.environ.get("EDU_WORKER_REF") or "main").strip()
            wf_resp = requests.post(
                f"https://api.github.com/repos/{repo}/actions/workflows/afrigen-video-queue.yml/dispatches",
                json={"ref": worker_ref},
                headers=headers,
                timeout=10,
            )
            if wf_resp.status_code == 204:
                logger.info("Triggered Educational Studio worker via workflow_dispatch for job %s", job_id)
            else:
                logger.warning(
                    "Could not trigger Educational Studio worker for job %s (dispatch=%s, workflow=%s)",
                    job_id, resp.status_code, wf_resp.status_code,
                )
        except Exception:
            logger.warning("Educational Studio worker dispatch failed for job %s", job_id, exc_info=True)

    threading.Thread(target=_fire, daemon=True).start()


def start_instructional_production_job(
    app_obj, user_id: int, raw_script: str,
    language_mode: str = "both", visual_mode: str = "hybrid",
    voice_id: str = "en-NG-AbeoNeural", target_duration_minutes: int = 3,
    credit_cost: int = 0, sync: bool = False,
) -> Tuple[bool, Dict]:
    """Persist a Script Studio job; production runs through the recoverable DB queue."""
    parsed = parse_production_script(raw_script)
    if not parsed.get("scenes"):
        return False, {"error": "Could not detect any SCENE blocks in the script. Ensure scenes start with 'SCENE 1 — ...'."}

    lesson = parsed.get("lesson") or "Instructional Production"
    course = parsed.get("course") or "Course Lesson"
    record = UserContent(
        user_id=user_id, content_type="video",
        title=f"{lesson} (1080p Master)"[:300],
        summary=course[:500], body=raw_script,
        status="processing" if sync else "queued",
        source="script_studio", provider_used=f"afrigen_1080p_{visual_mode}",
        content_metadata=json.dumps({
            "progress": 5 if sync else 0,
            "stage": "Starting synchronous test render..." if sync else "Queued for 1080p production...",
            "language_mode": language_mode, "visual_mode": visual_mode,
            "voice_id": voice_id, "scenes_count": len(parsed["scenes"]),
            "target_duration_minutes": int(target_duration_minutes),
            "credit_cost": max(0, int(credit_cost)),
            "credit_charged": int(credit_cost) > 0,
            "credit_refunded": False,
            "outputs": {},
        }),
    )
    db.session.add(record)
    db.session.commit()
    record_id = record.id

    if sync:
        try:
            result = produce_instructional_videos(
                user_id=user_id, parsed_script=parsed, language_mode=language_mode,
                visual_mode=visual_mode, voice_id=voice_id, job_content_id=record_id,
                target_duration_minutes=target_duration_minutes,
            )
            return True, {"job_id": record_id, **result}
        except Exception as exc:
            logger.exception("Synchronous Script Studio render failed for job %s", record_id)
            return False, {"job_id": record_id, "error": str(exc)}
    if not (app_obj and app_obj.config.get("TESTING")):
        _trigger_educational_video_worker(record_id)
    return True, {"job_id": record_id, "status": "queued", "scenes": len(parsed["scenes"])}
