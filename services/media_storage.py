"""Server-side uploads to the application's Supabase Storage bucket."""
import logging
import os
import uuid
from urllib.parse import quote

import requests

logger = logging.getLogger(__name__)


def upload_media_bytes_to_supabase(data: bytes, content_type="image/png", extension="png") -> str:
    """Upload bytes to a public Supabase Storage bucket and return its public URL.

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


def download_public_media(url: str, timeout=120) -> bytes:
    """Download a previously uploaded public Supabase Storage object."""
    if not isinstance(url, str) or not url.startswith("https://"):
        raise ValueError("A valid HTTPS Supabase Storage URL is required.")
    response = requests.get(url, timeout=timeout)
    response.raise_for_status()
    return response.content
