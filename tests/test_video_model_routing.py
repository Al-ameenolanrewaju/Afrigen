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


def test_five_second_selection_is_rejected():
    import pytest
    with pytest.raises(ValueError):
        _build_t2v_request("A video", "cinematic", "16:9", False, duration="5")


def test_video_credit_cost_tracks_all_supported_durations_for_every_style():
    for style in ("cinematic", "realistic", "anime", "african", "social", "movie"):
        for duration in ("10", "15", "20", "25", "30"):
            if style == "movie":
                import math
                expected = math.ceil(math.ceil(int(duration) * 1.5) * 1.5)
            else:
                expected = int(duration)
            assert text_to_video_cost(style, duration=duration) == expected
        # Legacy helper compatibility is internal only; the customer-facing
        # request builder rejects 5 seconds in test_five_second_selection_is_rejected.
        assert text_to_video_cost(style, duration="5") == (12 if style == "movie" else 5)


def test_muse_provider_cost_estimate_matches_account_price():
    assert estimate_fal_video_cost(MUSE_T2V_MODEL, "10") == 0.4
    assert estimate_fal_video_cost(MUSE_T2V_MODEL, "15") == 0.6
    assert estimate_fal_video_cost(MUSE_T2V_MODEL, "20") == 0.8
    assert estimate_fal_video_cost(MUSE_T2V_MODEL, "25") == 1.0
    assert estimate_fal_video_cost(MUSE_T2V_MODEL, "30") == 1.2


def test_muse_request_accepts_thirty_seconds():
    model, arguments = _build_t2v_request(
        "A thirty-second scene", "cinematic", "16:9", True, duration="30"
    )
    assert model == MUSE_T2V_MODEL
    assert arguments["duration"] == 30


def test_muse_request_rejects_unsupported_duration():
    import pytest
    with pytest.raises(ValueError):
        _build_t2v_request("A scene", "cinematic", "16:9", True, duration="5")
