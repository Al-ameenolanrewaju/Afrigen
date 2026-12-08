"""Tests for the zero-FAL animated demonstration MP4 renderer."""
import json
import os
import subprocess
import tempfile

import imageio_ffmpeg
from PIL import ImageChops

from services.educational_motion_renderer import (
    build_fallback_demonstration_plan,
    plan_scene_demonstration,
    render_demonstration_frame,
    render_scene_demonstration_video,
    _resolve_fonts,
)


def test_fallback_plan_selects_appropriate_demonstration_modes():
    mech = build_fallback_demonstration_plan({
        "title": "Blade Setback & Screw Torque",
        "visual_direction": "Close up showing moving teeth set 0.3mm behind static blade edge",
        "callout": "0.3mm-0.5mm Parallel Setback",
        "vo_en": "Loosen both screws and align the moving blade.",
    })
    assert mech["mode"] == "mechanical_cutaway"
    assert mech["mechanism"]["kind"] == "caliper_gap"

    cycle = build_fallback_demonstration_plan({
        "title": "The Water Cycle",
        "visual_direction": "Continuous water cycle loop showing evaporation and condensation",
        "callout": "Evaporation -> Condensation -> Rain",
        "vo_en": "Water moves in a continuous loop around Earth.",
    })
    assert cycle["mode"] == "cycle_loop"

    comp = build_fallback_demonstration_plan({
        "title": "Electromagnetic vs Rotary Motor",
        "visual_direction": "Compare electromagnetic clipper against rotary motor",
        "callout": "Speed vs Torque",
        "vo_en": "Compare both motor types side by side.",
    })
    assert comp["mode"] == "comparison_split"

    chart = build_fallback_demonstration_plan({
        "title": "Battery Efficiency Growth Rate",
        "visual_direction": "Percentage trend chart across stages",
        "callout": "Efficiency rises from 20% to 90%",
        "vo_en": "Notice the steady growth rate percentage.",
    })
    assert chart["mode"] == "data_chart"


def test_planner_uses_adapter_and_falls_back_safely_on_error():
    class GoodAdapter:
        is_enabled = True

        def generate(self, messages, **kwargs):
            return json.dumps({
                "mode": "process_flow",
                "theme": "emerald",
                "headline": "Solar Inverter Wiring",
                "subheadline": "Connect DC battery to inverter safely",
                "steps": [
                    {"label": "Check Polarity", "detail": "Verify positive and negative terminals", "metric": "24V DC", "icon": "bolt"},
                    {"label": "Connect Breaker", "detail": "Install DC isolator switch", "metric": "100A", "icon": "gear"},
                    {"label": "Verify AC Out", "detail": "Confirm 230V output voltage", "metric": "230V AC", "icon": "check"},
                ],
            })

    plan = plan_scene_demonstration({"title": "Inverter Setup"}, adapter=GoodAdapter())
    assert plan["mode"] == "process_flow"
    assert plan["theme"] == "emerald"
    assert plan["headline"] == "Solar Inverter Wiring"
    assert len(plan["steps"]) == 3

    class BrokenAdapter:
        is_enabled = True

        def generate(self, messages, **kwargs):
            raise RuntimeError("rate limit")

    fallback = plan_scene_demonstration({"title": "Evaporation Step"}, adapter=BrokenAdapter())
    assert fallback["mode"] in {"process_flow", "cycle_loop", "mechanical_cutaway", "comparison_split", "data_chart"}
    assert len(fallback["steps"]) >= 3


def test_demonstration_frames_actually_move_across_time():
    plan = build_fallback_demonstration_plan({
        "title": "Electromagnetic vs Rotary Motor",
        "visual_direction": "Rotary motor spinning beside vibrating electromagnetic armature",
        "callout": "7,200 SPM vs High Torque",
        "vo_en": "Observe the spinning rotor and oscillating armature.",
    })
    plan["mode"] = "mechanical_cutaway"
    plan["mechanism"]["kind"] = "rotary_and_oscillating"
    fonts = _resolve_fonts()

    f0 = render_demonstration_frame(plan, 0, 72, 18, fonts, course="Engineering", lesson="Motors")
    f_mid = render_demonstration_frame(plan, 36, 72, 18, fonts, course="Engineering", lesson="Motors")
    f_end = render_demonstration_frame(plan, 71, 72, 18, fonts, course="Engineering", lesson="Motors")

    diff_1 = ImageChops.difference(f0, f_mid).getbbox()
    diff_2 = ImageChops.difference(f_mid, f_end).getbbox()
    assert diff_1 is not None
    assert diff_2 is not None


def test_render_scene_demonstration_video_creates_valid_mp4():
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    scene = {
        "title": "Water Cycle Circulation",
        "visual_direction": "Continuous cycle loop of evaporation, condensation, precipitation, and collection",
        "callout": "4 Stages of the Water Cycle",
        "vo_en": "Solar heat evaporates ocean water, which condenses into clouds and falls as rain.",
    }
    with tempfile.TemporaryDirectory() as tmp:
        out_mp4 = os.path.join(tmp, "demo_cycle.mp4")
        info = render_scene_demonstration_video(
            scene=scene,
            output_path=out_mp4,
            ffmpeg_exe=ffmpeg_exe,
            course="Basic Science",
            lesson="Water Cycle",
            duration_seconds=4.0,
            fps=12,
            adapter=False,
        )
        assert info["provider"] == "afrigen_motion_demo"
        assert os.path.isfile(out_mp4)
        assert os.path.getsize(out_mp4) > 5_000

        probe = subprocess.run([ffmpeg_exe, "-i", out_mp4], capture_output=True, text=True)
        assert "1280x720" in probe.stderr
        assert "Video: h264" in probe.stderr
