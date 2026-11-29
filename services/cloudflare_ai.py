"""Cloudflare Workers AI image generation with Supabase Storage media persistence.

Free-tier image generation is deliberately isolated from FAL: this module
never imports or calls fal_client.
Supports multi-account fallback (Account 1, 2, 3...) with automatic cooldowns
on 429 rate limits, auth errors, and service interruptions.
"""
import base64
import logging
import os
from io import BytesIO

import requests
from PIL import Image

from services.cloudflare_fallback import (
    execute_cloudflare_with_fallback,
    get_all_cloudflare_accounts,
)
from services.media_storage import upload_media_bytes_to_supabase

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "@cf/black-forest-labs/flux-1-schnell"
MODEL_ENDPOINT = "https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/{model}"


def generate_cloudflare_image(prompt, aspect_ratio="1:1"):
    """Generate FLUX.1 schnell through Workers AI and persist it in Supabase Storage.

    FLUX.1 schnell accepts only prompt and steps. It does not support
    width/height, so aspect_ratio is retained for API compatibility but
    does not change the model's output dimensions.

    Automatically falls back across multiple configured Cloudflare accounts
    (CLOUDFLARE_ACCOUNT_ID_1/2/3, CLOUDFLARE_API_TOKEN_1/2/3) if rate limits
    (429) or inference errors occur.
    """
    prompt = (prompt or "").strip()
    if not prompt:
        return {"success": False, "error": "Please enter an image prompt."}

    accounts = get_all_cloudflare_accounts()
    if not accounts:
        return {"success": False, "error": "Cloudflare Workers AI is not configured."}

    model = (os.environ.get("CLOUDFLARE_IMAGE_MODEL") or DEFAULT_MODEL).strip()

    def _attempt_worker(account_id: str, api_token: str, acc_meta: dict) -> dict:
        endpoint = MODEL_ENDPOINT.format(account_id=account_id, model=model)
        response = requests.post(
            endpoint,
            headers={
                "Authorization": f"Bearer {api_token}",
                "Content-Type": "application/json",
            },
            json={
                "prompt": prompt[:2048],
                "steps": 4,
            },
            timeout=180,
        )
        if not response.ok:
            try:
                detail = response.json().get("errors") or response.json().get("messages")
            except (ValueError, AttributeError):
                detail = response.text[:300]
            logger.warning(
                "Workers AI image request on %s failed: HTTP %s %s",
                acc_meta.get("name", "Account"),
                response.status_code,
                detail,
            )
            response.raise_for_status()
            raise requests.HTTPError(f"HTTP {response.status_code}: {detail}", response=response)

        payload = response.json()
        result = payload.get("result") if isinstance(payload, dict) else None
        encoded_image = result.get("image") if isinstance(result, dict) else result
        if not encoded_image and isinstance(payload, dict):
            encoded_image = payload.get("image")
        if not isinstance(encoded_image, str) or not encoded_image:
            raise requests.RequestException("Cloudflare Workers AI returned no image data.")

        image_bytes = base64.b64decode(encoded_image, validate=True)
        with Image.open(BytesIO(image_bytes)) as image:
            image.verify()
            image_format = (image.format or "PNG").upper()
        content_type = "image/jpeg" if image_format in {"JPEG", "JPG"} else "image/png"
        extension = "jpg" if content_type == "image/jpeg" else "png"

        image_url = upload_media_bytes_to_supabase(image_bytes, content_type, extension)
        return {
            "success": True,
            "image_url": image_url,
            "provider": "cloudflare_workers_ai",
            "account_used": acc_meta.get("name", "Cloudflare Account"),
        }

    try:
        res = execute_cloudflare_with_fallback(
            _attempt_worker,
            operation_name=f"Cloudflare Workers AI image generation ({model})",
        )
        return res
    except (requests.RequestException, RuntimeError) as exc:
        err_msg = str(exc).lower()
        if "storage" in err_msg or "supabase" in err_msg:
            return {"success": False, "error": "Cloudflare image generation or storage is not configured correctly."}
        logger.warning("Cloudflare Workers AI request failed across accounts: %s", str(exc)[:300])
        return {"success": False, "error": "Cloudflare image generation is temporarily unavailable. Please try again."}
    except Exception as exc:
        logger.warning("Cloudflare image generation failed: %s", str(exc)[:300])
        return {"success": False, "error": "Cloudflare image generation or storage is not configured correctly."}
