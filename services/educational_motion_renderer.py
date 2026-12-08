"""Zero-FAL animated demonstration video renderer for Educational Studio.

Generates scene-specific, step-by-step animated 16:9 MP4 demonstrations
(process flows, cycle loops, mechanical cutaways, comparisons, and data
charts) using Pillow vector/canvas-style drawing piped directly into FFmpeg.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import subprocess
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFont

logger = logging.getLogger(__name__)

DEMO_WIDTH = 1280
DEMO_HEIGHT = 720
DEMO_FPS = 18

THEMES: Dict[str, Dict[str, Tuple[int, int, int]]] = {
    "amber": {
        "bg": (10, 16, 29),
        "grid": (20, 32, 54),
        "panel": (18, 28, 46),
        "panel_alt": (24, 37, 60),
        "border": (52, 72, 104),
        "accent": (245, 166, 35),
        "accent_soft": (120, 82, 22),
        "secondary": (56, 189, 248),
        "success": (52, 211, 153),
        "text": (244, 247, 252),
        "muted": (156, 173, 198),
    },
    "cyan": {
        "bg": (8, 17, 30),
        "grid": (18, 36, 58),
        "panel": (15, 29, 48),
        "panel_alt": (22, 40, 64),
        "border": (46, 82, 118),
        "accent": (56, 189, 248),
        "accent_soft": (22, 86, 122),
        "secondary": (245, 166, 35),
        "success": (52, 211, 153),
        "text": (244, 247, 252),
        "muted": (154, 176, 202),
    },
    "emerald": {
        "bg": (9, 19, 24),
        "grid": (18, 38, 46),
        "panel": (15, 31, 39),
        "panel_alt": (22, 44, 54),
        "border": (45, 86, 98),
        "accent": (52, 211, 153),
        "accent_soft": (22, 92, 68),
        "secondary": (245, 166, 35),
        "success": (96, 165, 250),
        "text": (244, 249, 248),
        "muted": (154, 182, 178),
    },
    "coral": {
        "bg": (16, 14, 28),
        "grid": (30, 26, 52),
        "panel": (24, 22, 42),
        "panel_alt": (34, 30, 56),
        "border": (68, 60, 108),
        "accent": (251, 113, 133),
        "accent_soft": (118, 42, 58),
        "secondary": (245, 166, 35),
        "success": (52, 211, 153),
        "text": (248, 246, 252),
        "muted": (176, 168, 198),
    },
}

VALID_MODES = {
    "process_flow",
    "cycle_loop",
    "mechanical_cutaway",
    "comparison_split",
    "data_chart",
}

VALID_MECHANISMS = {
    "rotary_and_oscillating",
    "caliper_gap",
    "flow_pipe",
    "wave_signal",
    "gear_train",
}


def _resolve_fonts() -> Dict[str, Any]:
    """Load DejaVu fonts from Pillow or system paths with safe fallback."""
    try:
        import PIL
        pil_root = os.path.dirname(os.path.abspath(PIL.__file__))
    except Exception:
        pil_root = ""

    regular_candidates = [
        os.path.join(pil_root, "fonts", "DejaVuSans.ttf"),
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "C:\\Windows\\Fonts\\segoeui.ttf",
        "C:\\Windows\\Fonts\\arial.ttf",
    ]
    bold_candidates = [
        os.path.join(pil_root, "fonts", "DejaVuSans-Bold.ttf"),
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "C:\\Windows\\Fonts\\segoeuib.ttf",
        "C:\\Windows\\Fonts\\arialbd.ttf",
    ]
    reg_path = next((p for p in regular_candidates if p and os.path.isfile(p)), None)
    bold_path = next((p for p in bold_candidates if p and os.path.isfile(p)), None) or reg_path

    def _load(path: Optional[str], size: int):
        if path:
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                pass
        return ImageFont.load_default()

    return {
        "title": _load(bold_path, 30),
        "subtitle": _load(reg_path, 19),
        "heading": _load(bold_path, 22),
        "body": _load(reg_path, 17),
        "small": _load(reg_path, 14),
        "badge": _load(bold_path, 14),
        "metric": _load(bold_path, 26),
    }


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * max(0.0, min(1.0, t))


def _ease_out(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return 1.0 - (1.0 - t) ** 3


def _blend(c1: Tuple[int, int, int], c2: Tuple[int, int, int], t: float) -> Tuple[int, int, int]:
    t = max(0.0, min(1.0, t))
    return (
        int(_lerp(c1[0], c2[0], t)),
        int(_lerp(c1[1], c2[1], t)),
        int(_lerp(c1[2], c2[2], t)),
    )


def _wrap_lines(text: str, max_chars: int, max_lines: int = 3) -> List[str]:
    words = str(text or "").split()
    if not words:
        return []
    lines: List[str] = []
    current = ""
    for word in words:
        candidate = f"{current} {word}".strip()
        if len(candidate) <= max_chars:
            current = candidate
        else:
            if current:
                lines.append(current)
            current = word[:max_chars]
            if len(lines) >= max_lines:
                break
    if current and len(lines) < max_lines:
        lines.append(current)
    return lines[:max_lines]


def _extract_steps_from_text(scene: Dict[str, Any]) -> List[Dict[str, str]]:
    """Build concrete 3-4 demonstration steps from scene narration & visual direction."""
    title = str(scene.get("title") or "Concept Demonstration").strip()
    visual = str(scene.get("visual_direction") or "").strip()
    callout = str(scene.get("callout") or "").strip()
    vo = str(scene.get("vo_en") or scene.get("vo_pcm") or "").strip()

    combined = f"{visual}. {vo}".strip()
    raw_clauses = [
        c.strip(" .,:;-")
        for c in re.split(r"[.;!?]+|\bthen\b|\band\b(?=\s+[a-z]+\s+)", combined, flags=re.IGNORECASE)
        if len(c.strip()) >= 12
    ]

    steps: List[Dict[str, str]] = []
    icons = ["gear", "bolt", "arrow", "check"]
    for idx, clause in enumerate(raw_clauses[:4]):
        words = clause.split()
        label = " ".join(words[:4]).strip().title()
        if len(label) > 28:
            label = label[:25].rstrip() + "..."
        detail = " ".join(words[:14]).strip()
        metric_match = re.search(r"\b\d+(?:\.\d+)?(?:\s*(?:mm|cm|m|%|V|A|W|Hz|SPM|°C|s|min))\b", clause, re.I)
        steps.append({
            "label": label or f"Step {idx + 1}",
            "detail": detail,
            "metric": metric_match.group(0) if metric_match else f"Phase {idx + 1}",
            "icon": icons[idx % len(icons)],
        })

    if len(steps) < 3:
        fallback_items = [
            ("Setup & Inspect", visual or title, "Ready", "wrench"),
            ("Core Action", callout or title, "Active", "gear"),
            ("Verify Result", vo[:90] or "Check alignment and output", "Verified", "check"),
        ]
        for label, detail, metric, icon in fallback_items:
            if len(steps) >= 3:
                break
            steps.append({"label": label, "detail": detail, "metric": metric, "icon": icon})
    return steps[:5]


def build_fallback_demonstration_plan(
    scene: Dict[str, Any],
    course: str = "",
    lesson: str = "",
) -> Dict[str, Any]:
    """Deterministic, zero-network blueprint tailored to the scene's semantics."""
    title = str(scene.get("title") or lesson or "Practical Demonstration").strip()
    visual = str(scene.get("visual_direction") or "").strip()
    callout = str(scene.get("callout") or "").strip()
    vo = str(scene.get("vo_en") or scene.get("vo_pcm") or "").strip()
    corpus = f"{course} {lesson} {title} {visual} {callout} {vo}".lower()

    mode = "process_flow"
    theme = "amber"
    mechanism_kind = "flow_pipe"

    if any(k in corpus for k in (" vs ", "versus", "compare", "comparison", "difference", "contrast")):
        mode = "comparison_split"
        theme = "cyan"
    elif any(k in corpus for k in ("cycle", "loop", "orbit", "continuous", "water cycle", "circulation", "feedback")):
        mode = "cycle_loop"
        theme = "cyan"
    elif any(k in corpus for k in ("chart", "graph", "percent", "growth", "rate", "metric", "ratio", "statistics", "trend")):
        mode = "data_chart"
        theme = "emerald"
    elif any(k in corpus for k in (
        "motor", "blade", "screw", "lever", "caliper", "gap", "mm", "gear",
        "piston", "valve", "pipe", "circuit", "voltage", "current", "wave",
        "frequency", "torque", "engine", "pump", "teardown", "anatomy", "clipper",
    )):
        mode = "mechanical_cutaway"
        theme = "amber"
        if any(k in corpus for k in ("blade", "screw", "setback", "gap", "mm", "caliper", "lever", "alignment")):
            mechanism_kind = "caliper_gap"
        elif any(k in corpus for k in ("rotary", "electromagnetic", "armature", "clipper", "spm", "oscillat")):
            mechanism_kind = "rotary_and_oscillating"
        elif any(k in corpus for k in ("wave", "frequency", "signal", "voltage", "audio", "hz", "oscilloscope")):
            mechanism_kind = "wave_signal"
        elif any(k in corpus for k in ("gear", "ratio", "pulley", "shaft", "torque")):
            mechanism_kind = "gear_train"
        else:
            mechanism_kind = "flow_pipe"

    steps = _extract_steps_from_text(scene)

    vs_match = re.search(r"([A-Za-z0-9\s\-/]+?)\s+(?:vs\.?|versus)\s+([A-Za-z0-9\s\-/]+)", f"{title} {callout}", re.I)
    left_label = vs_match.group(1).strip()[:28] if vs_match else (steps[0]["label"] if steps else "System A")
    right_label = vs_match.group(2).strip()[:28] if vs_match else (steps[-1]["label"] if len(steps) > 1 else "System B")

    numbers = [float(n) for n in re.findall(r"\b(\d+(?:\.\d+)?)\b", corpus)[:4]]
    chart_values = [max(10.0, min(100.0, v if v <= 100 else (v % 90) + 10)) for v in numbers]
    while len(chart_values) < 4:
        chart_values.append(25.0 * (len(chart_values) + 1))

    target_match = re.search(r"\b\d+(?:\.\d+)?\s*(?:–|-|to)?\s*\d*(?:\.\d+)?\s*(?:mm|cm|%|V|Hz|SPM|°C)\b", f"{callout} {vo}", re.I)

    return {
        "mode": mode,
        "theme": theme,
        "headline": title[:68],
        "subheadline": (callout or visual or lesson or "Step-by-step live visual demonstration")[:110],
        "steps": steps,
        "mechanism": {
            "kind": mechanism_kind,
            "left_label": left_label,
            "right_label": right_label,
            "target_value": target_match.group(0) if target_match else (steps[0]["metric"] if steps else "Active"),
        },
        "comparison": {
            "left_title": left_label,
            "left_points": [s["detail"][:48] for s in steps[:2]] or ["Primary mechanism", "High efficiency"],
            "left_score": 84,
            "right_title": right_label,
            "right_points": [s["detail"][:48] for s in steps[2:4]] or ["Secondary mechanism", "Balanced output"],
            "right_score": 68,
        },
        "chart": {
            "kind": "bar",
            "labels": [s["label"][:14] for s in steps[:4]],
            "values": chart_values[:4],
            "unit": "%",
        },
    }


def _normalise_plan(raw: Any, fallback: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        return fallback
    mode = str(raw.get("mode") or fallback["mode"]).strip().lower()
    if mode not in VALID_MODES:
        mode = fallback["mode"]
    theme = str(raw.get("theme") or fallback["theme"]).strip().lower()
    if theme not in THEMES:
        theme = fallback["theme"]

    steps_in = raw.get("steps")
    steps: List[Dict[str, str]] = []
    if isinstance(steps_in, list):
        for idx, item in enumerate(steps_in[:5]):
            if not isinstance(item, dict):
                continue
            label = str(item.get("label") or "").strip()[:34]
            detail = str(item.get("detail") or "").strip()[:110]
            if not label and not detail:
                continue
            steps.append({
                "label": label or f"Step {idx + 1}",
                "detail": detail or label,
                "metric": str(item.get("metric") or f"Step {idx + 1}")[:22],
                "icon": str(item.get("icon") or "gear").lower(),
            })
    if len(steps) < 2:
        steps = fallback["steps"]

    mech_in = raw.get("mechanism") if isinstance(raw.get("mechanism"), dict) else {}
    mech_kind = str(mech_in.get("kind") or fallback["mechanism"]["kind"]).lower()
    if mech_kind not in VALID_MECHANISMS:
        mech_kind = fallback["mechanism"]["kind"]

    comp_in = raw.get("comparison") if isinstance(raw.get("comparison"), dict) else {}
    chart_in = raw.get("chart") if isinstance(raw.get("chart"), dict) else {}

    def _safe_points(val: Any, default_pts: List[str]) -> List[str]:
        if isinstance(val, list):
            pts = [str(p).strip()[:60] for p in val if str(p).strip()]
            if pts:
                return pts[:3]
        return default_pts

    def _safe_values(val: Any, default_vals: List[float]) -> List[float]:
        if isinstance(val, list):
            out = []
            for item in val[:6]:
                try:
                    out.append(max(5.0, min(100.0, float(item))))
                except (TypeError, ValueError):
                    pass
            if len(out) >= 2:
                return out
        return default_vals

    return {
        "mode": mode,
        "theme": theme,
        "headline": str(raw.get("headline") or fallback["headline"]).strip()[:68],
        "subheadline": str(raw.get("subheadline") or fallback["subheadline"]).strip()[:110],
        "steps": steps,
        "mechanism": {
            "kind": mech_kind,
            "left_label": str(mech_in.get("left_label") or fallback["mechanism"]["left_label"])[:28],
            "right_label": str(mech_in.get("right_label") or fallback["mechanism"]["right_label"])[:28],
            "target_value": str(mech_in.get("target_value") or fallback["mechanism"]["target_value"])[:24],
        },
        "comparison": {
            "left_title": str(comp_in.get("left_title") or fallback["comparison"]["left_title"])[:28],
            "left_points": _safe_points(comp_in.get("left_points"), fallback["comparison"]["left_points"]),
            "left_score": max(10, min(100, int(comp_in.get("left_score") or fallback["comparison"]["left_score"]))),
            "right_title": str(comp_in.get("right_title") or fallback["comparison"]["right_title"])[:28],
            "right_points": _safe_points(comp_in.get("right_points"), fallback["comparison"]["right_points"]),
            "right_score": max(10, min(100, int(comp_in.get("right_score") or fallback["comparison"]["right_score"]))),
        },
        "chart": {
            "kind": "line" if str(chart_in.get("kind") or "").lower() == "line" else "bar",
            "labels": [str(x)[:14] for x in (chart_in.get("labels") or fallback["chart"]["labels"])[:6]],
            "values": _safe_values(chart_in.get("values"), fallback["chart"]["values"]),
            "unit": str(chart_in.get("unit") or "%")[:8],
        },
    }


def plan_scene_demonstration(
    scene: Dict[str, Any],
    course: str = "",
    lesson: str = "",
    adapter: Any = None,
) -> Dict[str, Any]:
    """Plan a structured motion-graphics demonstration for one educational scene.

    Uses Afrigen's configured zero-FAL text planner when available, falling back
    deterministically so rendering never fails or spends Fal credits.
    """
    fallback = build_fallback_demonstration_plan(scene, course=course, lesson=lesson)
    if adapter is None:
        try:
            from services.provider_manager import GroqAdapter
            adapter = GroqAdapter()
        except Exception:
            adapter = None

    if not adapter or not getattr(adapter, "is_enabled", False):
        return fallback

    system_prompt = (
        "You design practical, animated step-by-step instructional motion graphics. "
        "Given an educational scene, return ONLY valid JSON describing an animated "
        "demonstration with real moving mechanics/diagrams. Keys: "
        "mode ('process_flow'|'cycle_loop'|'mechanical_cutaway'|'comparison_split'|'data_chart'), "
        "theme ('amber'|'cyan'|'emerald'|'coral'), headline (<=60 chars), subheadline (<=100 chars), "
        "steps (array of 3-4 objects with label, detail, metric, icon), "
        "mechanism ({kind: 'rotary_and_oscillating'|'caliper_gap'|'flow_pipe'|'wave_signal'|'gear_train', "
        "left_label, right_label, target_value}), "
        "comparison ({left_title, left_points, left_score, right_title, right_points, right_score}), "
        "chart ({kind: 'bar'|'line', labels, values, unit})."
    )
    user_payload = {
        "course": course,
        "lesson": lesson,
        "scene_title": scene.get("title"),
        "visual_direction": scene.get("visual_direction"),
        "callout": scene.get("callout"),
        "narration_summary": str(scene.get("vo_en") or scene.get("vo_pcm") or "")[:450],
    }
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": json.dumps(user_payload)},
    ]

    try:
        from services.educational_prompt import (
            EDUCATIONAL_PRIMARY_MODEL,
            call_educational_groq_chat,
            get_educational_llm_config,
        )
        from services.provider_manager import GroqAdapter

        if type(adapter) is GroqAdapter:
            chosen_model = get_educational_llm_config()["primary_model"] or EDUCATIONAL_PRIMARY_MODEL
            candidates = [chosen_model]
        else:
            candidates = (
                adapter._get_model_candidates()
                if hasattr(adapter, "_get_model_candidates")
                else [None]
            )
        for model_name in candidates[:1]:
            try:
                raw = call_educational_groq_chat(
                    adapter=adapter,
                    messages=messages,
                    model=model_name,
                    temperature=0.2,
                    max_tokens=900,
                    response_format={"type": "json_object"},
                    task_type="scene_motion_plan",
                )
                return _normalise_plan(json.loads(raw), fallback)
            except Exception:
                continue
    except Exception:
        logger.debug("Scene demonstration planner fell back to deterministic blueprint", exc_info=True)
    return fallback


# ---------------------------------------------------------------------------
# Vector/Canvas-Style Motion Primitives
# ---------------------------------------------------------------------------

def _draw_gear(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    radius: float,
    teeth: int,
    angle: float,
    fill: Tuple[int, int, int],
    outline: Tuple[int, int, int],
    hub_color: Tuple[int, int, int],
) -> None:
    pts: List[Tuple[float, float]] = []
    outer_r = radius + max(5.0, radius * 0.16)
    inner_r = radius * 0.88
    steps = max(8, teeth * 2)
    for i in range(steps):
        a0 = angle + (2 * math.pi * i) / steps
        a1 = angle + (2 * math.pi * (i + 0.5)) / steps
        r = outer_r if i % 2 == 0 else inner_r
        pts.append((cx + r * math.cos(a0), cy + r * math.sin(a0)))
        pts.append((cx + r * math.cos(a1), cy + r * math.sin(a1)))
    draw.polygon(pts, fill=fill, outline=outline)
    hub_r = radius * 0.34
    draw.ellipse((cx - hub_r, cy - hub_r, cx + hub_r, cy + hub_r), fill=hub_color, outline=outline, width=2)
    # Rotating spoke marker so rotation is unmistakably visible
    spoke_x = cx + radius * 0.65 * math.cos(angle)
    spoke_y = cy + radius * 0.65 * math.sin(angle)
    draw.line((cx, cy, spoke_x, spoke_y), fill=outline, width=3)


def _draw_icon(
    draw: ImageDraw.ImageDraw,
    kind: str,
    cx: float,
    cy: float,
    size: float,
    t: float,
    color: Tuple[int, int, int],
    bg: Tuple[int, int, int],
) -> None:
    kind = (kind or "gear").lower()
    if kind == "gear":
        _draw_gear(draw, cx, cy, size * 0.72, 8, t * 2.2, color, bg, bg)
    elif kind == "bolt":
        pulse = 1.0 + 0.1 * math.sin(t * 6.0)
        s = size * 0.7 * pulse
        poly = [
            (cx + s * 0.1, cy - s),
            (cx - s * 0.5, cy + s * 0.08),
            (cx - s * 0.02, cy + s * 0.08),
            (cx - s * 0.18, cy + s),
            (cx + s * 0.52, cy - s * 0.08),
            (cx + s * 0.04, cy - s * 0.08),
        ]
        draw.polygon(poly, fill=color)
    elif kind == "check":
        r = size * 0.78
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), outline=color, width=3)
        draw.line(
            [(cx - r * 0.42, cy + r * 0.04), (cx - r * 0.1, cy + r * 0.38), (cx + r * 0.46, cy - r * 0.36)],
            fill=color,
            width=4,
        )
    elif kind == "droplet":
        bob = math.sin(t * 4.0) * 3.0
        r = size * 0.56
        draw.polygon([(cx, cy - size * 0.88 + bob), (cx - r, cy + bob), (cx + r, cy + bob)], fill=color)
        draw.ellipse((cx - r, cy - r * 0.25 + bob, cx + r, cy + r * 1.15 + bob), fill=color)
    else:
        # Animated directional arrow / pulse
        shift = math.sin(t * 5.0) * 4.0
        s = size * 0.65
        draw.line((cx - s + shift, cy, cx + s * 0.6 + shift, cy), fill=color, width=4)
        draw.polygon(
            [(cx + s + shift, cy), (cx + s * 0.25 + shift, cy - s * 0.48), (cx + s * 0.25 + shift, cy + s * 0.48)],
            fill=color,
        )


def _draw_arrow_with_particles(
    draw: ImageDraw.ImageDraw,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    t: float,
    color: Tuple[int, int, int],
    particle_color: Tuple[int, int, int],
    active: bool = True,
) -> None:
    draw.line((x1, y1, x2, y2), fill=color, width=4 if active else 2)
    ang = math.atan2(y2 - y1, x2 - x1)
    head = 11.0
    draw.polygon(
        [
            (x2, y2),
            (x2 - head * math.cos(ang - 0.5), y2 - head * math.sin(ang - 0.5)),
            (x2 - head * math.cos(ang + 0.5), y2 - head * math.sin(ang + 0.5)),
        ],
        fill=color,
    )
    if active:
        for k in range(2):
            u = (t * 0.85 + k * 0.5) % 1.0
            px = _lerp(x1, x2, u)
            py = _lerp(y1, y2, u)
            draw.ellipse((px - 5, py - 5, px + 5, py + 5), fill=particle_color)


def _draw_studio_chrome(
    draw: ImageDraw.ImageDraw,
    plan: Dict[str, Any],
    fonts: Dict[str, Any],
    palette: Dict[str, Tuple[int, int, int]],
    progress: float,
    elapsed: float,
    active_step_idx: int,
    course: str,
    lesson: str,
) -> None:
    w, h = DEMO_WIDTH, DEMO_HEIGHT
    # Subtle technical grid with gentle horizontal drift
    drift = int((elapsed * 18) % 64)
    for gx in range(-64 + drift, w + 64, 64):
        draw.line((gx, 0, gx, h), fill=palette["grid"], width=1)
    for gy in range(0, h, 64):
        draw.line((0, gy, w, gy), fill=palette["grid"], width=1)

    # Top header bar
    draw.rounded_rectangle((36, 24, w - 36, 114), radius=16, fill=palette["panel"], outline=palette["border"], width=2)
    pulse = 0.5 + 0.5 * math.sin(elapsed * 5.0)
    dot_color = _blend(palette["accent_soft"], palette["accent"], pulse)
    draw.ellipse((58, 42, 70, 54), fill=dot_color)
    course_label = (course or lesson or "Afrigen Educational Studio").upper()[:46]
    draw.text((80, 39), f"LIVE DEMONSTRATION  •  {course_label}", font=fonts["badge"], fill=palette["accent"])
    draw.text((58, 63), plan["headline"][:58], font=fonts["title"], fill=palette["text"])

    steps = plan.get("steps") or []
    step_pill = f"STEP {min(len(steps), active_step_idx + 1)} / {max(1, len(steps))}"
    draw.rounded_rectangle((w - 196, 44, w - 58, 92), radius=12, fill=palette["panel_alt"], outline=palette["accent"], width=2)
    draw.text((w - 172, 60), step_pill, font=fonts["badge"], fill=palette["text"])

    # Bottom progress timeline bar
    bar_y = h - 30
    draw.rounded_rectangle((36, bar_y, w - 36, bar_y + 8), radius=4, fill=palette["panel_alt"])
    fill_w = max(12, int((w - 72) * max(0.02, min(1.0, progress))))
    draw.rounded_rectangle((36, bar_y, 36 + fill_w, bar_y + 8), radius=4, fill=palette["accent"])


def _render_process_flow(
    draw: ImageDraw.ImageDraw,
    plan: Dict[str, Any],
    fonts: Dict[str, Any],
    palette: Dict[str, Tuple[int, int, int]],
    progress: float,
    elapsed: float,
    active_idx: int,
) -> None:
    steps = plan["steps"]
    count = len(steps)
    margin_x = 46
    gap = 42
    total_w = DEMO_WIDTH - margin_x * 2 - gap * (count - 1)
    card_w = total_w / max(1, count)
    card_y1, card_y2 = 152, 412

    centers: List[Tuple[float, float]] = []
    for idx, step in enumerate(steps):
        x1 = margin_x + idx * (card_w + gap)
        x2 = x1 + card_w
        is_active = idx == active_idx
        is_done = idx < active_idx
        pulse = 0.5 + 0.5 * math.sin(elapsed * 5.0)
        border = palette["accent"] if is_active else (palette["success"] if is_done else palette["border"])
        fill = _blend(palette["panel"], palette["panel_alt"], 0.7 if is_active else 0.1)
        lift = -8 if is_active else 0

        draw.rounded_rectangle((x1, card_y1 + lift, x2, card_y2 + lift), radius=18, fill=fill, outline=border, width=3 if is_active else 2)
        cx = (x1 + x2) / 2
        centers.append((x1, x2))

        # Step badge & animated icon
        badge_col = palette["accent"] if is_active else (palette["success"] if is_done else palette["muted"])
        draw.rounded_rectangle((x1 + 16, card_y1 + 16 + lift, x1 + 98, card_y1 + 42 + lift), radius=10, fill=palette["bg"], outline=badge_col, width=1)
        draw.text((x1 + 26, card_y1 + 21 + lift), f"STEP {idx + 1}", font=fonts["badge"], fill=badge_col)

        icon_cy = card_y1 + 96 + lift
        ring_r = 34 + (3 * pulse if is_active else 0)
        draw.ellipse((cx - ring_r, icon_cy - ring_r, cx + ring_r, icon_cy + ring_r), fill=palette["bg"], outline=badge_col, width=2)
        _draw_icon(draw, "check" if is_done else step.get("icon", "gear"), cx, icon_cy, 24, elapsed + idx, badge_col, palette["bg"])

        # Title & metric
        y_cursor = card_y1 + 148 + lift
        for line in _wrap_lines(step["label"], 18, 2):
            draw.text((x1 + 18, y_cursor), line, font=fonts["heading"], fill=palette["text"])
            y_cursor += 26
        draw.text((x1 + 18, card_y2 - 38 + lift), step.get("metric", "")[:20], font=fonts["badge"], fill=palette["secondary"])

        if idx < count - 1:
            ax1 = x2 + 6
            ax2 = x2 + gap - 6
            ay = (card_y1 + card_y2) / 2
            _draw_arrow_with_particles(
                draw, ax1, ay, ax2, ay, elapsed,
                palette["accent"] if idx <= active_idx else palette["border"],
                palette["secondary"],
                active=idx <= active_idx,
            )

    # Bottom Active Demonstration Spotlight Bench
    active_step = steps[active_idx]
    draw.rounded_rectangle((46, 444, DEMO_WIDTH - 46, 660), radius=20, fill=palette["panel"], outline=palette["accent"], width=2)
    draw.text((76, 466), f"ACTIVE DEMONSTRATION  •  {active_step['label'].upper()}", font=fonts["badge"], fill=palette["accent"])
    y_text = 500
    for line in _wrap_lines(active_step["detail"], 68, 3):
        draw.text((76, y_text), line, font=fonts["title"], fill=palette["text"])
        y_text += 38

    # Animated step-completion meter inside bench
    step_span = 1.0 / max(1, count)
    local_prog = (progress - active_idx * step_span) / step_span
    local_prog = max(0.05, min(1.0, local_prog))
    draw.rounded_rectangle((76, 622, DEMO_WIDTH - 260, 636), radius=7, fill=palette["bg"])
    draw.rounded_rectangle((76, 622, 76 + int((DEMO_WIDTH - 336) * local_prog), 636), radius=7, fill=palette["success"])
    draw.text((DEMO_WIDTH - 236, 616), active_step.get("metric", "")[:18], font=fonts["heading"], fill=palette["secondary"])


def _render_cycle_loop(
    draw: ImageDraw.ImageDraw,
    plan: Dict[str, Any],
    fonts: Dict[str, Any],
    palette: Dict[str, Tuple[int, int, int]],
    progress: float,
    elapsed: float,
    active_idx: int,
) -> None:
    steps = plan["steps"]
    count = len(steps)
    cx, cy = 410, 405
    ring_r = 185

    # Orbital track & orbiting energy particles
    draw.ellipse((cx - ring_r, cy - ring_r, cx + ring_r, cy + ring_r), outline=palette["border"], width=5)
    for k in range(6):
        theta = elapsed * 1.15 + (2 * math.pi * k) / 6
        px = cx + ring_r * math.cos(theta)
        py = cy + ring_r * math.sin(theta)
        draw.ellipse((px - 6, py - 6, px + 6, py + 6), fill=palette["accent"] if k % 2 == 0 else palette["secondary"])

    # Central rotating hub
    _draw_gear(draw, cx, cy, 48, 10, elapsed * 1.2, palette["panel_alt"], palette["accent"], palette["bg"])

    for idx, step in enumerate(steps):
        ang = -math.pi / 2 + (2 * math.pi * idx) / count
        nx = cx + ring_r * math.cos(ang)
        ny = cy + ring_r * math.sin(ang)
        is_active = idx == active_idx
        box_w, box_h = 185, 86
        x1, y1, x2, y2 = nx - box_w / 2, ny - box_h / 2, nx + box_w / 2, ny + box_h / 2
        draw.rounded_rectangle(
            (x1, y1, x2, y2), radius=14,
            fill=palette["panel_alt"] if is_active else palette["panel"],
            outline=palette["accent"] if is_active else palette["border"],
            width=3 if is_active else 2,
        )
        draw.text((x1 + 14, y1 + 12), f"{idx + 1}. {step['label'][:16]}", font=fonts["heading"], fill=palette["accent"] if is_active else palette["text"])
        draw.text((x1 + 14, y1 + 46), step.get("metric", "")[:18], font=fonts["small"], fill=palette["secondary"])

    # Right-side live stage breakdown panel
    active_step = steps[active_idx]
    draw.rounded_rectangle((740, 152, DEMO_WIDTH - 42, 660), radius=20, fill=palette["panel"], outline=palette["accent"], width=2)
    draw.text((772, 180), "CONTINUOUS CYCLE STAGE", font=fonts["badge"], fill=palette["accent"])
    draw.text((772, 214), active_step["label"][:26], font=fonts["title"], fill=palette["text"])
    y_txt = 270
    for line in _wrap_lines(active_step["detail"], 32, 4):
        draw.text((772, y_txt), line, font=fonts["heading"], fill=palette["muted"])
        y_txt += 32

    draw.rounded_rectangle((772, 450, DEMO_WIDTH - 74, 624), radius=14, fill=palette["bg"], outline=palette["border"], width=1)
    draw.text((796, 470), "CYCLE OVERVIEW", font=fonts["badge"], fill=palette["secondary"])
    for idx, step in enumerate(steps):
        ry = 502 + idx * 28
        marker_col = palette["accent"] if idx == active_idx else palette["muted"]
        draw.ellipse((798, ry + 5, 810, ry + 17), fill=marker_col)
        draw.text((822, ry), f"{step['label'][:28]}", font=fonts["body"], fill=palette["text"] if idx == active_idx else palette["muted"])


def _render_mechanical_cutaway(
    draw: ImageDraw.ImageDraw,
    plan: Dict[str, Any],
    fonts: Dict[str, Any],
    palette: Dict[str, Tuple[int, int, int]],
    progress: float,
    elapsed: float,
    active_idx: int,
) -> None:
    mech = plan["mechanism"]
    kind = mech["kind"]
    steps = plan["steps"]
    active_step = steps[active_idx]

    # Left interactive schematic stage
    sx1, sy1, sx2, sy2 = 42, 146, 796, 664
    draw.rounded_rectangle((sx1, sy1, sx2, sy2), radius=20, fill=palette["panel"], outline=palette["border"], width=2)
    draw.text((sx1 + 24, sy1 + 18), f"MECHANICAL ACTION  •  {mech['target_value'].upper()}", font=fonts["badge"], fill=palette["accent"])

    if kind == "caliper_gap":
        # Animated blade/component alignment & gap tolerance demonstration
        # Stationary lower plate
        draw.rounded_rectangle((110, 395, 670, 505), radius=18, fill=(96, 110, 130), outline=palette["text"], width=3)
        for tx in range(130, 650, 28):
            draw.polygon([(tx, 395), (tx + 10, 362), (tx + 20, 395)], fill=(176, 188, 204))
        draw.text((124, 435), "STATIONARY GUIDE / BASE", font=fonts["heading"], fill=palette["text"])

        # Oscillating/adjusting upper moving teeth settling smoothly into parallel gap
        osc = math.sin(elapsed * 3.5) * (10.0 * (1.0 - min(1.0, progress * 1.2)))
        gap_px = 18 + abs(osc)
        upper_y = 260 - osc * 0.5
        draw.rounded_rectangle((140, upper_y, 640, upper_y + 92), radius=14, fill=(58, 74, 98), outline=palette["accent"], width=3)
        # Screw heads visibly rotating
        for sx in (225, 555):
            _draw_gear(draw, sx, upper_y + 46, 22, 6, elapsed * 2.8, palette["accent"], palette["bg"], palette["text"])

        # Dynamic tolerance measurement brackets
        cal_x = 695
        draw.line((cal_x, upper_y + 92, cal_x, 362), fill=palette["success"], width=4)
        draw.line((cal_x - 16, upper_y + 92, cal_x + 16, upper_y + 92), fill=palette["success"], width=3)
        draw.line((cal_x - 16, 362, cal_x + 16, 362), fill=palette["success"], width=3)
        draw.text((cal_x - 90, 315), mech["target_value"], font=fonts["heading"], fill=palette["success"])
        draw.text((120, 548), "Parallel screws tighten turn-by-turn • Maintain safe clearance", font=fonts["body"], fill=palette["muted"])

    elif kind == "rotary_and_oscillating":
        # Left chamber: Electromagnetic vibrating armature (fast back-and-forth + magnetic pulses)
        draw.rounded_rectangle((74, 210, 405, 590), radius=16, fill=palette["bg"], outline=palette["accent"], width=2)
        draw.text((96, 230), mech["left_label"][:22].upper(), font=fonts["badge"], fill=palette["accent"])
        coil_cx, coil_cy = 240, 390
        for r in range(36, 110, 24):
            wave = (r + int(elapsed * 55)) % 90 + 25
            draw.ellipse((coil_cx - wave, coil_cy - wave, coil_cx + wave, coil_cy + wave), outline=palette["accent_soft"], width=2)
        vib = math.sin(elapsed * 22.0) * 14.0
        draw.rounded_rectangle((coil_cx - 70 + vib, coil_cy - 34, coil_cx + 70 + vib, coil_cy + 34), radius=12, fill=palette["accent"], outline=palette["text"], width=2)
        draw.text((100, 535), "Rapid Oscillating Stroke", font=fonts["body"], fill=palette["text"])

        # Right chamber: High-torque spinning rotary motor
        draw.rounded_rectangle((432, 210, 764, 590), radius=16, fill=palette["bg"], outline=palette["secondary"], width=2)
        draw.text((454, 230), mech["right_label"][:22].upper(), font=fonts["badge"], fill=palette["secondary"])
        _draw_gear(draw, 598, 390, 76, 12, elapsed * 3.8, palette["secondary"], palette["text"], palette["bg"])
        draw.text((472, 535), "Continuous Rotary Torque", font=fonts["body"], fill=palette["text"])

    elif kind == "wave_signal":
        # Live multi-channel oscilloscope waveform
        draw.rounded_rectangle((72, 210, 766, 540), radius=16, fill=palette["bg"], outline=palette["border"], width=2)
        mid_y = 375
        draw.line((88, mid_y, 750, mid_y), fill=palette["grid"], width=2)
        pts1, pts2 = [], []
        for px in range(92, 748, 8):
            norm = (px - 92) / 656.0
            y1 = mid_y + math.sin(norm * 14.0 - elapsed * 6.0) * 84.0 * math.sin(norm * math.pi)
            y2 = mid_y + math.cos(norm * 9.0 - elapsed * 3.5) * 52.0
            pts1.append((px, y1))
            pts2.append((px, y2))
        draw.line(pts1, fill=palette["accent"], width=4)
        draw.line(pts2, fill=palette["secondary"], width=3)
        draw.text((92, 565), f"Signal Amplitude & Frequency  •  {mech['target_value']}", font=fonts["heading"], fill=palette["text"])

    elif kind == "gear_train":
        # Interlocking meshing gears transferring rotational power
        _draw_gear(draw, 250, 395, 92, 12, elapsed * 2.2, palette["accent"], palette["text"], palette["bg"])
        _draw_gear(draw, 442, 395, 74, 10, -elapsed * 2.64 + 0.3, palette["secondary"], palette["text"], palette["bg"])
        _draw_gear(draw, 608, 395, 62, 8, elapsed * 3.16, palette["success"], palette["text"], palette["bg"])
        draw.text((130, 555), f"Drive Input  →  Torque Transfer  →  Output ({mech['target_value']})", font=fonts["body"], fill=palette["muted"])

    else:
        # flow_pipe: Animated fluid / energy transfer through connected stages
        nodes = [(150, 390), (415, 390), (680, 390)]
        for i in range(len(nodes) - 1):
            _draw_arrow_with_particles(draw, nodes[i][0] + 55, nodes[i][1], nodes[i + 1][0] - 55, nodes[i + 1][1], elapsed, palette["secondary"], palette["accent"], active=True)
        labels = [mech["left_label"], "Transfer / Process", mech["right_label"]]
        for idx, (nx, ny) in enumerate(nodes):
            is_hi = idx == (active_idx % 3)
            draw.rounded_rectangle((nx - 78, ny - 64, nx + 78, ny + 64), radius=16, fill=palette["bg"], outline=palette["accent"] if is_hi else palette["secondary"], width=3 if is_hi else 2)
            _draw_icon(draw, steps[min(idx, len(steps) - 1)].get("icon", "gear"), nx, ny - 14, 22, elapsed + idx, palette["accent"] if is_hi else palette["secondary"], palette["bg"])
            draw.text((nx - 62, ny + 26), labels[idx][:15], font=fonts["small"], fill=palette["text"])
        draw.text((110, 548), f"Live Flow Transfer  •  {mech['target_value']}", font=fonts["heading"], fill=palette["muted"])

    # Right step-by-step callout column
    draw.rounded_rectangle((820, 146, DEMO_WIDTH - 42, 664), radius=20, fill=palette["panel"], outline=palette["accent"], width=2)
    draw.text((848, 174), "DEMONSTRATION STEPS", font=fonts["badge"], fill=palette["accent"])
    y_card = 212
    for idx, step in enumerate(steps):
        is_active = idx == active_idx
        draw.rounded_rectangle(
            (844, y_card, DEMO_WIDTH - 66, y_card + 96), radius=14,
            fill=palette["panel_alt"] if is_active else palette["bg"],
            outline=palette["accent"] if is_active else palette["border"],
            width=3 if is_active else 1,
        )
        draw.text((864, y_card + 14), f"{idx + 1}. {step['label'][:24]}", font=fonts["heading"], fill=palette["accent"] if is_active else palette["text"])
        for l_i, line in enumerate(_wrap_lines(step["detail"], 32, 2)):
            draw.text((864, y_card + 44 + l_i * 20), line, font=fonts["small"], fill=palette["muted"])
        y_card += 108


def _render_comparison_split(
    draw: ImageDraw.ImageDraw,
    plan: Dict[str, Any],
    fonts: Dict[str, Any],
    palette: Dict[str, Tuple[int, int, int]],
    progress: float,
    elapsed: float,
    active_idx: int,
) -> None:
    comp = plan["comparison"]
    fill_t = _ease_out(min(1.0, progress * 1.4))
    left_focus = active_idx % 2 == 0

    panels = [
        (46, 152, 622, 656, comp["left_title"], comp["left_points"], comp["left_score"], palette["accent"], left_focus),
        (658, 152, DEMO_WIDTH - 46, 656, comp["right_title"], comp["right_points"], comp["right_score"], palette["secondary"], not left_focus),
    ]
    for x1, y1, x2, y2, title, points, score, color, focused in panels:
        draw.rounded_rectangle((x1, y1, x2, y2), radius=20, fill=palette["panel_alt"] if focused else palette["panel"], outline=color if focused else palette["border"], width=3 if focused else 2)
        draw.text((x1 + 28, y1 + 24), title[:26], font=fonts["title"], fill=color)
        meter_val = int(score * fill_t)
        draw.text((x1 + 28, y1 + 78), f"Effectiveness / Index: {meter_val}%", font=fonts["heading"], fill=palette["text"])
        draw.rounded_rectangle((x1 + 28, y1 + 118, x2 - 28, y1 + 144), radius=10, fill=palette["bg"])
        bar_w = max(14, int((x2 - x1 - 56) * (meter_val / 100.0)))
        draw.rounded_rectangle((x1 + 28, y1 + 118, x1 + 28 + bar_w, y1 + 144), radius=10, fill=color)

        py = y1 + 186
        for idx, pt in enumerate(points):
            _draw_icon(draw, "check", x1 + 46, py + 12, 16, elapsed + idx, color, palette["bg"])
            for line in _wrap_lines(pt, 36, 2):
                draw.text((x1 + 76, py), line, font=fonts["heading"], fill=palette["text"])
                py += 28
            py += 22


def _render_data_chart(
    draw: ImageDraw.ImageDraw,
    plan: Dict[str, Any],
    fonts: Dict[str, Any],
    palette: Dict[str, Tuple[int, int, int]],
    progress: float,
    elapsed: float,
    active_idx: int,
) -> None:
    chart = plan["chart"]
    labels = chart["labels"] or ["Stage 1", "Stage 2", "Stage 3", "Stage 4"]
    values = chart["values"] or [30.0, 55.0, 75.0, 95.0]
    unit = chart["unit"]

    draw.rounded_rectangle((46, 152, DEMO_WIDTH - 46, 656), radius=20, fill=palette["panel"], outline=palette["border"], width=2)
    ox, oy = 130, 560
    plot_w, plot_h = 980, 330
    draw.line((ox, oy - plot_h, ox, oy), fill=palette["muted"], width=3)
    draw.line((ox, oy, ox + plot_w, oy), fill=palette["muted"], width=3)

    n = len(values)
    slot_w = plot_w / max(1, n)
    anim = _ease_out(min(1.0, progress * 1.5))

    pts = []
    for idx, val in enumerate(values):
        val_anim = val * anim
        bx = ox + slot_w * (idx + 0.5)
        bh = (val_anim / 100.0) * (plot_h - 30)
        by = oy - bh
        pts.append((bx, by))
        is_active = idx == (active_idx % n)
        col = palette["accent"] if is_active else palette["secondary"]
        if chart["kind"] == "bar":
            bw = min(90.0, slot_w * 0.45)
            draw.rounded_rectangle((bx - bw / 2, by, bx + bw / 2, oy), radius=10, fill=col, outline=palette["text"] if is_active else None, width=2)
        draw.text((bx - 24, by - 34), f"{int(round(val_anim))}{unit}", font=fonts["heading"], fill=palette["text"])
        lbl = labels[idx] if idx < len(labels) else f"Item {idx + 1}"
        draw.text((bx - 48, oy + 18), lbl[:14], font=fonts["body"], fill=palette["accent"] if is_active else palette["muted"])

    if chart["kind"] == "line" and len(pts) >= 2:
        draw.line(pts, fill=palette["accent"], width=5)
        for bx, by in pts:
            draw.ellipse((bx - 9, by - 9, bx + 9, by + 9), fill=palette["secondary"], outline=palette["text"], width=2)


def render_demonstration_frame(
    plan: Dict[str, Any],
    frame_index: int,
    total_frames: int,
    fps: int,
    fonts: Dict[str, Any],
    course: str = "",
    lesson: str = "",
) -> Image.Image:
    """Render a single RGB frame for the animated demonstration."""
    palette = THEMES.get(plan.get("theme", "amber"), THEMES["amber"])
    img = Image.new("RGB", (DEMO_WIDTH, DEMO_HEIGHT), palette["bg"])
    draw = ImageDraw.Draw(img)

    progress = frame_index / max(1, total_frames - 1)
    elapsed = frame_index / max(1, fps)
    steps = plan.get("steps") or [{}]
    active_idx = min(len(steps) - 1, int(progress * len(steps)))

    _draw_studio_chrome(draw, plan, fonts, palette, progress, elapsed, active_idx, course, lesson)

    mode = plan.get("mode", "process_flow")
    if mode == "cycle_loop":
        _render_cycle_loop(draw, plan, fonts, palette, progress, elapsed, active_idx)
    elif mode == "mechanical_cutaway":
        _render_mechanical_cutaway(draw, plan, fonts, palette, progress, elapsed, active_idx)
    elif mode == "comparison_split":
        _render_comparison_split(draw, plan, fonts, palette, progress, elapsed, active_idx)
    elif mode == "data_chart":
        _render_data_chart(draw, plan, fonts, palette, progress, elapsed, active_idx)
    else:
        _render_process_flow(draw, plan, fonts, palette, progress, elapsed, active_idx)

    return img


def render_scene_demonstration_video(
    scene: Dict[str, Any],
    output_path: str,
    ffmpeg_exe: Optional[str] = None,
    course: str = "",
    lesson: str = "",
    duration_seconds: float = 10.0,
    fps: int = DEMO_FPS,
    adapter: Any = None,
) -> Dict[str, Any]:
    """Generate a moving, practical step-by-step demonstration MP4 for one scene.

    Uses zero Fal credits and pipes raw RGB frames straight to FFmpeg to keep
    memory and disk usage bounded.
    """
    if not ffmpeg_exe:
        import imageio_ffmpeg
        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()

    clip_duration = max(4.0, min(float(duration_seconds or 10.0), 14.0))
    fps = max(12, min(int(fps), 24))
    total_frames = max(48, int(round(clip_duration * fps)))

    plan = plan_scene_demonstration(scene, course=course, lesson=lesson, adapter=adapter)
    fonts = _resolve_fonts()

    cmd = [
        ffmpeg_exe, "-y",
        "-f", "rawvideo",
        "-pix_fmt", "rgb24",
        "-s", f"{DEMO_WIDTH}x{DEMO_HEIGHT}",
        "-r", str(fps),
        "-i", "pipe:0",
        "-an",
        "-c:v", "libx264",
        "-preset", "ultrafast",
        "-crf", "24",
        "-pix_fmt", "yuv420p",
        "-movflags", "+faststart",
        "-threads", "1",
        output_path,
    ]
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert proc.stdin is not None
        for frame_idx in range(total_frames):
            frame = render_demonstration_frame(
                plan,
                frame_index=frame_idx,
                total_frames=total_frames,
                fps=fps,
                fonts=fonts,
                course=course,
                lesson=lesson,
            )
            proc.stdin.write(frame.tobytes())
        proc.stdin.close()
        proc.stdin = None
        _, stderr_bytes = proc.communicate(timeout=180)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
        raise

    if proc.returncode != 0 or not os.path.isfile(output_path) or os.path.getsize(output_path) < 2048:
        err = (stderr_bytes or b"").decode("utf-8", errors="replace")[-600:]
        raise RuntimeError(f"Animated demonstration render failed: {err}")

    return {
        "mode": plan["mode"],
        "theme": plan["theme"],
        "headline": plan["headline"],
        "duration_seconds": round(clip_duration, 2),
        "frames": total_frames,
        "fps": fps,
        "provider": "afrigen_motion_demo",
    }
