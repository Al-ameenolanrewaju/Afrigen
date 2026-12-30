from services.video import MUSE_T2V_MODEL, _build_t2v_request, estimate_fal_video_cost, text_to_video_cost


def test_cinematic_video_uses_muse_for_true_ten_second_output():
    model, arguments = _build_t2v_request(
        "A cinematic sunrise over Lagos", "cinematic", "16:9", True, duration="10"
    )

    assert model == MUSE_T2V_MODEL == "meta/muse-video-2/text-to-video"
    assert arguments == {
        "prompt": "A cinematic sunrise over Lagos",
        "duration": 10,
        "resolution": "720p",
        "aspect_ratio": "16:9",
    }


def test_social_video_uses_true_fifteen_second_output_and_portrait_ratio():
    model, arguments = _build_t2v_request(
        "A social video", "social", "9:16", True, duration="15"
    )

    assert model == MUSE_T2V_MODEL
    assert arguments["duration"] == 15
    assert arguments["aspect_ratio"] == "9:16"
    assert arguments["resolution"] == "720p"


def test_five_second_selection_is_rejected_to_ten_second_default():
    model, arguments = _build_t2v_request(
        "A video", "cinematic", "16:9", False, duration="5"
    )

    assert model == MUSE_T2V_MODEL
    assert arguments["duration"] == 10


def test_video_credit_cost_tracks_selected_duration_for_every_style():
    for style in ("cinematic", "realistic", "anime", "african", "social", "movie"):
        assert text_to_video_cost(style, duration="10") == 10
        assert text_to_video_cost(style, duration="15") == 15
        assert text_to_video_cost(style, duration="5") == 10


def test_muse_provider_cost_estimate_matches_account_price():
    assert estimate_fal_video_cost(MUSE_T2V_MODEL, "10") == 0.4
    assert estimate_fal_video_cost(MUSE_T2V_MODEL, "15") == 0.6
