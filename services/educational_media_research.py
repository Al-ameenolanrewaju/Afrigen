"""Free, licence-aware media discovery for Educational Studio.

Searches Wikimedia Commons and Openverse without paid AI services. Pixabay is
optional and activated only when PIXABAY_API_KEY is configured. Search results
are metadata only; downloads are explicit, size-limited and host-allowlisted.
"""
from __future__ import annotations

import mimetypes
import html
import os
import re
from typing import Any
from urllib.parse import urlparse

import requests

TIMEOUT = (10, 45)
MAX_DOWNLOAD_BYTES = 80 * 1024 * 1024
USER_AGENT = "AfrigenEducationalStudio/1.0 (educational media research)"
ALLOWED_HOSTS = {
    "upload.wikimedia.org",
    "images.unsplash.com",
    "media.openverse.org",
    "cdn.pixabay.com",
    "videos.pexels.com",
    "player.vimeo.com",
    "archive.org",
    "ia800000.us.archive.org",
    "ia600000.us.archive.org",
    "images-assets.nasa.gov",
}
VIDEO_EXTENSIONS = {".mp4", ".webm", ".mov", ".ogv"}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".svg"}


class MediaResearchError(ValueError):
    """Raised when a media source or downloaded asset cannot be trusted."""


def _is_allowed_media_host(host: str | None) -> bool:
    if host in ALLOWED_HOSTS:
        return True
    return bool(host and re.fullmatch(r"ia\\d+\\.us\\.archive\\.org", host))


def _clean_query(value: str) -> str:
    query = re.sub(r"\s+", " ", str(value or "")).strip()
    if not query or len(query) > 240:
        raise MediaResearchError("Enter a search phrase between 1 and 240 characters.")
    return query


def _normalise_result(item: dict[str, Any], source: str) -> dict[str, Any] | None:
    url = item.get("url") or item.get("download") or item.get("preview_url")
    if not url or urlparse(url).scheme != "https":
        return None
    parsed = urlparse(url)
    if not _is_allowed_media_host(parsed.hostname):
        return None

    license_name = item.get("license") or item.get("license_name") or ""
    license_url = item.get("license_url") or item.get("license_version") or ""
    title = html.unescape(re.sub(r"<[^>]*>", "", str(item.get("title") or "Untitled media"))).strip()
    return {
        "source": source,
        "title": title[:240],
        "media_type": item.get("media_type") or item.get("type") or "image",
        "preview_url": item.get("thumbnail") or item.get("thumbnail_url") or item.get("preview_url"),
        "download_url": url,
        "creator": html.unescape(re.sub(r"<[^>]*>", "", str(item.get("creator") or item.get("author") or "")))[:160],
        "license": str(license_name)[:100],
        "license_url": str(license_url)[:500],
        "attribution": html.unescape(re.sub(r"<[^>]*>", "", str(item.get("attribution") or "")))[:500],
        "source_page": str(item.get("source_page") or item.get("foreign_landing_url") or item.get("page_url") or "")[:1000],
    }


def search_wikimedia(query: str, limit: int = 8, session=requests, media_type: str = "all", timeout=TIMEOUT) -> list[dict[str, Any]]:
    """Search Commons files and return direct URLs with licence metadata.

    Video searches use Commons' MIME filter so popular still images cannot crowd
    moving footage out of the first page of results.
    """
    query = _clean_query(query)
    if media_type not in {"all", "image", "video"}:
        raise MediaResearchError("Media type must be all, image or video.")
    search_query = f"{query} filemime:video" if media_type == "video" else query
    params = {
        "action": "query", "format": "json", "generator": "search",
        "gsrsearch": search_query, "gsrnamespace": 6, "gsrlimit": max(1, min(int(limit), 20)),
        "prop": "imageinfo", "iiprop": "url|extmetadata", "iiurlwidth": 640,
    }
    response = session.get(
        "https://commons.wikimedia.org/w/api.php", params=params,
        headers={"User-Agent": USER_AGENT}, timeout=timeout,
    )
    response.raise_for_status()
    payload = response.json()
    pages = (payload.get("query") or {}).get("pages") or {}
    results = []
    for page in pages.values():
        info = (page.get("imageinfo") or [{}])[0]
        meta = info.get("extmetadata") or {}

        def field(name: str) -> str:
            return str((meta.get(name) or {}).get("value") or "")

        item = {
            "title": page.get("title", "").replace("File:", ""),
            "url": info.get("url"),
            "thumbnail": info.get("thumburl"),
            "creator": field("Artist"),
            "license": field("LicenseShortName"),
            "license_url": field("LicenseUrl"),
            "attribution": field("Attribution"),
            "source_page": "https://commons.wikimedia.org/wiki/" + str(page.get("title", "")).replace(" ", "_"),
            "media_type": "video" if (os.path.splitext(urlparse(info.get("url") or "").path)[1].lower() in VIDEO_EXTENSIONS or str(info.get("mime") or "").lower().startswith("video/")) else "image",
        }
        normalised = _normalise_result(item, "wikimedia_commons")
        if normalised:
            results.append(normalised)
    return results


def search_openverse(query: str, media_type: str = "images", limit: int = 8, session=requests) -> list[dict[str, Any]]:
    """Search openly licensed Openverse images or audio/video results."""
    query = _clean_query(query)
    if media_type not in {"images", "audio"}:
        raise MediaResearchError("Openverse supports images or audio in this search adapter.")
    response = session.get(
        f"https://api.openverse.org/v1/{media_type}/",
        params={"q": query, "page_size": max(1, min(int(limit), 20))},
        headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT,
    )
    response.raise_for_status()
    results = []
    for item in response.json().get("results", []):
        normalised = _normalise_result({
            "title": item.get("title"),
            "url": item.get("url"),
            "thumbnail": item.get("thumbnail"),
            "creator": item.get("creator"),
            "license": item.get("license"),
            "license_url": item.get("license_url"),
            "attribution": item.get("attribution"),
            "foreign_landing_url": item.get("foreign_landing_url"),
            "media_type": "image" if media_type == "images" else "audio",
        }, "openverse")
        if normalised:
            results.append(normalised)
    return results


def search_pixabay(query: str, media_type: str = "all", limit: int = 8, session=requests, timeout=TIMEOUT) -> list[dict[str, Any]]:
    """Search Pixabay when the owner supplies a free API key."""
    api_key = (os.environ.get("PIXABAY_API_KEY") or "").strip()
    if not api_key:
        return []
    query = _clean_query(query)
    if media_type not in {"all", "image", "video"}:
        raise MediaResearchError("Unsupported Pixabay media type.")
    endpoint = "https://pixabay.com/api/videos/" if media_type == "video" else "https://pixabay.com/api/"
    params = {"key": api_key, "q": query, "per_page": max(3, min(int(limit), 20))}
    if media_type == "all":
        params["image_type"] = "all"
    response = session.get(endpoint, params=params, headers={"User-Agent": USER_AGENT}, timeout=timeout)
    response.raise_for_status()
    results = []
    for item in response.json().get("hits", []):
        video_files = item.get("videos") or {}
        video_url = (video_files.get("medium") or video_files.get("small") or {}).get("url")
        url = video_url or item.get("largeImageURL") or item.get("webformatURL")
        normalised = _normalise_result({
            "title": item.get("tags") or "Pixabay media",
            "url": url,
            "thumbnail": item.get("userImageURL") or item.get("previewURL"),
            "creator": item.get("user"),
            "license": "Pixabay Content License",
            "license_url": "https://pixabay.com/service/license-summary/",
            "source_page": item.get("pageURL"),
            "media_type": "video" if video_url else "image",
        }, "pixabay")
        if normalised:
            results.append(normalised)
    return results



def search_internet_archive_videos(query: str, limit: int = 6, session=requests, timeout=TIMEOUT) -> list[dict[str, Any]]:
    """Search public Internet Archive moving-image items and resolve MP4 files."""
    query = _clean_query(query)
    response = session.get(
        "https://archive.org/advancedsearch.php",
        params={
            "q": f'mediatype:movies AND ({query})',
            "fl[]": ["identifier", "title", "description", "licenseurl", "creator"],
            "rows": max(1, min(int(limit), 8)), "page": 1, "output": "json",
        },
        headers={"User-Agent": USER_AGENT}, timeout=timeout,
    )
    response.raise_for_status()
    docs = (response.json().get("response") or {}).get("docs") or []
    results = []
    for doc in docs:
        identifier = str(doc.get("identifier") or "").strip()
        license_url = doc.get("licenseurl") or ""
        if not identifier or not license_url:
            continue
        try:
            metadata_response = session.get(
                f"https://archive.org/metadata/{identifier}",
                headers={"User-Agent": USER_AGENT}, timeout=timeout,
            )
            metadata_response.raise_for_status()
            metadata = metadata_response.json()
        except Exception:
            continue
        metadata_license = (metadata.get("metadata") or {}).get("licenseurl") or license_url
        if not metadata_license:
            continue
        files = metadata.get("files") or []
        candidates = [
            entry for entry in files
            if str(entry.get("name") or "").lower().endswith((".mp4", ".webm", ".mov", ".ogv"))
            and not entry.get("private") and not entry.get("source") == "metadata"
        ]
        candidates.sort(key=lambda entry: (
            "mp4" in str(entry.get("name", "")).lower(),
            int(entry.get("size") or 0) > 0,
        ), reverse=True)
        if not candidates:
            continue
        filename = str(candidates[0].get("name") or "")
        normalised = _normalise_result({
            "title": doc.get("title") or identifier,
            "url": f"https://archive.org/download/{identifier}/{filename}",
            "creator": doc.get("creator") or (metadata.get("metadata") or {}).get("creator", ""),
            "license": str(metadata_license),
            "license_url": str(metadata_license),
            "source_page": f"https://archive.org/details/{identifier}",
            "media_type": "video",
        }, "internet_archive")
        if normalised:
            results.append(normalised)
    return results


def search_nasa_videos(query: str, limit: int = 6, session=requests, timeout=TIMEOUT) -> list[dict[str, Any]]:
    """Search NASA's public media API and resolve downloadable video assets."""
    query = _clean_query(query)
    response = session.get(
        "https://images-api.nasa.gov/search",
        params={"q": query, "media_type": "video", "page": 1, "page_size": max(1, min(int(limit), 8))},
        headers={"User-Agent": USER_AGENT}, timeout=timeout,
    )
    response.raise_for_status()
    items = (response.json().get("collection") or {}).get("items") or []
    results = []
    for item in items:
        data = (item.get("data") or [{}])[0]
        nasa_id = str(data.get("nasa_id") or "").strip()
        title = data.get("title") or ""
        if not nasa_id or not title:
            continue
        try:
            manifest_response = session.get(
                f"https://images-api.nasa.gov/asset/{nasa_id}",
                headers={"User-Agent": USER_AGENT}, timeout=timeout,
            )
            manifest_response.raise_for_status()
            manifest = manifest_response.json()
        except Exception:
            continue
        video_urls = [
            url for url in manifest if isinstance(url, str)
            and urlparse(url).hostname == "images-assets.nasa.gov"
            and re.search(r"\\.(mp4|mov|webm)(?:$|[?#])", url, re.I)
        ]
        if not video_urls:
            continue
        video_urls.sort(key=lambda url: (".mp4" in url.lower(), "medium" in url.lower()), reverse=True)
        normalised = _normalise_result({
            "title": title,
            "url": video_urls[0],
            "creator": data.get("secondary_creator") or data.get("center") or "NASA",
            "license": "NASA media — verify item-specific credit and usage notes",
            "license_url": "https://www.nasa.gov/nasa-brand-center/images-and-media/",
            "source_page": f"https://images.nasa.gov/details/{nasa_id}",
            "media_type": "video",
        }, "nasa")
        if normalised:
            results.append(normalised)
    return results

_RELEVANCE_STOP_WORDS = {
    "a", "an", "and", "are", "at", "by", "close", "comparison", "demonstration",
    "demonstrates", "for", "from", "in", "into", "is", "it", "of", "on", "or",
    "show", "showing", "the", "to", "using", "with", "video", "footage", "shot",
    "camera", "scene", "visual", "direction", "macro", "side", "view", "overview",
    "professional", "high", "definition", "real", "time", "making", "process",
}


def _relevance_terms(value: str) -> set[str]:
    """Return meaningful, lightly normalized words for conservative title matching."""
    terms = set()
    for word in re.findall(r"[a-z0-9]+", str(value or "").lower()):
        if len(word) < 3 or word in _RELEVANCE_STOP_WORDS:
            continue
        # Normalize simple English plurals so 'panel' and 'panels' can match.
        if len(word) > 4 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
            word = word[:-1]
        terms.add(word)
    return terms


def is_relevant_media_result(query: str, item: dict[str, Any], minimum_matches: int = 2) -> bool:
    """Reject technically valid media whose title does not describe the requested subject."""
    query_terms = _relevance_terms(query)
    title_terms = _relevance_terms(item.get("title") or "")
    if not query_terms or not title_terms:
        return False
    matched = len(query_terms & title_terms)
    required = min(max(1, minimum_matches), len(query_terms))
    return matched >= required and (matched / len(query_terms)) >= 0.5




def search_pexels_videos(query: str, limit: int = 8, session=requests, timeout=TIMEOUT) -> list[dict[str, Any]]:
    """Search Pexels videos when a Pexels API key is configured."""
    api_key = (os.environ.get("PEXELS_API_KEY") or "").strip()
    if not api_key:
        return []
    query = _clean_query(query)
    response = session.get(
        "https://api.pexels.com/videos/search",
        params={"query": query, "per_page": max(1, min(int(limit), 15))},
        headers={"Authorization": api_key, "User-Agent": USER_AGENT},
        timeout=timeout,
    )
    response.raise_for_status()
    results = []
    for item in response.json().get("videos", []):
        files = item.get("video_files") or []
        files = sorted(
            (entry for entry in files if entry.get("link")),
            key=lambda entry: (entry.get("width") or 0) * (entry.get("height") or 0),
            reverse=True,
        )
        if not files:
            continue
        normalised = _normalise_result({
            "title": re.sub(r"[-_]+", " ", urlparse(item.get("url") or "").path.strip("/").split("/")[-1]) or "Pexels video",
            "url": files[0].get("link"),
            "thumbnail": item.get("image"),
            "creator": (item.get("user") or {}).get("name"),
            "license": "Pexels License",
            "license_url": "https://www.pexels.com/license/",
            "source_page": item.get("url"),
            "media_type": "video",
        }, "pexels")
        if normalised:
            results.append(normalised)
    return results


def _video_query_variants(query: str) -> list[str]:
    """Create a few concise, subject-focused alternatives without changing the topic."""
    clean = _clean_query(query)
    terms = [word for word in re.findall(r"[A-Za-z0-9]+", clean.lower())
             if len(word) > 2 and word not in _RELEVANCE_STOP_WORDS]
    variants = [clean]
    if len(terms) >= 3:
        variants.append(" ".join((terms[0], terms[-1])))
    elif len(terms) >= 2:
        variants.append(" ".join(terms[:2]))
    return list(dict.fromkeys(value for value in variants if value))[:2]


def search_educational_videos(
    query: str, limit: int = 8, timeout=(2, 4),
) -> dict[str, Any]:
    """Search multiple video providers and focused query variants independently.

    Provider failures are isolated: a Wikimedia 429 must not prevent a configured
    Pexels or Pixabay source from returning results.
    """
    sources = []
    results = []
    seen = set()
    providers = (
        ("wikimedia_commons", lambda q: search_wikimedia(q, limit=limit, media_type="video", timeout=timeout)),
        ("internet_archive", lambda q: search_internet_archive_videos(q, limit=limit, timeout=timeout)),
        ("nasa", lambda q: search_nasa_videos(q, limit=limit, timeout=timeout)),
        ("pexels", lambda q: search_pexels_videos(q, limit=limit, timeout=timeout)),
        ("pixabay", lambda q: search_pixabay(q, media_type="video", limit=limit, timeout=timeout)),
    )
    for query_variant in _video_query_variants(query):
        for source_name, search in providers:
            try:
                found = search(query_variant)
                sources.append({"source": source_name, "query": query_variant,
                                "ok": True, "results": len(found)})
                for item in found:
                    url = item.get("download_url")
                    if not url or url in seen:
                        continue
                    seen.add(url)
                    item["matched_query"] = query_variant
                    item["relevance_matches"] = len(
                        _relevance_terms(query) & _relevance_terms(item.get("title") or "")
                    )
                    item["relevance_terms"] = len(_relevance_terms(query))
                    item["relevance"] = round(
                        item["relevance_matches"] / max(1, item["relevance_terms"]), 2
                    )
                    results.append(item)
            except Exception as exc:
                sources.append({"source": source_name, "query": query_variant,
                                "ok": False, "results": 0, "error": str(exc)[:160]})
    results.sort(key=lambda item: (is_relevant_media_result(query, item),
                                   item.get("relevance", 0), bool(item.get("license")),))
    return {"results": results[:max(1, min(int(limit) * 4, 32))],
            "sources": sources, "queries": _video_query_variants(query)}

def search_educational_media(query: str, media_type: str = "all", limit: int = 8) -> list[dict[str, Any]]:
    """Aggregate free sources, deduplicate URLs and rank exact title matches first."""
    query = _clean_query(query)
    if media_type not in {"all", "image", "video"}:
        raise MediaResearchError("Media type must be all, image or video.")
    results: list[dict[str, Any]] = []
    # Commons is the primary source for diagrams and technical reference images.
    results.extend(search_wikimedia(query, limit=limit, media_type=media_type))
    if media_type != "video":
        results.extend(search_openverse(query, media_type="images", limit=limit))
    results.extend(search_pixabay(query, media_type=media_type, limit=limit))

    seen = set()
    unique = []
    terms = _relevance_terms(query)
    for item in results:
        url = item["download_url"]
        if url in seen:
            continue
        seen.add(url)
        title_terms = _relevance_terms(item.get("title") or "")
        matched = sorted(terms & title_terms)
        item["relevance_matches"] = len(matched)
        item["relevance_terms"] = len(terms)
        item["relevance"] = round(len(matched) / max(1, len(terms)), 2)
        unique.append(item)
    unique.sort(key=lambda item: (item["relevance"], bool(item["license"])), reverse=True)
    return unique[: max(1, min(int(limit) * 3, 40))]


def download_educational_asset(asset: dict[str, Any], destination: str, session=requests, timeout=TIMEOUT, max_bytes: int = MAX_DOWNLOAD_BYTES) -> dict[str, Any]:
    """Download a selected search result with strict host, type and size checks."""
    url = str(asset.get("download_url") or "")
    parsed = urlparse(url)
    if parsed.scheme != "https" or not _is_allowed_media_host(parsed.hostname):
        raise MediaResearchError("This download host is not approved.")
    if not asset.get("license") or not asset.get("source_page"):
        raise MediaResearchError("The asset is missing required licence or source information.")

    # Validate every redirect target to prevent an allowlisted URL from redirecting
    # downloads to an arbitrary host or private network endpoint.
    current_url = url
    response = None
    for _ in range(4):
        parsed_current = urlparse(current_url)
        if parsed_current.scheme != "https" or not _is_allowed_media_host(parsed_current.hostname):
            raise MediaResearchError("The download redirected to a host that is not approved.")
        response = session.get(
            current_url, headers={"User-Agent": USER_AGENT},
            timeout=timeout, stream=True, allow_redirects=False,
        )
        if response.status_code not in {301, 302, 303, 307, 308}:
            break
        next_url = response.headers.get("Location")
        if not next_url:
            raise MediaResearchError("The media source returned an invalid redirect.")
        from urllib.parse import urljoin
        current_url = urljoin(current_url, next_url)
    else:
        raise MediaResearchError("The media source exceeded the redirect limit.")
    if response is None:
        raise MediaResearchError("The media source returned no response.")
    response.raise_for_status()
    content_type = (response.headers.get("Content-Type") or "").split(";")[0].lower()
    if not (content_type.startswith("image/") or content_type.startswith("video/")):
        raise MediaResearchError("The source did not return an image or video file.")
    suffix = os.path.splitext(urlparse(current_url).path)[1].lower()
    allowed_extensions = VIDEO_EXTENSIONS if content_type.startswith("video/") else IMAGE_EXTENSIONS
    if suffix and suffix not in allowed_extensions:
        raise MediaResearchError("The downloaded file extension does not match its media type.")

    total = 0
    os.makedirs(os.path.dirname(os.path.abspath(destination)), exist_ok=True)
    try:
        with open(destination, "wb") as output:
            for chunk in response.iter_content(chunk_size=256 * 1024):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    raise MediaResearchError(f"Asset exceeds the {max_bytes // (1024 * 1024)} MB download limit.")
                output.write(chunk)
        if total == 0:
            raise MediaResearchError("The source returned an empty file.")
    except Exception:
        if os.path.exists(destination):
            os.remove(destination)
        raise
    return {
        "path": destination,
        "bytes": total,
        "content_type": content_type,
        "license": asset["license"],
        "license_url": asset.get("license_url", ""),
        "creator": asset.get("creator", ""),
        "source_page": asset["source_page"],
    }
