from services.video import ANIMATEDIFF_MODEL, _build_t2v_request


def test_anime_uses_supported_ltx_fast_endpoint_and_valid_minimum_duration():
    model, arguments = _build_t2v_request(
        "A cinematic anime sunset", "anime", "16:9", False, duration="5"
    )

    assert model == "fal-ai/ltx-2.3/text-to-video/fast"
    assert model == ANIMATEDIFF_MODEL
    assert arguments["duration"] == "6"
    assert arguments["aspect_ratio"] == "16:9"


def test_social_fast_video_maps_fifteen_seconds_to_supported_sixteen():
    model, arguments = _build_t2v_request(
        "A social video", "social", "9:16", True, duration="15"
    )

    assert model == "fal-ai/ltx-2.3/text-to-video/fast"
    assert arguments["duration"] == "16"
    assert arguments["aspect_ratio"] == "9:16"
