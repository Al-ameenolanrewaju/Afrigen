"""Unit tests for the licence-aware educational media research service."""
import os
import tempfile
from unittest.mock import Mock

import pytest
import services.educational_media_research as media_research

from services.educational_media_research import (
    MediaResearchError,
    _normalise_result,
    download_educational_asset,
    search_educational_media,
    is_relevant_media_result,
    search_openverse,
    search_pixabay,
    search_internet_archive_videos,
    search_nasa_videos,
    search_wikimedia,
)


def test_normalise_rejects_non_allowlisted_hosts():
    assert _normalise_result({"url": "https://example.com/file.jpg"}, "test") is None


def test_normalise_rejects_non_https():
    assert _normalise_result({"url": "http://upload.wikimedia.org/file.jpg"}, "test") is None


def test_search_wikimedia_maps_licence_metadata():
    session = Mock()
    session.get.return_value.json.return_value = {
        "query": {"pages": {"1": {
            "title": "File:Clipper diagram.jpg",
            "imageinfo": [{
                "url": "https://upload.wikimedia.org/wikipedia/commons/a/a1/clipper.jpg",
                "thumburl": "https://upload.wikimedia.org/wikipedia/commons/thumb/a/a1/clipper.jpg",
                "extmetadata": {
                    "Artist": {"value": "Example Creator"},
                    "LicenseShortName": {"value": "CC BY-SA 4.0"},
                    "LicenseUrl": {"value": "https://creativecommons.org/licenses/by-sa/4.0/"},
                },
            }],
        }}}
    }
    results = search_wikimedia("clipper anatomy", session=session)
    assert len(results) == 1
    assert results[0]["license"] == "CC BY-SA 4.0"
    assert results[0]["creator"] == "Example Creator"
    assert results[0]["source"] == "wikimedia_commons"
    assert results[0]["source_page"] == "https://commons.wikimedia.org/wiki/File:Clipper_diagram.jpg"


def test_openverse_maps_result_and_rejects_unknown_host():
    session = Mock()
    session.get.return_value.json.return_value = {"results": [
        {"title": "Clipper parts", "url": "https://images.unsplash.com/photo.jpg",
         "thumbnail": "https://images.unsplash.com/thumb.jpg", "creator": "Maker",
         "license": "by", "license_url": "https://creativecommons.org/licenses/by/4.0/",
         "foreign_landing_url": "https://openverse.org/item/1"},
        {"title": "Bad", "url": "https://example.org/no.jpg"},
    ]}
    results = search_openverse("clipper", session=session)
    assert len(results) == 1
    assert results[0]["creator"] == "Maker"
    assert results[0]["license"] == "by"


def test_download_requires_licence_and_source_page():
    with pytest.raises(MediaResearchError):
        download_educational_asset({"download_url": "https://upload.wikimedia.org/a.jpg"}, "/tmp/a.jpg")


def test_download_rejects_non_media_response():
    session = Mock()
    response = Mock()
    response.headers = {"Content-Type": "text/html"}
    session.get.return_value = response
    response.raise_for_status.return_value = None
    with pytest.raises(MediaResearchError):
        download_educational_asset({
            "download_url": "https://upload.wikimedia.org/a.jpg",
            "license": "CC BY 4.0",
            "source_page": "https://commons.wikimedia.org/wiki/File:A",
        }, "/tmp/afrigen-media-test.jpg", session=session)


def test_search_aggregator_deduplicates(monkeypatch):
    import services.educational_media_research as research
    base = {
        "source": "test", "title": "clipper anatomy", "media_type": "image",
        "preview_url": None, "download_url": "https://upload.wikimedia.org/a.jpg",
        "creator": "Maker", "license": "CC BY 4.0", "license_url": "https://license.test",
        "attribution": "", "source_page": "https://commons.wikimedia.org/wiki/File:A",
    }
    monkeypatch.setattr(research, "search_wikimedia", lambda *a, **k: [dict(base)])
    monkeypatch.setattr(research, "search_openverse", lambda *a, **k: [dict(base)])
    monkeypatch.setattr(research, "search_pixabay", lambda *a, **k: [])
    results = search_educational_media("clipper anatomy", limit=5)
    assert len(results) == 1
    assert results[0]["relevance"] == 1.0


def test_search_rejects_blank_query():
    with pytest.raises(MediaResearchError):
        search_educational_media("   ")


def test_download_rejects_redirect_to_unapproved_host():
    session = Mock()
    response = Mock()
    response.status_code = 302
    response.headers = {"Location": "https://example.com/steal"}
    session.get.return_value = response
    with pytest.raises(MediaResearchError, match="redirected"):
        download_educational_asset({
            "download_url": "https://upload.wikimedia.org/a.jpg",
            "license": "CC BY 4.0",
            "source_page": "https://commons.wikimedia.org/wiki/File:A",
        }, "/tmp/afrigen-redirect-test.jpg", session=session)
    session.get.assert_called_once()


def test_download_follows_only_approved_redirects():
    session = Mock()
    redirect = Mock(status_code=302, headers={"Location": "https://upload.wikimedia.org/b.jpg"})
    final = Mock(status_code=200, headers={"Content-Type": "image/jpeg"})
    final.iter_content.return_value = [b"image-bytes"]
    session.get.side_effect = [redirect, final]
    with tempfile.TemporaryDirectory() as folder:
        target = os.path.join(folder, "asset.jpg")
        result = download_educational_asset({
            "download_url": "https://upload.wikimedia.org/a.jpg",
            "license": "CC BY 4.0",
            "source_page": "https://commons.wikimedia.org/wiki/File:A",
        }, target, session=session)
        assert result["bytes"] == len(b"image-bytes")
        assert os.path.exists(target)
    assert session.get.call_count == 2


def test_normalise_strips_html_from_creator_and_title():
    result = _normalise_result({
        "url": "https://upload.wikimedia.org/file.jpg",
        "title": "<b>Clipper</b>",
        "creator": "<i>Artist</i>",
    }, "test")
    assert result["title"] == "Clipper"
    assert result["creator"] == "Artist"



def test_wikimedia_video_search_uses_mime_filter_and_detects_mime_type():
    session = Mock()
    session.get.return_value.json.return_value = {
        "query": {"pages": {"3": {
            "title": "File:Plant growth",
            "imageinfo": [{
                "url": "https://upload.wikimedia.org/wikipedia/commons/a/a1/plant_growth.bin",
                "mime": "video/webm",
                "extmetadata": {
                    "LicenseShortName": {"value": "CC BY 4.0"},
                    "LicenseUrl": {"value": "https://creativecommons.org/licenses/by/4.0/"},
                },
            }],
        }}}
    }
    results = search_wikimedia("plant growth", session=session, media_type="video")
    assert "plant growth filemime:video" in session.get.call_args.kwargs["params"]["gsrsearch"]
    assert len(results) == 1
    assert results[0]["media_type"] == "video"


def test_wikimedia_ogv_is_classified_as_video():
    session = Mock()
    session.get.return_value.json.return_value = {
        "query": {"pages": {"2": {
            "title": "File:Heart beating.ogv",
            "imageinfo": [{
                "url": "https://upload.wikimedia.org/wikipedia/commons/a/a1/heart_beating.ogv",
                "extmetadata": {
                    "LicenseShortName": {"value": "CC BY 4.0"},
                    "LicenseUrl": {"value": "https://creativecommons.org/licenses/by/4.0/"},
                },
            }],
        }}}
    }
    results = search_wikimedia("heart beating", session=session)
    assert len(results) == 1
    assert results[0]["media_type"] == "video"


def test_video_search_does_not_mix_in_stills_or_openverse_images(monkeypatch):
    import services.educational_media_research as research
    video = {
        "source": "wikimedia_commons", "title": "heart beating", "media_type": "video",
        "preview_url": None, "download_url": "https://upload.wikimedia.org/a.ogv",
        "creator": "Maker", "license": "CC BY 4.0", "license_url": "https://license.test",
        "attribution": "", "source_page": "https://commons.wikimedia.org/wiki/File:A",
    }
    monkeypatch.setattr(research, "search_wikimedia", lambda *a, **k: [dict(video)])
    monkeypatch.setattr(research, "search_openverse", lambda *a, **k: pytest.fail("Openverse image search must not run for video"))
    monkeypatch.setattr(research, "search_pixabay", lambda *a, **k: [])
    results = search_educational_media("heart beating", media_type="video", limit=5)
    assert len(results) == 1
    assert results[0]["media_type"] == "video"



def test_wikimedia_search_accepts_short_timeout():
    session = Mock()
    session.get.return_value.json.return_value = {"query": {"pages": {}}}
    search_wikimedia("solar panels", session=session, media_type="video", timeout=(2, 4))
    assert session.get.call_args.kwargs["timeout"] == (2, 4)


def test_download_enforces_caller_supplied_size_limit():
    session = Mock()
    response = Mock(status_code=200, headers={"Content-Type": "video/mp4"})
    response.iter_content.return_value = [b"x" * 1024, b"y" * 1024]
    session.get.return_value = response
    with tempfile.TemporaryDirectory() as folder:
        target = os.path.join(folder, "sample.mp4")
        with pytest.raises(MediaResearchError, match="1 MB download limit"):
            download_educational_asset({
                "download_url": "https://upload.wikimedia.org/sample.mp4",
                "license": "CC BY 4.0",
                "source_page": "https://commons.wikimedia.org/wiki/File:Sample",
            }, target, session=session, max_bytes=1024)
        assert not os.path.exists(target)



def test_relevance_filter_rejects_unrelated_video_title():
    item = {"title": "Flash Talk Roman Spacecraft Overview"}
    assert is_relevant_media_result("solar panels generating electricity", item) is False


def test_relevance_filter_accepts_subject_matching_video_title():
    item = {"title": "Solar panel installation and electricity generation"}
    assert is_relevant_media_result("solar panels generating electricity", item) is True


def test_relevance_filter_requires_two_matches_for_multiword_queries():
    item = {"title": "Electricity generation from spacecraft systems"}
    assert is_relevant_media_result("solar panels generating electricity", item) is False


def test_pixabay_video_search_accepts_short_timeout(monkeypatch):
    monkeypatch.setenv("PIXABAY_API_KEY", "test-key")
    session = Mock()
    session.get.return_value.json.return_value = {"hits": []}
    search_pixabay("solar panels generating electricity", media_type="video",
                   session=session, timeout=(2, 4))
    assert session.get.call_args.kwargs["timeout"] == (2, 4)


def test_multi_source_video_search_continues_after_provider_rate_limit(monkeypatch):
    monkeypatch.setattr(media_research, 'search_wikimedia', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('429 throttled')))
    # Keep this provider-isolation test fully offline as new public sources are added.
    monkeypatch.setattr(media_research, 'search_internet_archive_videos', lambda *a, **k: [])
    monkeypatch.setattr(media_research, 'search_nasa_videos', lambda *a, **k: [])
    monkeypatch.setattr(media_research, 'search_pexels_videos', lambda *a, **k: [{
        'source': 'pexels', 'title': 'Solar panel electricity generation',
        'download_url': 'https://videos.pexels.com/video-files/sample.mp4',
        'media_type': 'video', 'license': 'Pexels License',
        'source_page': 'https://www.pexels.com/video/sample/',
    }])
    monkeypatch.setattr(media_research, 'search_pixabay', lambda *a, **k: [])
    report = media_research.search_educational_videos('solar panels generating electricity', limit=2, timeout=(1, 2))
    assert report['results']
    assert report['results'][0]['source'] == 'pexels'
    assert any(source['source'] == 'wikimedia_commons' and not source['ok'] for source in report['sources'])

def test_video_search_expands_query_into_focused_variants():
    variants = media_research._video_query_variants('solar panels generating electricity')
    assert variants[0] == 'solar panels generating electricity'
    assert 'solar panel generating' in variants or 'solar electricity' in variants


def test_nasa_video_search_resolves_public_mp4_without_api_key():
    session = Mock()
    search_response = Mock()
    search_response.json.return_value = {"collection": {"items": [{
        "data": [{"nasa_id": "NASA-DEMO-1", "title": "Solar array deployment",
                  "center": "NASA", "secondary_creator": "NASA"}]
    }]}}
    manifest_response = Mock()
    manifest_response.json.return_value = [
        "https://images-assets.nasa.gov/video/NASA-DEMO-1/NASA-DEMO-1~medium.mp4"
    ]
    session.get.side_effect = [search_response, manifest_response]
    results = search_nasa_videos("solar array deployment", session=session)
    assert results[0]["source"] == "nasa"
    assert results[0]["media_type"] == "video"
    assert results[0]["license"]
    assert results[0]["download_url"].endswith(".mp4")


def test_internet_archive_search_requires_license_and_resolves_video():
    session = Mock()
    search_response = Mock()
    search_response.json.return_value = {"response": {"docs": [{
        "identifier": "demo-film", "title": "Solar energy film",
        "licenseurl": "https://creativecommons.org/licenses/by/4.0/"
    }]}}
    metadata_response = Mock()
    metadata_response.json.return_value = {
        "metadata": {"licenseurl": "https://creativecommons.org/licenses/by/4.0/"},
        "files": [{"name": "solar-film.mp4", "size": "1000"}]
    }
    session.get.side_effect = [search_response, metadata_response]
    results = search_internet_archive_videos("solar energy", session=session)
    assert results[0]["source"] == "internet_archive"
    assert results[0]["media_type"] == "video"
    assert results[0]["license"]
    assert "archive.org/download/demo-film/solar-film.mp4" in results[0]["download_url"]


def test_internet_archive_download_hosts_are_pattern_validated():
    from services.educational_media_research import _is_allowed_media_host
    assert _is_allowed_media_host("ia801.us.archive.org")
    assert not _is_allowed_media_host("ia801.evil.example")
