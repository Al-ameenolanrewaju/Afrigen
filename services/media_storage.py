"""Server-side uploads to the application's Supabase Storage bucket."""
import logging
import os
import uuid
from urllib.parse import quote

import requests

logger = logging.getLogger(__name__)


def upload_media_bytes_to_supabase(data, content_type="image/png", extension="png") -> str:
    """Upload bytes or a binary file stream to a public Supabase Storage bucket.

    Requires a server-only service-role key. Never expose that key to browsers.
    The target bucket must already exist and be configured as public.
    """
    project_url = (os.environ.get("SUPABASE_URL") or "").strip().rstrip("/")
    service_key = (os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
    bucket = (os.environ.get("SUPABASE_STORAGE_BUCKET") or "generated-media").strip()
    if not project_url or not service_key or not bucket:
        raise RuntimeError(
            "SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY, and SUPABASE_STORAGE_BUCKET are required."
        )
    if not project_url.startswith("https://"):
        raise RuntimeError("SUPABASE_URL must use HTTPS.")

    object_path = f"generated/{uuid.uuid4().hex}.{extension.lstrip('.')}"
    bucket_path = quote(bucket, safe="")
    encoded_object_path = quote(object_path, safe="/")
    upload_url = f"{project_url}/storage/v1/object/{bucket_path}/{encoded_object_path}"
    response = requests.post(
        upload_url,
        headers={
            "Authorization": f"Bearer {service_key}",
            "apikey": service_key,
            "Content-Type": content_type,
            "Cache-Control": "31536000",
            "x-upsert": "false",
        },
        data=data,
        timeout=60,
    )
    response.raise_for_status()
    return (
        f"{project_url}/storage/v1/object/public/"
        f"{bucket_path}/{encoded_object_path}"
    )


def delete_supabase_media_object(public_url: str) -> bool:
    """Delete one generated object only when its URL belongs to our configured bucket.

    Returns True when Storage confirms deletion. Unsafe, foreign, or legacy URLs
    are left untouched and return False.
    """
    from urllib.parse import unquote, urlsplit

    project_url = (os.environ.get("SUPABASE_URL") or "").strip().rstrip("/")
    service_key = (os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
    bucket = (os.environ.get("SUPABASE_STORAGE_BUCKET") or "generated-media").strip()
    if not project_url or not service_key or not bucket or not public_url:
        logger.warning("Skipping Supabase media deletion: storage configuration or URL is missing")
        return False

    try:
        expected = urlsplit(project_url)
        parsed = urlsplit(public_url)
        prefix = f"/storage/v1/object/public/{bucket}/"
        if (
            parsed.scheme != "https"
            or parsed.scheme != expected.scheme
            or parsed.netloc.lower() != expected.netloc.lower()
            or not parsed.path.startswith(prefix)
        ):
            logger.warning("Skipping deletion for a media URL outside the configured public bucket")
            return False

        object_path = unquote(parsed.path[len(prefix):])
        segments = object_path.split("/")
        if (
            not object_path
            or not segments[0] == "generated"
            or any(part in {"", ".", ".."} for part in segments)
        ):
            logger.warning("Skipping deletion for an unexpected generated-media object path")
            return False

        bucket_path = quote(bucket, safe="")
        encoded_object_path = quote(object_path, safe="/")
        delete_url = (
            f"{project_url}/storage/v1/object/{bucket_path}/{encoded_object_path}"
        )
        response = requests.delete(
            delete_url,
            headers={
                "Authorization": f"Bearer {service_key}",
                "apikey": service_key,
            },
            timeout=30,
        )
        response.raise_for_status()
        logger.info("Deleted published preview from Supabase Storage: %s", object_path)
        return True
    except requests.RequestException:
        logger.exception("Could not delete published preview from Supabase Storage")
        return False
