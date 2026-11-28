"""Cloudflare Workers AI image generation and Cloudflare R2 media storage.

Free-tier image generation is deliberately isolated from FAL: this module
never imports or calls fal_client.
"""
import base64
import logging
import os
import uuid
from urllib.parse import urlparse

import boto3
import requests
from botocore.config import Config

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "@cf/black-forest-labs/flux-1-schnell"
MODEL_ENDPOINT = "https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/{model}"


def _required_env(name):
    value = (os.environ.get(name) or "").strip()
    if not value:
        raise RuntimeError(f"{name} is not configured.")
    return value


def _r2_client():
    account_id = _required_env("CLOUDFLARE_ACCOUNT_ID")
    access_key = _required_env("CLOUDFLARE_R2_ACCESS_KEY_ID")
    secret_key = _required_env("CLOUDFLARE_R2_SECRET_ACCESS_KEY")
    return boto3.client(
        "s3",
        endpoint_url=f"https://{account_id}.r2.cloudflarestorage.com",
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name="auto",
        config=Config(signature_version="s3v4", retries={"max_attempts": 3}),
    )


def upload_image_bytes_to_r2(image_bytes, content_type="image/png", extension="png"):
    """Upload image bytes to R2 and return the configured public URL."""
    bucket = _required_env("CLOUDFLARE_R2_BUCKET")
    public_url = _required_env("CLOUDFLARE_R2_PUBLIC_URL").rstrip("/")
    parsed = urlparse(public_url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise RuntimeError("CLOUDFLARE_R2_PUBLIC_URL must be an HTTPS public bucket URL.")

    key = f"generated/{uuid.uuid4().hex}.{extension.lstrip('.')}"
    _r2_client().put_object(
        Bucket=bucket,
        Key=key,
        Body=image_bytes,
        ContentType=content_type,
        CacheControl="public, max-age=31536000, immutable",
    )
    return f"{public_url}/{key}"


def generate_cloudflare_image(prompt, aspect_ratio="1:1"):
    """Generate FLUX.1 schnell through Workers AI and persist it in Cloudflare R2."""
    prompt = (prompt or "").strip()
    if not prompt:
        return {"success": False, "error": "Please enter an image prompt."}

    try:
        account_id = _required_env("CLOUDFLARE_ACCOUNT_ID")
        api_token = _required_env("CLOUDFLARE_API_TOKEN")
        model = (os.environ.get("CLOUDFLARE_IMAGE_MODEL") or DEFAULT_MODEL).strip()
        dimensions = {
            "1:1": (1024, 1024),
            "16:9": (1344, 768),
            "9:16": (768, 1344),
        }
        width, height = dimensions.get(aspect_ratio, dimensions["1:1"])
        endpoint = MODEL_ENDPOINT.format(account_id=account_id, model=model)
        response = requests.post(
            endpoint,
            headers={
                "Authorization": f"Bearer {api_token}",
                "Content-Type": "application/json",
            },
            json={
                "prompt": prompt[:2048],
                "width": width,
                "height": height,
                "num_steps": 4,
            },
            timeout=180,
        )
        if not response.ok:
            try:
                detail = response.json().get("errors") or response.json().get("messages")
            except (ValueError, AttributeError):
                detail = response.text[:300]
            logger.warning("Workers AI image request failed: HTTP %s %s", response.status_code, detail)
            response.raise_for_status()

        payload = response.json()
        result = payload.get("result") if isinstance(payload, dict) else None
        encoded_image = result.get("image") if isinstance(result, dict) else result
        if not encoded_image and isinstance(payload, dict):
            encoded_image = payload.get("image")
        if not isinstance(encoded_image, str) or not encoded_image:
            raise RuntimeError("Cloudflare Workers AI returned no image data.")

        image_bytes = base64.b64decode(encoded_image, validate=True)
        from PIL import Image
        from io import BytesIO
        with Image.open(BytesIO(image_bytes)) as image:
            image.verify()
            image_format = (image.format or "PNG").upper()
        content_type = "image/jpeg" if image_format in {"JPEG", "JPG"} else "image/png"
        extension = "jpg" if content_type == "image/jpeg" else "png"
        image_url = upload_image_bytes_to_r2(image_bytes, content_type, extension)
        return {"success": True, "image_url": image_url, "provider": "cloudflare_workers_ai"}
    except requests.RequestException as exc:
        logger.warning("Cloudflare Workers AI request failed: %s", str(exc)[:300])
        return {"success": False, "error": "Cloudflare image generation is temporarily unavailable. Please try again."}
    except Exception as exc:
        logger.warning("Cloudflare image generation failed: %s", str(exc)[:300])
        return {"success": False, "error": "Cloudflare image generation or storage is not configured correctly."}
