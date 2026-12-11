"""Service layer for the Afrigen Hybrid Educational Video Editor.

Provides:
- Storyboard-first project creation from prompts or structured scripts
- Single-source-of-truth serialization for storyboard and multi-track timeline
- Optimistic-concurrency autosave, manual save checkpoints, and version restore
- Individual scene CRUD, voiceover synthesis, subtitle synchronization
- Zero-credit media library/stock/upload attachment & confirmed paid AI replacement
- Validation, approval gating, immutable production snapshots, and idempotent billing
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from flask import current_app
from werkzeug.utils import secure_filename

from models import (
    CreditLedger,
    EduProductionJob,
    EduProject,
    EduProjectVersion,
    EduScene,
    EduSceneAsset,
    Generation,
    User,
    UserContent,
    db,
)
from services.credits import deduct_credits_atomic
from services.educational_media_research import ALLOWED_HOSTS as RESEARCH_ALLOWED_HOSTS
from services.educational_motion_renderer import build_fallback_demonstration_plan
from services.entitlements import is_admin
from services.instructional_video import (
    _synthesize_tts_to_mp3,
    _trigger_educational_video_worker,
    parse_production_script,
    probe_media_duration,
)
from services.media_storage import upload_media_bytes_to_supabase
from utils.validation import validate_clean_text, validate_image_upload

logger = logging.getLogger(__name__)

ALLOWED_LANGUAGES = {"en", "pcm", "both"}
ALLOWED_VISUAL_MODES = {"hybrid", "demonstration", "storyboard"}
ALLOWED_VOICES = {"en-NG-AbeoNeural", "en-NG-EzinneNeural"}
ALLOWED_TRANSITIONS = {"cut", "fade", "crossfade", "slide"}
ALLOWED_VIDEO_UPLOAD_EXTS = {"mp4", "webm", "mov"}
ALLOWED_AUDIO_UPLOAD_EXTS = {"mp3", "wav", "m4a", "ogg"}

MAX_VIDEO_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_AUDIO_UPLOAD_BYTES = 10 * 1024 * 1024

AI_IMAGE_REPLACEMENT_COST = 2
AI_VIDEO_5S_REPLACEMENT_COST = 10
AI_VIDEO_10S_REPLACEMENT_COST = 20

LOCAL_EDITOR_UPLOAD_DIR = os.path.join("static", "uploads", "edu_editor")


class EduEditorError(ValueError):
    """Domain validation error surfaced cleanly to the editor UI."""


class RevisionConflictError(RuntimeError):
    """Raised when a stale autosave/save request tries to overwrite newer edits."""

    def __init__(self, current_state: Dict[str, Any]):
        super().__init__("A newer saved revision exists.")
        self.current_state = current_state


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _naive_utcnow() -> datetime:
    return _utcnow().replace(tzinfo=None)


def calculate_educational_credit_cost(target_duration_minutes: int) -> int:
    """Educational Video production price: 10 credits per selected minute."""
    return max(1, int(target_duration_minutes or 1)) * 10


def calculate_fal_scene_credit_cost(duration_seconds: float) -> int:
    """Educational Studio FAL pricing: 5 credits base + 2 credits per generated second."""
    seconds = max(1, int(round(float(duration_seconds or 5))))
    return 5 + (2 * seconds)


def estimate_educational_production_cost(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """Quote the final Educational Video at 10 credits per selected minute.

    Per-scene AI replacement generation remains separately priced when the user
    explicitly replaces an asset. The final production quote is duration-based
    and is charged once; the completion fee is included in that price.
    """
    from services.educational_video_gen import classify_educational_scene_media

    project = snapshot.get("project") or {}
    scenes = snapshot.get("scenes") or []
    duration_minutes = max(1, min(30, int(project.get("target_duration_minutes") or 1)))
    production_credits = calculate_educational_credit_cost(duration_minutes)
    fal_scenes = []
    free_scenes = []

    for index, scene in enumerate(scenes, start=1):
        asset = scene.get("active_asset") or {}
        source = str(asset.get("source_type") or "")
        if source and source != "generated_demo":
            free_scenes.append({
                "scene_number": index,
                "reason": "selected or reusable media",
                "credits": 0,
            })
            continue
        hint = ((asset.get("attribution") or {}).get("media_category"))
        category = classify_educational_scene_media(scene, explicit_hint=hint)
        if project.get("visual_mode") == "hybrid" and category == "video":
            duration = 10 if float(scene.get("duration_seconds") or 5) >= 9 else 5
            fal_scenes.append({
                "scene_number": index,
                "duration_seconds": duration,
                "credits": 0,
                "included_in_duration_price": True,
            })
        else:
            free_scenes.append({
                "scene_number": index,
                "reason": "free image/demo path",
                "credits": 0,
            })

    return {
        "duration_minutes": duration_minutes,
        "rate_per_minute": 10,
        "pricing_basis": "10 credits per selected minute",
        "fal_scenes": fal_scenes,
        "free_scenes": free_scenes,
        "fal_scene_count": len(fal_scenes),
        "free_scene_count": len(free_scenes),
        # Keep the legacy field for existing billing/refund code. It now holds
        # the single duration-based production debit, not a per-scene subtotal.
        "fal_credits": production_credits,
        "production_credits": production_credits,
        "finishing_fee": 0,
        "total_credits": production_credits,
    }



def _text_hash(value: str) -> str:
    return hashlib.sha256((value or "").strip().encode("utf-8")).hexdigest()[:32]


def _json_loads_dict(raw: Optional[str], default: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if not raw:
        return dict(default or {})
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else dict(default or {})
    except (TypeError, ValueError):
        return dict(default or {})


def _json_loads_list(raw: Optional[str]) -> List[Any]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except (TypeError, ValueError):
        return []


def _persist_editor_bytes(data: bytes, content_type: str, extension: str, user_id: int) -> str:
    """Store editor media in Supabase Storage when available, or local static uploads in dev/test."""
    ext = extension.lstrip(".").lower() or "bin"
    supabase_url = (os.environ.get("SUPABASE_URL") or "").strip()
    service_key = (os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
    testing = bool(current_app and current_app.config.get("TESTING"))
    if supabase_url and service_key and not testing:
        return upload_media_bytes_to_supabase(data, content_type=content_type, extension=ext)

    user_dir = os.path.join(LOCAL_EDITOR_UPLOAD_DIR, str(user_id))
    os.makedirs(user_dir, exist_ok=True)
    filename = f"{uuid.uuid4().hex}.{ext}"
    full_path = os.path.join(user_dir, filename)
    with open(full_path, "wb") as handle:
        handle.write(data)
    return f"/static/uploads/edu_editor/{user_id}/{filename}"


def _persist_editor_file(local_path: str, content_type: str, extension: str, user_id: int) -> str:
    with open(local_path, "rb") as handle:
        data = handle.read()
    return _persist_editor_bytes(data, content_type=content_type, extension=extension, user_id=user_id)


def _is_trusted_media_url(url: str) -> bool:
    if not url or not isinstance(url, str):
        return False
    raw = url.strip()
    if raw.startswith("/static/") or raw.startswith("/movie-studio/"):
        return ".." not in raw
    parsed = urlparse(raw)
    if parsed.scheme != "https" or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    if host in RESEARCH_ALLOWED_HOSTS:
        return True
    supabase_url = (os.environ.get("SUPABASE_URL") or "").strip()
    if supabase_url:
        supa_host = (urlparse(supabase_url).hostname or "").lower()
        if supa_host and host == supa_host:
            return True
    return any(
        host.endswith(suffix)
        for suffix in (".supabase.co", ".r2.dev", ".r2.cloudflarestorage.com", ".fal.media", ".fal.ai")
    )


def build_subtitle_cues_from_text(
    text: str,
    duration_seconds: float,
    lang: str = "en",
) -> List[Dict[str, Any]]:
    """Build timed subtitle cues proportionally distributed across scene duration."""
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    if not cleaned:
        return []
    duration = max(2.0, float(duration_seconds or 8.0))
    words = cleaned.split()
    chunks = [" ".join(words[i:i + 8]) for i in range(0, len(words), 8)]
    if not chunks:
        return []

    start_pad = min(0.15, duration * 0.03)
    end_pad = min(0.15, duration * 0.03)
    usable = max(1.0, duration - start_pad - end_pad)
    weights = [max(1, len(c)) for c in chunks]
    total_weight = sum(weights) or 1
    cursor = start_pad

    cues: List[Dict[str, Any]] = []
    for idx, (chunk, weight) in enumerate(zip(chunks, weights), start=1):
        seg = usable * (weight / total_weight)
        end = min(duration, round(cursor + seg, 2))
        cues.append({
            "id": f"{lang}_{idx}_{uuid.uuid4().hex[:6]}",
            "lang": lang,
            "start": round(cursor, 2),
            "end": max(round(cursor + 0.25, 2), end),
            "text": chunk,
        })
        cursor = end
    return cues


def _merge_language_cues(
    existing_cues: List[Dict[str, Any]],
    lang: str,
    new_lang_cues: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    kept = [c for c in existing_cues if isinstance(c, dict) and c.get("lang") != lang]
    return kept + new_lang_cues


def _sync_all_scene_subtitles(scene: EduScene, language_mode: str = "both") -> List[Dict[str, Any]]:
    cues: List[Dict[str, Any]] = []
    if scene.vo_en and language_mode in {"en", "both"}:
        cues.extend(build_subtitle_cues_from_text(scene.vo_en, scene.duration_seconds, lang="en"))
    if scene.vo_pcm and language_mode in {"pcm", "both"}:
        cues.extend(build_subtitle_cues_from_text(scene.vo_pcm, scene.duration_seconds, lang="pcm"))
    if not cues and scene.vo_en:
        cues.extend(build_subtitle_cues_from_text(scene.vo_en, scene.duration_seconds, lang="en"))
    scene.subtitles_json = json.dumps(cues)
    scene.subtitle_status = "synced" if cues else "missing"
    return cues


def _estimate_scene_duration(vo_en: str, vo_pcm: str, planned_duration: float = 0.0) -> float:
    if planned_duration and planned_duration >= 3.0:
        return round(float(planned_duration), 1)
    words = max(len((vo_en or "").split()), len((vo_pcm or "").split()))
    if words <= 0:
        return 8.0
    # ~145 words/minute (~2.42 words/sec) natural teaching pace + 0.8s breathing room
    return round(max(4.0, min(180.0, (words / 2.4) + 0.8)), 1)


def _create_default_demo_asset(
    project: EduProject,
    scene: EduScene,
    user_id: int,
    *,
    media_hint: Optional[str] = None,
) -> EduSceneAsset:
    from services.educational_video_gen import classify_educational_scene_media

    scene_dict = {
        "title": scene.title,
        "visual_direction": scene.visual_direction or scene.description or "",
        "callout": scene.callout or "",
        "vo_en": scene.vo_en or "",
        "vo_pcm": scene.vo_pcm or "",
    }
    plan = build_fallback_demonstration_plan(
        scene_dict,
        course=project.course or "",
        lesson=project.lesson or project.title or "",
    )
    media_category = classify_educational_scene_media(scene_dict, explicit_hint=media_hint)
    poster_url = f"/movie-studio/educational-editor/{project.id}/scenes/{scene.id}/poster.svg"
    asset = EduSceneAsset(
        project_id=project.id,
        scene_id=scene.id,
        user_id=user_id,
        asset_kind="video" if media_category == "video" else "image",
        source_type="generated_demo",
        url=poster_url,
        thumbnail_url=poster_url,
        provider="afrigen_motion_demo",
        title=f"{scene.title} ({'Video' if media_category == 'video' else 'Image'} Scene)"[:255],
        attribution_json=json.dumps({"demo_plan": plan, "media_category": media_category}),
        duration_seconds=scene.duration_seconds,
        credit_cost=0,
        is_ai_generated=False,
    )
    db.session.add(asset)
    db.session.flush()
    scene.active_asset_id = asset.id
    scene.asset_status = "ready"
    return asset


def create_edu_project_from_script(
    user_id: int,
    raw_script: str,
    *,
    prompt: str = "",
    language_mode: str = "en",
    visual_mode: str = "hybrid",
    voice_id: str = "en-NG-AbeoNeural",
    target_duration_minutes: int = 3,
    scene_media_hints: Optional[Dict[int, str]] = None,
) -> EduProject:
    """Create a complete editable EduProject + EduScenes + v1 snapshot without rendering."""
    parsed = parse_production_script(raw_script)
    scenes_data = parsed.get("scenes") or []
    if not scenes_data:
        raise EduEditorError("Could not parse any scenes from the generated lesson script.")

    lang = language_mode if language_mode in ALLOWED_LANGUAGES else "en"
    vis_mode = visual_mode if visual_mode in ALLOWED_VISUAL_MODES else "hybrid"
    voice = voice_id if voice_id in ALLOWED_VOICES else "en-NG-AbeoNeural"
    duration_min = max(1, min(30, int(target_duration_minutes or 3)))

    lesson_title = (parsed.get("lesson") or prompt or "Untitled Lesson")[:290]
    course_title = (parsed.get("course") or "Educational Course")[:250]

    project = EduProject(
        user_id=user_id,
        title=lesson_title,
        course=course_title,
        lesson=lesson_title,
        prompt=(prompt or "")[:4000],
        sop_text=(parsed.get("sop") or "")[:4000],
        language_mode=lang,
        visual_mode=vis_mode,
        voice_id=voice,
        target_duration_minutes=duration_min,
        aspect_ratio="16:9",
        status="storyboard_ready",
        revision=1,
        current_version_number=1,
        timeline_data=json.dumps({
            "music": {
                "url": "",
                "title": "",
                "volume": 0.15,
                "start_time": 0.0,
                "duck_under_narration": True,
            },
            "subtitle_style": {
                "enabled": True,
                "position": "bottom",
                "font_size": 14,
            },
        }),
    )
    db.session.add(project)
    db.session.flush()

    created_scenes: List[EduScene] = []
    order_idx = 0

    def _add_scene_row(
        *,
        section_type: str,
        scene_number: int,
        title: str,
        visual_direction: str,
        callout: str,
        vo_en: str,
        vo_pcm: str,
        planned_duration: float = 0.0,
        media_hint: Optional[str] = None,
    ):
        nonlocal order_idx
        est_dur = _estimate_scene_duration(vo_en, vo_pcm, planned_duration)
        scene = EduScene(
            project_id=project.id,
            scene_uid=str(uuid.uuid4()),
            order_index=order_idx,
            scene_number=scene_number,
            section_type=section_type,
            title=(title or f"Scene {scene_number}")[:250],
            description=(visual_direction or title or "")[:2000],
            visual_direction=(visual_direction or title or "")[:2000],
            callout=(callout or "")[:480],
            vo_en=(vo_en or "")[:5000],
            vo_pcm=(vo_pcm or "")[:5000],
            voice_id=voice,
            duration_seconds=est_dur,
            transition_type="crossfade",
            transition_duration=0.5,
            audio_offset_seconds=0.0,
            asset_status="ready",
        )
        _sync_all_scene_subtitles(scene, lang)
        db.session.add(scene)
        db.session.flush()
        _create_default_demo_asset(project, scene, user_id, media_hint=media_hint)
        created_scenes.append(scene)
        order_idx += 1

    opening_vo = (parsed.get("opening_vo") or "").strip()
    if opening_vo:
        first_vis = scenes_data[0].get("visual_direction") or lesson_title
        _add_scene_row(
            section_type="opening",
            scene_number=0,
            title="Lesson Introduction",
            visual_direction=first_vis,
            callout=lesson_title[:120],
            vo_en=opening_vo,
            vo_pcm=opening_vo if lang in {"pcm", "both"} else "",
        )

    hints = scene_media_hints or {}
    for idx, sc in enumerate(scenes_data, start=1):
        s_num = int(sc.get("scene_number") or idx)
        _add_scene_row(
            section_type="scene",
            scene_number=s_num,
            title=sc.get("title") or f"Scene {idx}",
            visual_direction=sc.get("visual_direction") or "",
            callout=sc.get("callout") or "",
            vo_en=sc.get("vo_en") or "",
            vo_pcm=sc.get("vo_pcm") or "",
            planned_duration=float(sc.get("planned_duration") or 0.0),
            media_hint=hints.get(s_num) or hints.get(idx),
        )

    conclusion_vo = (parsed.get("conclusion_vo") or "").strip()
    if conclusion_vo:
        last_vis = scenes_data[-1].get("visual_direction") or lesson_title
        _add_scene_row(
            section_type="conclusion",
            scene_number=len(scenes_data) + 1,
            title="Lesson Summary",
            visual_direction=last_vis,
            callout=parsed.get("sop") or "Key Takeaways",
            vo_en=conclusion_vo,
            vo_pcm=conclusion_vo if lang in {"pcm", "both"} else "",
        )

    # Renumber scene_number sequentially 1..N for clean display
    for num, scene in enumerate(created_scenes, start=1):
        scene.scene_number = num

    db.session.flush()
    snapshot = build_project_snapshot(project)
    version = EduProjectVersion(
        project_id=project.id,
        version_number=1,
        save_type="initial",
        change_summary=f"Prepared {len(created_scenes)}-scene storyboard",
        snapshot_json=json.dumps(snapshot),
        created_by=user_id,
    )
    db.session.add(version)
    db.session.commit()
    return project


def _serialize_asset(asset: Optional[EduSceneAsset]) -> Optional[Dict[str, Any]]:
    if not asset:
        return None
    return {
        "id": asset.id,
        "project_id": asset.project_id,
        "scene_id": asset.scene_id,
        "asset_kind": asset.asset_kind,
        "source_type": asset.source_type,
        "url": asset.url,
        "thumbnail_url": asset.thumbnail_url or asset.url,
        "provider": asset.provider or "",
        "title": asset.title or "",
        "attribution": _json_loads_dict(asset.attribution_json),
        "duration_seconds": asset.duration_seconds,
        "credit_cost": int(asset.credit_cost or 0),
        "is_ai_generated": bool(asset.is_ai_generated),
        "created_at": asset.created_at.isoformat() if asset.created_at else None,
    }


def build_project_snapshot(project: EduProject) -> Dict[str, Any]:
    """Build a complete, canonical JSON representation shared by versions and production."""
    ordered_scenes = sorted(project.scenes, key=lambda s: (s.order_index, s.id))
    asset_map = {asset.id: asset for asset in project.assets}
    timeline_meta = _json_loads_dict(project.timeline_data, {
        "music": {"url": "", "title": "", "volume": 0.15, "start_time": 0.0, "duck_under_narration": True},
        "subtitle_style": {"enabled": True, "position": "bottom", "font_size": 14},
    })

    cursor = 0.0
    scenes_out: List[Dict[str, Any]] = []
    for idx, sc in enumerate(ordered_scenes, start=1):
        dur = max(2.0, float(sc.duration_seconds or 8.0))
        active_asset = asset_map.get(sc.active_asset_id) if sc.active_asset_id else None
        overlay_asset = asset_map.get(sc.overlay_asset_id) if sc.overlay_asset_id else None
        cues = _json_loads_list(sc.subtitles_json)
        scenes_out.append({
            "id": sc.id,
            "scene_uid": sc.scene_uid,
            "order_index": idx - 1,
            "scene_number": idx,
            "section_type": sc.section_type,
            "title": sc.title,
            "description": sc.description or "",
            "visual_direction": sc.visual_direction or "",
            "callout": sc.callout or "",
            "vo_en": sc.vo_en or "",
            "vo_pcm": sc.vo_pcm or "",
            "voice_id": sc.voice_id or project.voice_id,
            "duration_seconds": round(dur, 2),
            "timeline_start": round(cursor, 2),
            "timeline_end": round(cursor + dur, 2),
            "transition_type": sc.transition_type or "crossfade",
            "transition_duration": float(sc.transition_duration or 0.5),
            "active_asset_id": sc.active_asset_id,
            "active_asset": _serialize_asset(active_asset),
            "overlay_asset_id": sc.overlay_asset_id,
            "overlay_asset": _serialize_asset(overlay_asset),
            "overlay_settings": _json_loads_dict(sc.overlay_settings_json),
            "narration_en_url": sc.narration_en_url,
            "narration_en_duration": sc.narration_en_duration,
            "narration_en_hash": sc.narration_en_hash,
            "narration_pcm_url": sc.narration_pcm_url,
            "narration_pcm_duration": sc.narration_pcm_duration,
            "narration_pcm_hash": sc.narration_pcm_hash,
            "audio_offset_seconds": float(sc.audio_offset_seconds or 0.0),
            "subtitles": cues,
            "asset_status": sc.asset_status or ("ready" if active_asset else "pending"),
            "subtitle_status": sc.subtitle_status or ("synced" if cues else "missing"),
        })
        cursor += dur

    return {
        "project": {
            "id": project.id,
            "project_uid": project.project_uid,
            "title": project.title,
            "course": project.course or "",
            "lesson": project.lesson or "",
            "prompt": project.prompt or "",
            "sop_text": project.sop_text or "",
            "language_mode": project.language_mode,
            "visual_mode": project.visual_mode,
            "voice_id": project.voice_id,
            "target_duration_minutes": int(project.target_duration_minutes or 3),
            "aspect_ratio": project.aspect_ratio or "16:9",
            "status": project.status,
            "revision": int(project.revision or 1),
            "current_version_number": int(project.current_version_number or 1),
            "approved_version_id": project.approved_version_id,
            "approved_at": project.approved_at.isoformat() if project.approved_at else None,
            "total_duration_seconds": round(cursor, 2),
        },
        "timeline": timeline_meta,
        "scenes": scenes_out,
    }


def serialize_edu_project(project: EduProject) -> Dict[str, Any]:
    """Return full editor payload backed by a single canonical project representation."""
    snapshot = build_project_snapshot(project)
    assets_out = [_serialize_asset(a) for a in project.assets]
    versions_out = [
        {
            "id": v.id,
            "version_number": v.version_number,
            "save_type": v.save_type,
            "change_summary": v.change_summary or f"Version {v.version_number}",
            "created_at": v.created_at.isoformat() if v.created_at else None,
            "is_approved": project.approved_version_id == v.id,
        }
        for v in sorted(project.versions, key=lambda x: x.version_number, reverse=True)[:50]
    ]
    jobs_out = []
    for job in sorted(project.production_jobs, key=lambda j: j.created_at, reverse=True)[:10]:
        uc = job.user_content
        uc_meta = _json_loads_dict(uc.content_metadata) if uc else {}
        outputs = _json_loads_dict(job.outputs_json) or uc_meta.get("outputs") or {}
        jobs_out.append({
            "id": job.id,
            "user_content_id": job.user_content_id,
            "version_id": job.version_id,
            "status": uc.status if uc else job.status,
            "progress": uc_meta.get("progress", 100 if job.status == "ready" else 0),
            "stage": uc_meta.get("stage", ""),
            "total_duration_seconds": job.total_duration_seconds,
            "credit_cost": job.credit_cost,
            "credit_charged": job.credit_charged,
            "credit_refunded": job.credit_refunded,
            "outputs": outputs,
            "actual_duration_seconds": uc_meta.get("actual_duration_seconds") or {},
            "error": job.error_message or uc_meta.get("error"),
            "created_at": job.created_at.isoformat() if job.created_at else None,
            "completed_at": job.completed_at.isoformat() if job.completed_at else None,
        })

    ok_valid, validation_errors, validation_warnings = validate_project_for_production(project)
    return {
        **snapshot,
        "assets": assets_out,
        "versions": versions_out,
        "production_jobs": jobs_out,
        "validation": {
            "valid": ok_valid,
            "errors": validation_errors,
            "warnings": validation_warnings,
        },
        "credit_estimate": estimate_educational_production_cost(snapshot)["total_credits"],
        "production_cost_estimate": estimate_educational_production_cost(snapshot),
        "pricing_options": {
            "ai_image_credits": AI_IMAGE_REPLACEMENT_COST,
            "ai_video_5s_credits": AI_VIDEO_5S_REPLACEMENT_COST,
            "ai_video_10s_credits": AI_VIDEO_10S_REPLACEMENT_COST,
        },
    }


def _invalidate_approval_if_needed(project: EduProject):
    if project.status == "approved" or project.approved_version_id is not None:
        project.status = "draft"
        project.approved_version_id = None
        project.approved_at = None
    elif project.status in {"ready", "failed"}:
        project.status = "draft"


def _compute_change_summary(old_snap: Dict[str, Any], new_snap: Dict[str, Any]) -> str:
    changes: List[str] = []
    old_p, new_p = old_snap["project"], new_snap["project"]
    if old_p["title"] != new_p["title"]:
        changes.append("renamed project")
    if old_p["language_mode"] != new_p["language_mode"]:
        changes.append(f"language -> {new_p['language_mode']}")
    if old_p["voice_id"] != new_p["voice_id"]:
        changes.append("changed voice")
    if old_snap["timeline"] != new_snap["timeline"]:
        changes.append("updated audio/timeline tracks")

    old_by_uid = {s["scene_uid"]: s for s in old_snap["scenes"]}
    new_by_uid = {s["scene_uid"]: s for s in new_snap["scenes"]}
    added = len([uid for uid in new_by_uid if uid not in old_by_uid])
    removed = len([uid for uid in old_by_uid if uid not in new_by_uid])
    if added:
        changes.append(f"added {added} scene(s)")
    if removed:
        changes.append(f"removed {removed} scene(s)")

    old_order = [s["scene_uid"] for s in old_snap["scenes"]]
    new_order = [s["scene_uid"] for s in new_snap["scenes"]]
    if not added and not removed and old_order != new_order:
        changes.append("reordered scenes")

    edited_scenes = []
    for sc in new_snap["scenes"]:
        prev = old_by_uid.get(sc["scene_uid"])
        if not prev:
            continue
        if (
            prev["title"] != sc["title"]
            or prev["description"] != sc["description"]
            or prev["vo_en"] != sc["vo_en"]
            or prev["vo_pcm"] != sc["vo_pcm"]
            or prev["duration_seconds"] != sc["duration_seconds"]
            or prev["transition_type"] != sc["transition_type"]
            or prev["subtitles"] != sc["subtitles"]
            or prev["active_asset_id"] != sc["active_asset_id"]
            or prev["overlay_asset_id"] != sc["overlay_asset_id"]
            or prev["audio_offset_seconds"] != sc["audio_offset_seconds"]
        ):
            edited_scenes.append(str(sc["scene_number"]))
    if edited_scenes:
        changes.append(f"updated scene(s) {', '.join(edited_scenes[:4])}")

    return "; ".join(changes)[:480] if changes else "Saved project state"


def _record_version_checkpoint(
    project: EduProject,
    user_id: int,
    save_type: str,
    change_summary: str,
    *,
    force: bool = True,
) -> Optional[EduProjectVersion]:
    latest = (
        EduProjectVersion.query
        .filter_by(project_id=project.id)
        .order_by(EduProjectVersion.version_number.desc())
        .first()
    )
    if not force and save_type == "autosave" and latest and latest.created_at:
        created = latest.created_at
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        if (_utcnow() - created) < timedelta(seconds=120):
            return None

    next_num = (latest.version_number + 1) if latest else 1
    project.current_version_number = next_num
    snapshot = build_project_snapshot(project)
    version = EduProjectVersion(
        project_id=project.id,
        version_number=next_num,
        save_type=save_type,
        change_summary=change_summary[:500],
        snapshot_json=json.dumps(snapshot),
        created_by=user_id,
    )
    db.session.add(version)
    db.session.flush()
    return version


def save_edu_project(
    project: EduProject,
    user_id: int,
    payload: Dict[str, Any],
    *,
    save_type: str = "autosave",
    client_revision: Optional[int] = None,
) -> Dict[str, Any]:
    """Persist edits with optimistic concurrency control and version checkpoints."""
    if client_revision is not None:
        try:
            rev_val = int(client_revision)
        except (TypeError, ValueError):
            raise EduEditorError("Invalid revision token.")
        if rev_val < int(project.revision or 1):
            raise RevisionConflictError(serialize_edu_project(project))

    old_snapshot = build_project_snapshot(project)
    asset_ids = {a.id for a in project.assets}

    # 1. Project metadata updates
    proj_in = payload.get("project") if isinstance(payload.get("project"), dict) else payload
    if "title" in proj_in:
        ok, clean = validate_clean_text(proj_in["title"], field_name="Project title", required=True, max_length=290)
        if not ok:
            raise EduEditorError(clean)
        project.title = clean
        project.lesson = clean
    if "course" in proj_in:
        ok, clean = validate_clean_text(proj_in["course"], field_name="Course", max_length=250)
        if not ok:
            raise EduEditorError(clean)
        project.course = clean
    if "sop_text" in proj_in:
        ok, clean = validate_clean_text(proj_in["sop_text"], field_name="SOP", max_length=4000)
        if not ok:
            raise EduEditorError(clean)
        project.sop_text = clean
    if proj_in.get("language_mode") in ALLOWED_LANGUAGES:
        project.language_mode = proj_in["language_mode"]
    if proj_in.get("visual_mode") in ALLOWED_VISUAL_MODES:
        project.visual_mode = proj_in["visual_mode"]
    if proj_in.get("voice_id") in ALLOWED_VOICES:
        project.voice_id = proj_in["voice_id"]

    # 2. Timeline metadata (music track, subtitle style)
    if isinstance(payload.get("timeline"), dict):
        tl = _json_loads_dict(project.timeline_data)
        in_tl = payload["timeline"]
        if isinstance(in_tl.get("music"), dict):
            m = in_tl["music"]
            music_url = str(m.get("url") or "").strip()
            if music_url and not _is_trusted_media_url(music_url):
                raise EduEditorError("Background music URL is not from an approved media source.")
            tl["music"] = {
                "url": music_url,
                "title": str(m.get("title") or "")[:200],
                "volume": max(0.0, min(1.0, float(m.get("volume", 0.15)))),
                "start_time": max(0.0, float(m.get("start_time", 0.0))),
                "duck_under_narration": bool(m.get("duck_under_narration", True)),
            }
        if isinstance(in_tl.get("subtitle_style"), dict):
            s_style = in_tl["subtitle_style"]
            tl["subtitle_style"] = {
                "enabled": bool(s_style.get("enabled", True)),
                "position": "top" if s_style.get("position") == "top" else "bottom",
                "font_size": max(10, min(28, int(s_style.get("font_size", 14)))),
            }
        project.timeline_data = json.dumps(tl)

    # 3. Scenes updates (by stable id or scene_uid)
    scenes_in = payload.get("scenes")
    if isinstance(scenes_in, list):
        existing_by_id = {s.id: s for s in project.scenes}
        existing_by_uid = {s.scene_uid: s for s in project.scenes}
        for order_idx, sc_data in enumerate(scenes_in):
            if not isinstance(sc_data, dict):
                continue
            sc = existing_by_id.get(sc_data.get("id")) or existing_by_uid.get(sc_data.get("scene_uid"))
            if not sc:
                continue
            sc.order_index = order_idx
            sc.scene_number = order_idx + 1

            if "title" in sc_data:
                ok, clean = validate_clean_text(sc_data["title"], field_name="Scene title", required=True, max_length=250)
                if not ok:
                    raise EduEditorError(clean)
                sc.title = clean
            if "description" in sc_data:
                ok, clean = validate_clean_text(sc_data["description"], field_name="Scene description", max_length=2000)
                if not ok:
                    raise EduEditorError(clean)
                sc.description = clean
            if "visual_direction" in sc_data:
                ok, clean = validate_clean_text(sc_data["visual_direction"], field_name="Visual direction", max_length=2000)
                if not ok:
                    raise EduEditorError(clean)
                sc.visual_direction = clean
            if "callout" in sc_data:
                ok, clean = validate_clean_text(sc_data["callout"], field_name="On-screen callout", max_length=480)
                if not ok:
                    raise EduEditorError(clean)
                sc.callout = clean

            vo_changed = False
            if "vo_en" in sc_data:
                ok, clean = validate_clean_text(sc_data["vo_en"], field_name="English narration", max_length=5000)
                if not ok:
                    raise EduEditorError(clean)
                if clean != (sc.vo_en or ""):
                    vo_changed = True
                sc.vo_en = clean
            if "vo_pcm" in sc_data:
                ok, clean = validate_clean_text(sc_data["vo_pcm"], field_name="Pidgin narration", max_length=5000)
                if not ok:
                    raise EduEditorError(clean)
                if clean != (sc.vo_pcm or ""):
                    vo_changed = True
                sc.vo_pcm = clean
            if sc_data.get("voice_id") in ALLOWED_VOICES:
                sc.voice_id = sc_data["voice_id"]

            if "duration_seconds" in sc_data:
                try:
                    dur = float(sc_data["duration_seconds"])
                except (TypeError, ValueError):
                    raise EduEditorError("Scene duration must be a number.")
                if dur < 2.0 or dur > 600.0:
                    raise EduEditorError("Each scene duration must be between 2 and 600 seconds.")
                sc.duration_seconds = round(dur, 2)

            if sc_data.get("transition_type") in ALLOWED_TRANSITIONS:
                sc.transition_type = sc_data["transition_type"]
            if "transition_duration" in sc_data:
                try:
                    t_dur = float(sc_data["transition_duration"])
                except (TypeError, ValueError):
                    t_dur = 0.5
                sc.transition_duration = max(0.0, min(2.0, round(t_dur, 2)))

            if "audio_offset_seconds" in sc_data:
                try:
                    off = float(sc_data["audio_offset_seconds"])
                except (TypeError, ValueError):
                    off = 0.0
                sc.audio_offset_seconds = max(0.0, min(max(0.0, sc.duration_seconds - 1.0), round(off, 2)))

            if "active_asset_id" in sc_data:
                aid = sc_data["active_asset_id"]
                if aid is None:
                    sc.active_asset_id = None
                    sc.asset_status = "pending"
                elif int(aid) in asset_ids:
                    sc.active_asset_id = int(aid)
                    sc.asset_status = "ready"

            if "overlay_asset_id" in sc_data:
                oid = sc_data["overlay_asset_id"]
                sc.overlay_asset_id = int(oid) if (oid is not None and int(oid) in asset_ids) else None

            if isinstance(sc_data.get("overlay_settings"), dict):
                ov = sc_data["overlay_settings"]
                sc.overlay_settings_json = json.dumps({
                    "start_offset": max(0.0, float(ov.get("start_offset", 0.0))),
                    "duration": max(1.0, float(ov.get("duration", sc.duration_seconds))),
                    "position": str(ov.get("position") or "top-right")[:30],
                    "opacity": max(0.1, min(1.0, float(ov.get("opacity", 1.0)))),
                    "label": str(ov.get("label") or "")[:120],
                })

            if isinstance(sc_data.get("subtitles"), list):
                cleaned_cues: List[Dict[str, Any]] = []
                for idx, cue in enumerate(sc_data["subtitles"], start=1):
                    if not isinstance(cue, dict):
                        continue
                    ok_cue, clean_cue_text = validate_clean_text(
                        cue.get("text", ""), field_name="Subtitle text", max_length=500
                    )
                    if not ok_cue:
                        raise EduEditorError(clean_cue_text)
                    if not clean_cue_text:
                        continue
                    c_lang = cue.get("lang") if cue.get("lang") in {"en", "pcm"} else "en"
                    try:
                        c_start = max(0.0, float(cue.get("start", 0.0)))
                        c_end = max(c_start + 0.2, float(cue.get("end", c_start + 2.0)))
                    except (TypeError, ValueError):
                        c_start, c_end = 0.0, 2.0
                    cleaned_cues.append({
                        "id": str(cue.get("id") or f"{c_lang}_{idx}_{uuid.uuid4().hex[:6]}")[:40],
                        "lang": c_lang,
                        "start": round(c_start, 2),
                        "end": round(min(sc.duration_seconds + 0.5, c_end), 2),
                        "text": clean_cue_text,
                    })
                sc.subtitles_json = json.dumps(cleaned_cues)
                sc.subtitle_status = "edited" if cleaned_cues else "missing"
            elif vo_changed and sc_data.get("auto_sync_subtitles", True):
                _sync_all_scene_subtitles(sc, project.language_mode)

            sc.updated_at = _utcnow()

    db.session.flush()
    new_snapshot = build_project_snapshot(project)
    changed = (old_snapshot["project"] != new_snapshot["project"]
               or old_snapshot["timeline"] != new_snapshot["timeline"]
               or old_snapshot["scenes"] != new_snapshot["scenes"])

    if changed:
        _invalidate_approval_if_needed(project)
        project.revision = int(project.revision or 1) + 1
        project.updated_at = _utcnow()

    summary = _compute_change_summary(old_snapshot, new_snapshot)
    explicit_summary = payload.get("change_summary")
    if isinstance(explicit_summary, str) and explicit_summary.strip():
        ok_sum, clean_sum = validate_clean_text(explicit_summary, field_name="Version note", max_length=300)
        if ok_sum and clean_sum:
            summary = clean_sum

    force_checkpoint = save_type != "autosave" or (
        len(old_snapshot["scenes"]) != len(new_snapshot["scenes"])
    )
    created_version = None
    if changed or save_type == "manual":
        created_version = _record_version_checkpoint(
            project, user_id, save_type, summary, force=force_checkpoint
        )

    db.session.commit()
    state = serialize_edu_project(project)
    state["saved_at"] = _utcnow().isoformat()
    state["save_type"] = save_type
    state["version_created"] = created_version.version_number if created_version else None
    return state


def add_edu_scene(project: EduProject, user_id: int, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    payload = payload or {}
    ordered = sorted(project.scenes, key=lambda s: (s.order_index, s.id))
    after_scene_id = payload.get("after_scene_id")
    insert_pos = len(ordered)
    if after_scene_id is not None:
        for i, s in enumerate(ordered):
            if s.id == int(after_scene_id):
                insert_pos = i + 1
                break

    ok_t, title = validate_clean_text(payload.get("title") or f"New Scene {len(ordered) + 1}", field_name="Title", required=True, max_length=250)
    if not ok_t:
        raise EduEditorError(title)
    ok_v, visual_dir = validate_clean_text(payload.get("visual_direction") or "Educational visual demonstration", field_name="Visual direction", max_length=2000)
    if not ok_v:
        raise EduEditorError(visual_dir)
    ok_c, callout = validate_clean_text(payload.get("callout") or "", field_name="Callout", max_length=480)
    if not ok_c:
        raise EduEditorError(callout)
    ok_en, vo_en = validate_clean_text(payload.get("vo_en") or "Explain this key concept clearly.", field_name="English narration", max_length=5000)
    if not ok_en:
        raise EduEditorError(vo_en)
    ok_pcm, vo_pcm = validate_clean_text(payload.get("vo_pcm") or "", field_name="Pidgin narration", max_length=5000)
    if not ok_pcm:
        raise EduEditorError(vo_pcm)

    try:
        duration = max(2.0, min(600.0, float(payload.get("duration_seconds") or 10.0)))
    except (TypeError, ValueError):
        duration = 10.0

    new_scene = EduScene(
        project_id=project.id,
        scene_uid=str(uuid.uuid4()),
        order_index=insert_pos,
        scene_number=insert_pos + 1,
        section_type="scene",
        title=title,
        description=visual_dir,
        visual_direction=visual_dir,
        callout=callout,
        vo_en=vo_en,
        vo_pcm=vo_pcm,
        voice_id=project.voice_id,
        duration_seconds=round(duration, 2),
        transition_type="crossfade",
        transition_duration=0.5,
    )
    _sync_all_scene_subtitles(new_scene, project.language_mode)
    db.session.add(new_scene)
    db.session.flush()
    _create_default_demo_asset(project, new_scene, user_id)

    reordered = ordered[:insert_pos] + [new_scene] + ordered[insert_pos:]
    for idx, sc in enumerate(reordered):
        sc.order_index = idx
        sc.scene_number = idx + 1

    _invalidate_approval_if_needed(project)
    project.revision = int(project.revision or 1) + 1
    _record_version_checkpoint(project, user_id, "manual", f"Added scene '{title}'", force=True)
    db.session.commit()
    return serialize_edu_project(project)


def duplicate_edu_scene(project: EduProject, scene: EduScene, user_id: int) -> Dict[str, Any]:
    ordered = sorted(project.scenes, key=lambda s: (s.order_index, s.id))
    insert_pos = ordered.index(scene) + 1 if scene in ordered else len(ordered)

    dup = EduScene(
        project_id=project.id,
        scene_uid=str(uuid.uuid4()),
        order_index=insert_pos,
        scene_number=insert_pos + 1,
        section_type=scene.section_type,
        title=f"{scene.title} (Copy)"[:250],
        description=scene.description,
        visual_direction=scene.visual_direction,
        callout=scene.callout,
        vo_en=scene.vo_en,
        vo_pcm=scene.vo_pcm,
        voice_id=scene.voice_id,
        duration_seconds=scene.duration_seconds,
        transition_type=scene.transition_type,
        transition_duration=scene.transition_duration,
        active_asset_id=scene.active_asset_id,
        overlay_asset_id=scene.overlay_asset_id,
        overlay_settings_json=scene.overlay_settings_json,
        narration_en_url=scene.narration_en_url,
        narration_en_duration=scene.narration_en_duration,
        narration_en_hash=scene.narration_en_hash,
        narration_pcm_url=scene.narration_pcm_url,
        narration_pcm_duration=scene.narration_pcm_duration,
        narration_pcm_hash=scene.narration_pcm_hash,
        audio_offset_seconds=scene.audio_offset_seconds,
        subtitles_json=scene.subtitles_json,
        asset_status=scene.asset_status,
        subtitle_status=scene.subtitle_status,
    )
    db.session.add(dup)
    db.session.flush()

    reordered = ordered[:insert_pos] + [dup] + ordered[insert_pos:]
    for idx, sc in enumerate(reordered):
        sc.order_index = idx
        sc.scene_number = idx + 1

    _invalidate_approval_if_needed(project)
    project.revision = int(project.revision or 1) + 1
    _record_version_checkpoint(project, user_id, "manual", f"Duplicated scene '{scene.title}'", force=True)
    db.session.commit()
    return serialize_edu_project(project)


def delete_edu_scene(project: EduProject, scene: EduScene, user_id: int) -> Dict[str, Any]:
    ordered = sorted(project.scenes, key=lambda s: (s.order_index, s.id))
    if len(ordered) <= 1:
        raise EduEditorError("A project must contain at least one scene.")

    title = scene.title
    db.session.delete(scene)
    db.session.flush()
    remaining = [s for s in ordered if s.id != scene.id]
    for idx, sc in enumerate(remaining):
        sc.order_index = idx
        sc.scene_number = idx + 1

    _invalidate_approval_if_needed(project)
    project.revision = int(project.revision or 1) + 1
    _record_version_checkpoint(project, user_id, "manual", f"Deleted scene '{title}'", force=True)
    db.session.commit()
    return serialize_edu_project(project)


def reorder_edu_scenes(project: EduProject, user_id: int, ordered_scene_ids: List[int]) -> Dict[str, Any]:
    existing = {s.id: s for s in project.scenes}
    cleaned_ids = [int(sid) for sid in ordered_scene_ids if int(sid) in existing]
    for s in sorted(project.scenes, key=lambda x: (x.order_index, x.id)):
        if s.id not in cleaned_ids:
            cleaned_ids.append(s.id)
    for idx, sid in enumerate(cleaned_ids):
        existing[sid].order_index = idx
        existing[sid].scene_number = idx + 1

    _invalidate_approval_if_needed(project)
    project.revision = int(project.revision or 1) + 1
    _record_version_checkpoint(project, user_id, "manual", "Rearranged scene order", force=True)
    db.session.commit()
    return serialize_edu_project(project)


def regenerate_scene_voiceover(
    project: EduProject,
    scene: EduScene,
    user_id: int,
    *,
    lang: str = "en",
    voice_id: Optional[str] = None,
    sync_duration: bool = True,
    sync_subtitles: bool = True,
) -> Dict[str, Any]:
    """Regenerate speech audio for ONE scene only without consuming credits."""
    target_lang = "pcm" if lang == "pcm" else "en"
    chosen_voice = voice_id if voice_id in ALLOWED_VOICES else (scene.voice_id or project.voice_id or "en-NG-AbeoNeural")
    text = (scene.vo_pcm if target_lang == "pcm" else scene.vo_en) or ""
    if not text.strip() and target_lang == "pcm":
        text = scene.vo_en or ""
    if not text.strip():
        raise EduEditorError(f"Scene {scene.scene_number} has no {target_lang.upper()} narration text to synthesize.")

    mp3_path = _synthesize_tts_to_mp3(text.strip(), voice=chosen_voice)
    try:
        audio_duration = round(probe_media_duration(mp3_path), 2)
        audio_url = _persist_editor_file(mp3_path, "audio/mpeg", "mp3", user_id)
    finally:
        if mp3_path and os.path.exists(mp3_path):
            try:
                os.remove(mp3_path)
            except OSError:
                pass

    scene.voice_id = chosen_voice
    if target_lang == "pcm":
        scene.narration_pcm_url = audio_url
        scene.narration_pcm_duration = audio_duration
        scene.narration_pcm_hash = _text_hash(text)
    else:
        scene.narration_en_url = audio_url
        scene.narration_en_duration = audio_duration
        scene.narration_en_hash = _text_hash(text)

    if sync_duration:
        scene.duration_seconds = round(max(3.0, audio_duration + 0.5), 2)

    if sync_subtitles:
        existing_cues = _json_loads_list(scene.subtitles_json)
        new_cues = build_subtitle_cues_from_text(text, scene.duration_seconds, lang=target_lang)
        merged = _merge_language_cues(existing_cues, target_lang, new_cues)
        scene.subtitles_json = json.dumps(merged)
        scene.subtitle_status = "synced"

    _invalidate_approval_if_needed(project)
    project.revision = int(project.revision or 1) + 1
    _record_version_checkpoint(
        project, user_id, "manual", f"Regenerated {target_lang.upper()} voiceover for Scene {scene.scene_number}", force=True
    )
    db.session.commit()
    return {
        "audio_url": audio_url,
        "duration": audio_duration,
        "lang": target_lang,
        "voice_id": chosen_voice,
        "state": serialize_edu_project(project),
    }


def list_reusable_user_media(project: EduProject, user_id: int) -> Dict[str, Any]:
    """Return existing project assets and user's previously generated Afrigen media (zero credits to reuse)."""
    project_assets = [_serialize_asset(a) for a in project.assets]
    library_items: List[Dict[str, Any]] = []
    seen_urls = {a["url"] for a in project_assets if a}

    gens = (
        Generation.query
        .filter_by(user_id=user_id, status="completed")
        .order_by(Generation.created_at.desc())
        .limit(24)
        .all()
    )
    for g in gens:
        if g.video_url and g.video_url not in seen_urls:
            seen_urls.add(g.video_url)
            library_items.append({
                "library_id": f"gen-vid-{g.id}",
                "asset_kind": "video",
                "source_type": "existing_library",
                "url": g.video_url,
                "thumbnail_url": g.image_url or "",
                "title": (g.original_prompt or "Generated Video")[:90],
                "provider": "afrigen_library",
                "is_ai_generated": True,
                "credit_cost": 0,
            })
        if g.image_url and g.image_url not in seen_urls:
            seen_urls.add(g.image_url)
            library_items.append({
                "library_id": f"gen-img-{g.id}",
                "asset_kind": "image",
                "source_type": "existing_library",
                "url": g.image_url,
                "thumbnail_url": g.image_url,
                "title": (g.original_prompt or "Generated Image")[:90],
                "provider": "afrigen_library",
                "is_ai_generated": True,
                "credit_cost": 0,
            })

    return {
        "project_assets": project_assets,
        "library_assets": library_items,
    }


def attach_existing_or_stock_asset(
    project: EduProject,
    scene: EduScene,
    user_id: int,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    """Attach an existing project asset, library asset, or stock media result at zero credit cost."""
    target = "overlay" if payload.get("target") == "overlay" else "main"
    existing_asset_id = payload.get("asset_id")
    if existing_asset_id is not None:
        asset = db.session.get(EduSceneAsset, int(existing_asset_id))
        if not asset or asset.project_id != project.id:
            raise EduEditorError("Selected project asset was not found.")
    else:
        url = str(payload.get("url") or "").strip()
        if not _is_trusted_media_url(url):
            raise EduEditorError("Selected media URL is invalid or from an unapproved host.")
        kind = payload.get("asset_kind")
        if kind not in {"image", "video", "audio"}:
            kind = "video" if url.lower().endswith((".mp4", ".webm", ".mov")) else "image"
        source_type = str(payload.get("source_type") or "stock_search")[:40]
        if source_type not in {"stock_search", "existing_library", "generated_demo", "uploaded"}:
            source_type = "stock_search"
        ok_t, clean_title = validate_clean_text(payload.get("title") or "Selected media", field_name="Asset title", max_length=250)
        title = clean_title if ok_t else "Selected media"
        attribution = payload.get("attribution") if isinstance(payload.get("attribution"), dict) else {}
        asset = EduSceneAsset(
            project_id=project.id,
            scene_id=scene.id,
            user_id=user_id,
            asset_kind=kind,
            source_type=source_type,
            url=url,
            thumbnail_url=str(payload.get("thumbnail_url") or url)[:990],
            provider=str(payload.get("provider") or source_type)[:60],
            title=title,
            attribution_json=json.dumps(attribution),
            credit_cost=0,
            is_ai_generated=bool(payload.get("is_ai_generated", False)),
        )
        db.session.add(asset)
        db.session.flush()

    if target == "overlay":
        scene.overlay_asset_id = asset.id
    else:
        scene.active_asset_id = asset.id
        scene.asset_status = "ready"

    _invalidate_approval_if_needed(project)
    project.revision = int(project.revision or 1) + 1
    _record_version_checkpoint(
        project,
        user_id,
        "manual",
        f"Replaced Scene {scene.scene_number} {'overlay' if target == 'overlay' else 'visual'} with existing/stock media",
        force=True,
    )
    db.session.commit()
    return serialize_edu_project(project)


def upload_scene_media(
    project: EduProject,
    scene: Optional[EduScene],
    user_id: int,
    file_storage,
    *,
    target: str = "main",
) -> Dict[str, Any]:
    """Validate and upload user-owned image, video, or background music into durable storage (0 credits)."""
    if not file_storage or not getattr(file_storage, "filename", None):
        raise EduEditorError("Choose a file to upload.")

    safe_name = secure_filename(file_storage.filename)
    ext = safe_name.rsplit(".", 1)[1].lower() if "." in safe_name else ""
    mimetype = (getattr(file_storage, "mimetype", None) or "").lower()

    if target == "music" or ext in ALLOWED_AUDIO_UPLOAD_EXTS or mimetype.startswith("audio/"):
        if ext not in ALLOWED_AUDIO_UPLOAD_EXTS:
            raise EduEditorError("Unsupported audio format. Allowed: mp3, wav, m4a, ogg.")
        stream = file_storage.stream
        stream.seek(0, os.SEEK_END)
        size = stream.tell()
        stream.seek(0)
        if size <= 0 or size > MAX_AUDIO_UPLOAD_BYTES:
            raise EduEditorError("Audio upload must be between 1 byte and 20 MB.")
        raw = stream.read()
        url = _persist_editor_bytes(raw, mimetype or "audio/mpeg", ext, user_id)
        asset = EduSceneAsset(
            project_id=project.id,
            scene_id=None,
            user_id=user_id,
            asset_kind="audio",
            source_type="uploaded",
            url=url,
            thumbnail_url="",
            provider="user_upload",
            title=safe_name[:250],
            credit_cost=0,
            is_ai_generated=False,
        )
        db.session.add(asset)
        db.session.flush()
        tl = _json_loads_dict(project.timeline_data)
        tl["music"] = {
            "url": url,
            "title": safe_name[:200],
            "volume": float((tl.get("music") or {}).get("volume", 0.15)),
            "start_time": 0.0,
            "duck_under_narration": True,
        }
        project.timeline_data = json.dumps(tl)
        _invalidate_approval_if_needed(project)
        project.revision = int(project.revision or 1) + 1
        _record_version_checkpoint(project, user_id, "manual", f"Uploaded background music '{safe_name}'", force=True)
        db.session.commit()
        return {"asset": _serialize_asset(asset), "state": serialize_edu_project(project)}

    if ext in ALLOWED_VIDEO_UPLOAD_EXTS or mimetype.startswith("video/"):
        if ext not in ALLOWED_VIDEO_UPLOAD_EXTS:
            raise EduEditorError("Unsupported video format. Allowed: mp4, webm, mov.")
        stream = file_storage.stream
        stream.seek(0, os.SEEK_END)
        size = stream.tell()
        stream.seek(0)
        if size <= 0 or size > MAX_VIDEO_UPLOAD_BYTES:
            raise EduEditorError("Video upload must be between 1 byte and 50 MB.")
        raw = stream.read()
        url = _persist_editor_bytes(raw, mimetype or f"video/{ext}", ext, user_id)
        kind = "video"
    else:
        ok_img, ext_or_err = validate_image_upload(file_storage, max_bytes=10 * 1024 * 1024)
        if not ok_img:
            raise EduEditorError(ext_or_err)
        ext = ext_or_err
        raw = file_storage.stream.read()
        content_type = "image/jpeg" if ext in {"jpg", "jpeg"} else f"image/{ext}"
        url = _persist_editor_bytes(raw, content_type, ext, user_id)
        kind = "image"

    if not scene:
        raise EduEditorError("Target scene is required for visual media uploads.")

    asset = EduSceneAsset(
        project_id=project.id,
        scene_id=scene.id,
        user_id=user_id,
        asset_kind=kind,
        source_type="uploaded",
        url=url,
        thumbnail_url=url,
        provider="user_upload",
        title=safe_name[:250],
        credit_cost=0,
        is_ai_generated=False,
    )
    db.session.add(asset)
    db.session.flush()
    if target == "overlay":
        scene.overlay_asset_id = asset.id
    else:
        scene.active_asset_id = asset.id
        scene.asset_status = "ready"

    _invalidate_approval_if_needed(project)
    project.revision = int(project.revision or 1) + 1
    _record_version_checkpoint(
        project,
        user_id,
        "manual",
        f"Uploaded {kind} for Scene {scene.scene_number}",
        force=True,
    )
    db.session.commit()
    return {"asset": _serialize_asset(asset), "state": serialize_edu_project(project)}


def generate_replacement_asset(
    project: EduProject,
    scene: EduScene,
    user_id: int,
    *,
    kind: str,
    prompt: str,
    duration: str = "5",
    confirm_credit_cost: bool = False,
    idempotency_key: str = "",
    image_url: Optional[str] = None,
) -> Dict[str, Any]:
    """Generate a replacement visual for a single scene with explicit credit confirmation."""
    if kind not in {"demo", "ai_image", "ai_video"}:
        raise EduEditorError("Generation kind must be demo, ai_image, or ai_video.")
    ok_p, clean_prompt = validate_clean_text(
        prompt or scene.visual_direction or scene.title,
        field_name="Visual prompt",
        required=True,
        max_length=2000,
    )
    if not ok_p:
        raise EduEditorError(clean_prompt)

    if kind == "demo":
        asset = _create_default_demo_asset(project, scene, user_id)
        _invalidate_approval_if_needed(project)
        project.revision = int(project.revision or 1) + 1
        _record_version_checkpoint(project, user_id, "manual", f"Regenerated animated demo for Scene {scene.scene_number}", force=True)
        db.session.commit()
        return {"asset": _serialize_asset(asset), "credit_cost": 0, "state": serialize_edu_project(project)}

    clip_dur = "10" if str(duration) == "10" else "5"
    credit_cost = AI_IMAGE_REPLACEMENT_COST if kind == "ai_image" else (
        AI_VIDEO_10S_REPLACEMENT_COST if clip_dur == "10" else AI_VIDEO_5S_REPLACEMENT_COST
    )

    user = db.session.get(User, user_id)
    if not user:
        raise EduEditorError("User account not found.")
    admin_bypass = is_admin(user)
    effective_cost = 0 if admin_bypass else credit_cost

    if effective_cost > 0 and not confirm_credit_cost:
        return {
            "confirmation_required": True,
            "credit_cost": effective_cost,
            "kind": kind,
            "message": f"Generating this replacement {kind.replace('_', ' ')} costs {effective_cost} credits.",
        }

    idem = (idempotency_key or "").strip()[:120]
    if idem:
        existing_ledger = CreditLedger.query.filter(
            CreditLedger.user_id == user_id,
            CreditLedger.reason.like(f"%[{idem}]%"),
        ).first()
        if existing_ledger:
            return {"duplicate": True, "credit_cost": 0, "state": serialize_edu_project(project)}

    charged = False
    if effective_cost > 0:
        tag = f" [{idem}]" if idem else ""
        ok_charge, err_charge = deduct_credits_atomic(
            user_id,
            effective_cost,
            reason=f"Educational Editor {kind} replacement (scene {scene.id}){tag}",
        )
        if not ok_charge:
            db.session.rollback()
            raise EduEditorError(f"This generation needs {effective_cost} credits. Please top up and try again.")
        charged = True
        db.session.commit()

    attribution_meta: Dict[str, Any] = {}
    try:
        if kind == "ai_image":
            from services.cloudflare_ai import generate_cloudflare_image
            from services.educational_prompt import record_educational_ai_usage
            res = generate_cloudflare_image(
                prompt=f"{clean_prompt}. Wide 16:9 educational illustration, crisp studio lighting, no text.",
                aspect_ratio="16:9",
            )
            if not res or not res.get("success") or not res.get("image_url"):
                raise RuntimeError((res or {}).get("error") or "AI image generation failed.")
            asset_url = res["image_url"]
            asset_kind = "image"
            source_type = "ai_image"
            provider = res.get("provider") or "cloudflare_workers_ai"
            record_educational_ai_usage(
                task_type="image_generation",
                provider=provider,
                model_id=os.environ.get("CLOUDFLARE_IMAGE_MODEL", "@cf/black-forest-labs/flux-1-schnell"),
                estimated_cost_usd=0.0,
                status="success",
                user_id=user_id,
                project_id=project.id,
                scene_id=scene.id,
            )
        else:
            from services.educational_video_gen import generate_educational_video_persistent
            src_img = (image_url or "").strip() or None
            if src_img and not _is_trusted_media_url(src_img):
                raise EduEditorError("Source image URL for image-to-video is not from an approved media source.")
            fal_idem = idem or f"edu-scene-replace:{project.id}:{scene.id}:{uuid.uuid4().hex[:12]}"
            res = generate_educational_video_persistent(
                user_id=user_id,
                prompt=f"{clean_prompt}. 16:9 educational cinematography, smooth real-world motion, no text.",
                idempotency_key=fal_idem,
                scene_number=int(scene.scene_number or 1),
                project_id=project.id,
                scene_id=scene.id,
                duration_seconds=int(clip_dur),
                aspect_ratio=project.aspect_ratio or "16:9",
                source_image_url=src_img,
                credit_cost=effective_cost,
                credit_charged=charged,
                reuse_unchanged=True,
            )
            if not res or not res.get("success") or not res.get("video_url"):
                raise RuntimeError((res or {}).get("error") or "AI video generation failed.")
            asset_url = res["video_url"]
            asset_kind = "video"
            source_type = "ai_video"
            provider = res.get("model_id") or "minimax/h3-max-turbo"
            attribution_meta = {
                "provider_job_id": res.get("provider_job_id"),
                "validation": res.get("validation") or {},
                "estimated_cost_usd": res.get("estimated_cost_usd", 0.0),
                "reused": bool(res.get("reused")),
            }
    except Exception as exc:
        if charged:
            refund_tag = f" [{idem}]" if idem else ""
            refund_reason = f"Refund failed Educational Editor {kind} (scene {scene.id}){refund_tag}"
            already_refunded = bool(
                idem and CreditLedger.query.filter(
                    CreditLedger.user_id == user_id,
                    CreditLedger.delta > 0,
                    CreditLedger.reason.like(f"%[{idem}]%"),
                ).first()
            )
            if not already_refunded:
                payer = db.session.get(User, user_id)
                if payer:
                    payer.credits = int(payer.credits or 0) + effective_cost
                    db.session.add(CreditLedger(
                        user_id=user_id,
                        delta=effective_cost,
                        reason=refund_reason,
                    ))
                    db.session.commit()
        raise EduEditorError(str(exc)) from exc

    asset = EduSceneAsset(
        project_id=project.id,
        scene_id=scene.id,
        user_id=user_id,
        asset_kind=asset_kind,
        source_type=source_type,
        url=asset_url,
        thumbnail_url=asset_url if asset_kind == "image" else "",
        provider=provider[:60],
        title=clean_prompt[:180],
        attribution_json=json.dumps(attribution_meta) if attribution_meta else None,
        duration_seconds=float(clip_dur) if asset_kind == "video" else None,
        credit_cost=effective_cost,
        is_ai_generated=True,
    )
    db.session.add(asset)
    db.session.flush()
    scene.active_asset_id = asset.id
    scene.asset_status = "ready"

    _invalidate_approval_if_needed(project)
    project.revision = int(project.revision or 1) + 1
    _record_version_checkpoint(
        project,
        user_id,
        "manual",
        f"Generated AI {asset_kind} for Scene {scene.scene_number}",
        force=True,
    )
    db.session.commit()
    return {"asset": _serialize_asset(asset), "credit_cost": effective_cost, "state": serialize_edu_project(project)}


def restore_project_version(project: EduProject, version_id: int, user_id: int) -> Dict[str, Any]:
    """Restore an older version by creating a NEW version checkpoint (preserving history)."""
    version = db.session.get(EduProjectVersion, int(version_id))
    if not version or version.project_id != project.id:
        raise EduEditorError("Version snapshot not found.")

    snap = _json_loads_dict(version.snapshot_json)
    snap_proj = snap.get("project") or {}
    snap_scenes = snap.get("scenes") or []
    if not snap_scenes:
        raise EduEditorError("Version snapshot contains no scenes.")

    project.title = str(snap_proj.get("title") or project.title)[:290]
    project.course = str(snap_proj.get("course") or "")[:250]
    project.lesson = str(snap_proj.get("lesson") or project.title)[:290]
    project.sop_text = str(snap_proj.get("sop_text") or "")[:4000]
    if snap_proj.get("language_mode") in ALLOWED_LANGUAGES:
        project.language_mode = snap_proj["language_mode"]
    if snap_proj.get("visual_mode") in ALLOWED_VISUAL_MODES:
        project.visual_mode = snap_proj["visual_mode"]
    if snap_proj.get("voice_id") in ALLOWED_VOICES:
        project.voice_id = snap_proj["voice_id"]
    if snap.get("timeline"):
        project.timeline_data = json.dumps(snap["timeline"])

    asset_ids = {a.id for a in project.assets}
    existing_by_uid = {s.scene_uid: s for s in project.scenes}
    kept_uids = set()

    for idx, sc_data in enumerate(snap_scenes):
        uid = str(sc_data.get("scene_uid") or uuid.uuid4())
        kept_uids.add(uid)
        sc = existing_by_uid.get(uid)
        if not sc:
            sc = EduScene(project_id=project.id, scene_uid=uid)
            db.session.add(sc)
        sc.order_index = idx
        sc.scene_number = idx + 1
        sc.section_type = sc_data.get("section_type") or "scene"
        sc.title = str(sc_data.get("title") or f"Scene {idx + 1}")[:250]
        sc.description = sc_data.get("description") or ""
        sc.visual_direction = sc_data.get("visual_direction") or ""
        sc.callout = sc_data.get("callout") or ""
        sc.vo_en = sc_data.get("vo_en") or ""
        sc.vo_pcm = sc_data.get("vo_pcm") or ""
        sc.voice_id = sc_data.get("voice_id") or project.voice_id
        sc.duration_seconds = max(2.0, float(sc_data.get("duration_seconds") or 8.0))
        sc.transition_type = sc_data.get("transition_type") or "crossfade"
        sc.transition_duration = float(sc_data.get("transition_duration") or 0.5)
        aid = sc_data.get("active_asset_id")
        sc.active_asset_id = int(aid) if (aid is not None and int(aid) in asset_ids) else None
        oid = sc_data.get("overlay_asset_id")
        sc.overlay_asset_id = int(oid) if (oid is not None and int(oid) in asset_ids) else None
        sc.overlay_settings_json = json.dumps(sc_data.get("overlay_settings") or {})
        sc.narration_en_url = sc_data.get("narration_en_url")
        sc.narration_en_duration = sc_data.get("narration_en_duration")
        sc.narration_en_hash = sc_data.get("narration_en_hash")
        sc.narration_pcm_url = sc_data.get("narration_pcm_url")
        sc.narration_pcm_duration = sc_data.get("narration_pcm_duration")
        sc.narration_pcm_hash = sc_data.get("narration_pcm_hash")
        sc.audio_offset_seconds = float(sc_data.get("audio_offset_seconds") or 0.0)
        sc.subtitles_json = json.dumps(sc_data.get("subtitles") or [])
        sc.asset_status = "ready" if sc.active_asset_id else "pending"
        sc.subtitle_status = sc_data.get("subtitle_status") or "synced"

    for sc in list(project.scenes):
        if sc.scene_uid not in kept_uids:
            db.session.delete(sc)

    db.session.flush()
    _invalidate_approval_if_needed(project)
    project.revision = int(project.revision or 1) + 1
    _record_version_checkpoint(
        project,
        user_id,
        "restore",
        f"Restored version v{version.version_number}",
        force=True,
    )
    db.session.commit()
    return serialize_edu_project(project)


def validate_project_for_production(project: EduProject) -> Tuple[bool, List[str], List[str]]:
    """Validate scenes, ordering, assets, narration, subtitles, and timing before approval/production."""
    errors: List[str] = []
    warnings: List[str] = []
    ordered = sorted(project.scenes, key=lambda s: (s.order_index, s.id))
    if not ordered:
        errors.append("Project must have at least one scene.")
        return False, errors, warnings

    asset_map = {a.id: a for a in project.assets}
    total_dur = 0.0
    for idx, sc in enumerate(ordered, start=1):
        if not (sc.title or "").strip():
            errors.append(f"Scene {idx} is missing a title.")
        dur = float(sc.duration_seconds or 0.0)
        if dur < 2.0 or dur > 600.0:
            errors.append(f"Scene {idx} duration must be between 2 and 600 seconds.")
        total_dur += max(0.0, dur)

        if project.language_mode in {"en", "both"} and not (sc.vo_en or "").strip():
            errors.append(f"Scene {idx} requires English narration.")
        if project.language_mode in {"pcm", "both"} and not ((sc.vo_pcm or "").strip() or (sc.vo_en or "").strip()):
            errors.append(f"Scene {idx} requires Nigerian Pidgin narration.")

        if sc.active_asset_id is not None and sc.active_asset_id not in asset_map:
            errors.append(f"Scene {idx} references a missing visual asset.")
        elif sc.active_asset_id is None and not (sc.visual_direction or "").strip():
            errors.append(f"Scene {idx} has no visual asset or visual direction.")

        cues = _json_loads_list(sc.subtitles_json)
        if (sc.vo_en or sc.vo_pcm) and not cues:
            warnings.append(f"Scene {idx} has narration without subtitle cues (auto-sync will be used).")
        for cue in cues:
            try:
                cs, ce = float(cue.get("start", 0)), float(cue.get("end", 0))
            except (TypeError, ValueError):
                errors.append(f"Scene {idx} contains an invalid subtitle timestamp.")
                break
            if cs < 0 or ce <= cs or ce > dur + 1.0:
                errors.append(f"Scene {idx} subtitle timing ({cs}s–{ce}s) exceeds scene duration ({dur}s).")
                break

    if total_dur <= 0:
        errors.append("Total timeline duration must be greater than zero.")

    return len(errors) == 0, errors, warnings


def approve_project_for_production(project: EduProject, user_id: int) -> Dict[str, Any]:
    """Validate and lock an approved version checkpoint ready for final production."""
    ok, errors, _warnings = validate_project_for_production(project)
    if not ok:
        raise EduEditorError(" ".join(errors))

    # Ensure every scene without an explicit asset gets a demo asset record
    for sc in project.scenes:
        if not sc.active_asset_id:
            _create_default_demo_asset(project, sc, user_id)
        if not _json_loads_list(sc.subtitles_json) and (sc.vo_en or sc.vo_pcm):
            _sync_all_scene_subtitles(sc, project.language_mode)

    db.session.flush()
    version = _record_version_checkpoint(
        project,
        user_id,
        "pre_approval",
        f"Approved for final production ({len(project.scenes)} scenes)",
        force=True,
    )
    project.status = "approved"
    project.approved_version_id = version.id if version else None
    project.approved_at = _utcnow()
    project.revision = int(project.revision or 1) + 1
    db.session.commit()
    return serialize_edu_project(project)


def submit_approved_project_for_production(
    app_obj,
    project: EduProject,
    user_id: int,
    *,
    idempotency_key: str,
    sync: bool = False,
    approved_credit_cost: Optional[int] = None,
) -> Tuple[bool, Dict[str, Any]]:
    """Create an immutable production snapshot, charge once idempotently, and enqueue rendering."""
    idem = (idempotency_key or "").strip()[:150]
    if not idem:
        raise EduEditorError("Missing production idempotency key.")

    existing_job = EduProductionJob.query.filter_by(idempotency_key=idem).first()
    if existing_job:
        return True, {
            "duplicate": True,
            "edu_job_id": existing_job.id,
            "job_id": existing_job.user_content_id,
            "status": existing_job.status,
            "credit_cost": existing_job.credit_cost,
        }

    if project.approved_version_id:
        active_same_version = EduProductionJob.query.filter(
            EduProductionJob.project_id == project.id,
            EduProductionJob.version_id == project.approved_version_id,
            EduProductionJob.status.in_(("queued", "processing")),
        ).first()
        if active_same_version:
            return True, {
                "duplicate": True,
                "edu_job_id": active_same_version.id,
                "job_id": active_same_version.user_content_id,
                "status": active_same_version.status,
                "credit_cost": active_same_version.credit_cost,
            }

    if project.status != "approved" or not project.approved_version_id:
        raise EduEditorError("Project must be approved before producing the final video. Any edits require re-approval.")

    ok, errors, _warnings = validate_project_for_production(project)
    if not ok:
        raise EduEditorError(" ".join(errors))

    approved_version = db.session.get(EduProjectVersion, project.approved_version_id)
    if approved_version and approved_version.project_id == project.id:
        snapshot = _json_loads_dict(approved_version.snapshot_json)
    else:
        snapshot = build_project_snapshot(project)

    total_duration = float((snapshot.get("project") or {}).get("total_duration_seconds") or 0.0)
    user = db.session.get(User, user_id)
    if not user:
        raise EduEditorError("User account not found.")

    cost_estimate = estimate_educational_production_cost(snapshot)
    requested_approval = approved_credit_cost
    if requested_approval is None:
        raise EduEditorError("Please review and approve the production credit estimate before generation.")
    try:
        requested_approval = int(requested_approval)
    except (TypeError, ValueError):
        raise EduEditorError("Invalid production credit approval. Review the estimate and approve it again.")
    if requested_approval != cost_estimate["total_credits"]:
        raise EduEditorError("The production cost has changed. Review the updated estimate and approve it again.")
    credit_cost = 0 if is_admin(user) else cost_estimate["total_credits"]
    fal_credit_cost = 0 if is_admin(user) else cost_estimate["fal_credits"]
    finishing_fee = 0 if is_admin(user) else cost_estimate["finishing_fee"]
    charged = False
    # Check the full approved quote, but collect only FAL scene costs now.
    # The finishing fee is collected only after the final MP4 is validated and stored.
    if credit_cost > 0 and int(user.credits or 0) < credit_cost:
        db.session.rollback()
        return False, {
            "error": f"This video needs {credit_cost} credits. Please top up your balance and try again.",
            "credit_cost": credit_cost,
            "status_code": 402,
        }
    if fal_credit_cost > 0:
        ok_charge, err_charge = deduct_credits_atomic(
            user_id,
            fal_credit_cost,
            reason=f"Educational Studio FAL scenes [{idem}]",
        )
        if not ok_charge:
            db.session.rollback()
            return False, {
                "error": f"The FAL scenes need {fal_credit_cost} credits. Please top up your balance and try again.",
                "credit_cost": credit_cost,
                "status_code": 402,
            }
        charged = True

    # Build human-readable script body for compatibility with admin monitors
    script_lines = [
        f"Course: {project.course or 'Educational Lesson'}",
        f"Lesson: {project.title}",
        "",
    ]
    for sc in snapshot.get("scenes") or []:
        script_lines.extend([
            f"SCENE {sc['scene_number']} — {sc['title']}",
            f"Visual Direction: {sc.get('visual_direction') or ''}",
            f"On-Screen Callout: {sc.get('callout') or ''}",
            f"[Voiceover - English (EN)]: {sc.get('vo_en') or ''}",
            f"[Voiceover - Nigerian Pidgin (PCM)]: {sc.get('vo_pcm') or ''}",
            "",
        ])
    raw_script = "\n".join(script_lines)

    uc = UserContent(
        user_id=user_id,
        content_type="video",
        title=f"{project.title} (1080p Master)"[:300],
        summary=(project.course or "Educational Studio")[:500],
        body=raw_script,
        status="processing" if sync else "queued",
        source="script_studio",
        provider_used=f"afrigen_1080p_hybrid_editor",
        content_metadata="{}",
    )
    db.session.add(uc)
    db.session.flush()

    prod_job = EduProductionJob(
        project_id=project.id,
        user_id=user_id,
        version_id=project.approved_version_id,
        user_content_id=uc.id,
        idempotency_key=idem,
        approved_snapshot_json=json.dumps(snapshot),
        status="processing" if sync else "queued",
        total_duration_seconds=round(total_duration, 2),
        credit_cost=credit_cost,
        credit_charged=charged,
        credit_refunded=False,
    )
    db.session.add(prod_job)
    db.session.flush()

    uc.content_metadata = json.dumps({
        "progress": 5 if sync else 0,
        "stage": "Starting approved Hybrid Editor production..." if sync else "Queued approved version for 1080p production...",
        "language_mode": project.language_mode,
        "visual_mode": project.visual_mode,
        "voice_id": project.voice_id,
        "scenes_count": len(snapshot.get("scenes") or []),
        "target_duration_minutes": int(project.target_duration_minutes or 3),
        "approved_timeline_seconds": round(total_duration, 2),
        "credit_cost": fal_credit_cost,
        "approved_total_credit_cost": credit_cost,
        "credit_fal_cost": fal_credit_cost,
        "credit_finishing_fee": finishing_fee,
        "credit_finishing_charged": False,
        "credit_charged": charged,
        "credit_refunded": False,
        "edu_project_id": project.id,
        "edu_production_job_id": prod_job.id,
        "edu_version_id": project.approved_version_id,
        "outputs": {},
    })

    project.latest_user_content_id = uc.id
    project.status = "rendering" if sync else "queued"
    db.session.commit()

    if sync:
        from services.instructional_video import produce_approved_edu_project
        try:
            result = produce_approved_edu_project(prod_job.id)
            return True, {
                "edu_job_id": prod_job.id,
                "job_id": uc.id,
                "credit_cost": credit_cost,
                **result,
            }
        except Exception as exc:
            logger.exception("Synchronous Hybrid Editor production failed for edu_job %s", prod_job.id)
            return False, {"edu_job_id": prod_job.id, "job_id": uc.id, "error": str(exc)}

    if not (app_obj and app_obj.config.get("TESTING")):
        _trigger_educational_video_worker(uc.id)

    return True, {
        "edu_job_id": prod_job.id,
        "job_id": uc.id,
        "status": "queued",
        "credit_cost": credit_cost,
        "scenes": len(snapshot.get("scenes") or []),
    }


def build_scene_poster_svg(project: EduProject, scene: EduScene) -> str:
    """Render a lightweight vector storyboard card SVG for instant zero-RAM thumbnails."""
    import html
    title = html.escape((scene.title or f"Scene {scene.scene_number}")[:56])
    callout = html.escape((scene.callout or scene.visual_direction or "Educational visual scene")[:92])
    course = html.escape((project.course or "Afrigen Educational Studio")[:48])
    dur = f"{float(scene.duration_seconds or 8.0):.1f}s"
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 640 360" width="640" height="360">'
        '<defs><linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">'
        '<stop offset="0%" stop-color="#0f172a"/><stop offset="100%" stop-color="#1e293b"/>'
        '</linearGradient></defs>'
        '<rect width="640" height="360" fill="url(#bg)"/>'
        '<rect x="24" y="24" width="592" height="312" rx="16" fill="#131e31" stroke="#334155" stroke-width="2"/>'
        f'<text x="48" y="98" fill="#f5c65d" font-family="sans-serif" font-size="14" font-weight="700">{course} · SCENE {scene.scene_number} · {dur}</text>'
        f'<text x="48" y="150" fill="#f8fafc" font-family="sans-serif" font-size="24" font-weight="700">{title}</text>'
        f'<text x="48" y="192" fill="#cbd5e1" font-family="sans-serif" font-size="15">{callout}</text>'
        '<rect x="48" y="258" width="210" height="34" rx="17" fill="#292114" stroke="#d6ad65" stroke-width="1"/>'
        '<text x="68" y="280" fill="#f5c65d" font-family="sans-serif" font-size="13" font-weight="600">Animated Demonstration</text>'
        '</svg>'
    )
