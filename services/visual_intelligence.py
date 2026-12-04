"""Lesson-aware visual planning and safe scene asset selection.

This module deliberately separates planning from providers. Stock-library and
FAL adapters are injected by the caller, making it possible to test the
selection policy without network access or paid generation.
"""
from __future__ import annotations

import re
import os
import time
import requests
from typing import Any, Callable, Dict, Iterable, List, Optional


_ACTIONS = (
    ("loosen", r"\bloosen(?:s|ed|ing)?\b"),
    ("tighten", r"\btighten(?:s|ed|ing)?\b"),
    ("align", r"\balign(?:s|ed|ment|ing)?\b"),
    ("position", r"\bposition(?:s|ed|ing)?\b"),
    ("attach", r"\battach(?:es|ed|ing)?\b"),
    ("detach", r"\bdetach(?:es|ed|ing)?\b"),
    ("remove", r"\bremov(?:e|es|ed|ing)\b"),
    ("install", r"\binstall(?:s|ed|ing)?\b"),
    ("adjust", r"\badjust(?:s|ed|ment|ing)?\b"),
    ("rotate", r"\brotat(?:e|es|ed|ing)\b"),
    ("turn", r"\bturn(?:s|ed|ing)?\b"),
    ("calibrate", r"\bcalibrat(?:e|es|ed|ion|ing)\b"),
    ("measure", r"\bmeasur(?:e|es|ed|ing|ement)\b"),
    ("test", r"\btest(?:s|ed|ing)?\b"),
    ("cut", r"\bcut(?:s|ting)?\b"),
    ("trim", r"\btrim(?:s|med|ming)?\b"),
    ("blend", r"\bblend(?:s|ed|ing)?\b"),
    ("assemble", r"\bassembl(?:e|es|ed|ing)\b"),
    ("disassemble", r"\bdisassembl(?:e|es|ed|ing)\b"),
    ("cycle", r"\bcycl(?:e|es|ed|ing)\b"),
)
_ACTION_REGEX = [(name, re.compile(pattern, re.IGNORECASE)) for name, pattern in _ACTIONS]


def _scene_text(scene: Dict[str, Any]) -> str:
    return " ".join(
        str(scene.get(key) or "")
        for key in ("title", "visual_direction", "vo_en", "vo_pcm")
    ).strip()


def _actions_for_scene(scene: Dict[str, Any]) -> List[str]:
    text = _scene_text(scene)
    return [name for name, pattern in _ACTION_REGEX if pattern.search(text)]


def _visual_type(scene: Dict[str, Any], actions: List[str]) -> str:
    text = _scene_text(scene).lower()
    if actions:
        return "practical_demonstration"
    if any(term in text for term in ("motor", "electromagnetic", "mechanism", "how it works", "internal")):
        return "mechanism_animation"
    if any(term in text for term in ("anatomy", "parts", "components", "identify", "comparison", "versus")):
        return "labelled_diagram"
    return "real_world_footage"


def build_visual_intelligence_plan(parsed_script: Dict[str, Any]) -> Dict[str, Any]:
    """Create explicit visual requirements for every parsed lesson scene."""
    scenes = parsed_script.get("scenes") or []
    planned = []
    for index, scene in enumerate(scenes, start=1):
        actions = _actions_for_scene(scene)
        scene_number = int(scene.get("scene_number") or index)
        title = str(scene.get("title") or f"Scene {scene_number}").strip()
        direction = str(scene.get("visual_direction") or title).strip()
        visual_type = _visual_type(scene, actions)
        query_terms = [parsed_script.get("course", ""), parsed_script.get("lesson", ""), title, direction]
        search_query = " ".join(str(term).strip() for term in query_terms if term)
        planned.append({
            "scene_number": scene_number,
            "title": title,
            "visual_type": visual_type,
            "required_actions": actions,
            "visual_brief": direction,
            "stock_search_query": search_query[:500],
            "fallback_duration_seconds": 2 if visual_type == "practical_demonstration" else 0,
            "source_priority": ["uploaded", "approved_stock", "generated_fallback"],
            "requires_motion": visual_type == "practical_demonstration",
        })
    return {
        "version": 1,
        "course": str(parsed_script.get("course") or ""),
        "lesson": str(parsed_script.get("lesson") or ""),
        "requires_practical_visuals": any(item["requires_motion"] for item in planned),
        "scenes": planned,
    }


def build_action_clip_prompt(scene_plan: Dict[str, Any]) -> str:
    """Describe only the missing physical action; keep generated clips concise."""
    actions = ", ".join(scene_plan.get("required_actions") or []) or "the demonstrated procedure"
    return (
        f"Create a realistic instructional close-up showing: {scene_plan.get('visual_brief') or scene_plan.get('title')}. "
        f"The visible action must clearly include {actions}. Show an adult instructor's hands, "
        "the correct tool, the contact point, and the complete physical movement in the correct order. "
        "Use mechanically plausible equipment, stable framing, natural motion, and a clean training workspace. "
        "One continuous practical action only; no talking head, slideshow, text, labels, logos, or watermark."
    )


def pixabay_stock_video_search(
    query: str,
    scene_plan: Dict[str, Any],
    *,
    cache: Optional[Dict[str, Any]] = None,
    now: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Search Pixabay videos with a 24-hour job-metadata cache.

    Results are only marked suitable when tags support both the required
    physical action and the lesson subject. A missing API key is a safe no-op.
    """
    api_key = (os.environ.get("PIXABAY_API_KEY") or "").strip()
    if not api_key:
        return []
    clean_query = re.sub(r"[^a-zA-Z0-9 ]+", " ", str(query or "")).strip()[:100]
    if not clean_query:
        return []
    cache = cache if isinstance(cache, dict) else {}
    timestamp = float(now if now is not None else time.time())
    cached = cache.get(clean_query)
    if isinstance(cached, dict) and timestamp - float(cached.get("cached_at") or 0) < 86400:
        return list(cached.get("candidates") or [])

    try:
        response = requests.get(
            "https://pixabay.com/api/videos/",
            params={"key": api_key, "q": clean_query, "safesearch": "true", "per_page": 12},
            timeout=(10, 25),
        )
        response.raise_for_status()
        payload = response.json()
    except Exception:
        return []

    required_actions = [str(x).lower() for x in (scene_plan.get("required_actions") or [])]
    scene_text = " ".join(str(scene_plan.get(k) or "") for k in ("title", "visual_brief")).lower()
    subject_terms = {
        term for term in re.findall(r"[a-z]{4,}", scene_text)
        if term not in {"showing", "scene", "closeup", "close", "shot", "video", "visual", "lesson", "practical"}
    }
    candidates = []
    for hit in payload.get("hits") or []:
        tags = str(hit.get("tags") or "").lower()
        video_variants = hit.get("videos") or {}
        variant = video_variants.get("large") or video_variants.get("medium") or video_variants.get("small") or {}
        url = variant.get("url")
        page_url = hit.get("pageURL")
        if not url or not page_url or not url.startswith("https://") or not page_url.startswith("https://"):
            continue
        action_match = bool(required_actions and any(re.search(rf"\\b{re.escape(action)}\\b", tags) for action in required_actions))
        subject_match = any(term in tags for term in subject_terms)
        candidates.append({
            "url": url,
            "source_url": page_url,
            "license": "Pixabay Content License",
            "author": str(hit.get("user") or ""),
            "asset_id": str(hit.get("id") or ""),
            "tags": tags,
            "width": int(variant.get("width") or 0),
            "height": int(variant.get("height") or 0),
            "duration": int(hit.get("duration") or 0),
            "suitable": bool(action_match and subject_match),
        })
    cache[clean_query] = {"cached_at": timestamp, "candidates": candidates}
    return candidates


def _licensed_stock_asset(candidate: Any) -> bool:
    """Require a source URL and explicit licence metadata before accepting stock."""
    if not isinstance(candidate, dict) or not candidate.get("url"):
        return False
    licence = candidate.get("license") or candidate.get("licence")
    source_url = candidate.get("source_url") or candidate.get("page_url")
    return bool(licence and source_url and candidate.get("suitable", True))


def resolve_scene_visual(
    scene_plan: Dict[str, Any],
    *,
    uploaded_assets: Optional[Dict[int, Dict[str, Any]]] = None,
    stock_search: Optional[Callable[[str, Dict[str, Any]], Iterable[Dict[str, Any]]]] = None,
    fal_generate: Optional[Callable[[str, int], Dict[str, Any]]] = None,
    allow_paid_generation: bool = False,
    credits_approved: bool = False,
) -> Dict[str, Any]:
    """Select uploaded > licensed stock > opt-in FAL; never substitute filler."""
    number = int(scene_plan.get("scene_number") or 0)
    uploaded = (uploaded_assets or {}).get(number)
    if isinstance(uploaded, dict) and uploaded.get("url"):
        return {"status": "selected", "source": "uploaded", "asset": uploaded, "scene_number": number}

    if stock_search:
        try:
            candidates = stock_search(str(scene_plan.get("stock_search_query") or ""), scene_plan) or []
            for candidate in candidates:
                if _licensed_stock_asset(candidate):
                    return {"status": "selected", "source": "approved_stock", "asset": candidate, "scene_number": number}
        except Exception:
            # A stock outage must not cause unrelated footage to be used.
            pass

    if allow_paid_generation and credits_approved and fal_generate:
        duration = int(scene_plan.get("fallback_duration_seconds") or 2)
        duration = max(2, min(duration, 2))
        try:
            result = fal_generate(build_action_clip_prompt(scene_plan), duration)
            if isinstance(result, dict) and result.get("success") and result.get("url"):
                return {
                    "status": "selected",
                    "source": "generated_fallback",
                    "asset": result,
                    "duration_seconds": duration,
                    "scene_number": number,
                }
        except Exception:
            pass

    return {
        "status": "missing",
        "source": None,
        "scene_number": number,
        "reason": "No suitable real footage was found; paid generation was not approved or did not complete.",
    }
