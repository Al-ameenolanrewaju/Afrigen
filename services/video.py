import re
import os
import logging
import math
import time
import subprocess
import tempfile
import requests
import fal_client
from huggingface_hub import InferenceClient
from services.ai_products import (
    IMAGE_MODEL_REGISTRY,
    VIDEO_MODEL_REGISTRY,
    customer_error,
    redact_secrets,
)

os.environ["FAL_KEY"] = os.environ.get("FAL_KEY", "")

logger = logging.getLogger(__name__)

MAX_RETRIES = 3
RETRY_DELAY = 5  # seconds between retries

def _extract_fal_video_url(result, _depth=0, _seen=None):
    """Read a video URL from dict- or SDK-object-shaped Fal result payloads."""
    if result is None or _depth > 6:
        return None
    if _seen is None:
        _seen = set()
    obj_id = id(result)
    if obj_id in _seen:
        return None
    _seen.add(obj_id)

    def _read(obj, key):
        if isinstance(obj, dict):
            return obj.get(key)
        return getattr(obj, key, None)

    direct_url = _read(result, "url")
    if isinstance(direct_url, str) and direct_url.startswith("https://"):
        return direct_url

    for key in ("video", "data", "output", "result"):
        nested = _read(result, key)
        if nested is not None:
            found = _extract_fal_video_url(nested, _depth=_depth + 1, _seen=_seen)
            if found:
                return found
    return None


def _parse_fal_status(status):
    """Normalize fal_client.status() payloads (SDK Status dataclasses, dicts, strings).

    Returns (normalized_state, error_detail) where normalized_state is one of:
    'COMPLETED', 'FAILED', 'EXPIRED', or 'PENDING'.
    """
    if status is None:
        return "PENDING", None

    error_detail = status.get("error") if isinstance(status, dict) else getattr(status, "error", None)
    if error_detail:
        return "FAILED", str(error_detail)

    raw_state = status.get("status") if isinstance(status, dict) else getattr(status, "status", None)
    if raw_state is None:
        raw_state = status if isinstance(status, str) else type(status).__name__
    state_upper = str(raw_state).upper()

    if "EXPIRED" in state_upper:
        return "EXPIRED", None
    if "FAILED" in state_upper or "ERROR" in state_upper or "CANCEL" in state_upper:
        return "FAILED", None
    if "COMPLETED" in state_upper:
        return "COMPLETED", None
    return "PENDING", None


# Bold TTF bundled in the repo so drawtext always has a font, regardless of host.
FONT_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "static", "fonts", "DejaVuSans-Bold.ttf",
)


def generate_video(
    prompt,
    style="cinematic",
    aspect_ratio="16:9",
    extended=False,
    duration="5",
    allow_fal=False,
    max_attempts=None,
    on_submitted=None,
):
    if not allow_fal:
        return {"success": False, "error": "Video generation is a Pro feature."}
    model, arguments = _build_t2v_request(prompt, style, aspect_ratio, extended, duration=duration)
    last_error = None
    attempts = max(1, int(max_attempts if max_attempts is not None else MAX_RETRIES))

    for attempt in range(1, attempts + 1):
        request_id = None
        try:
            print(f"Video attempt {attempt}/{attempts} - model: {model}")

            # Submit once, then poll deliberately. fal_client.subscribe() uses a
            # tight internal polling loop that can hammer the queue API and hold
            # Script Studio's only scheduler slot for the entire provider render.
            handler = fal_client.submit(model, arguments=arguments)
            request_id = handler.get("request_id") if isinstance(handler, dict) else getattr(handler, "request_id", None)
            if not request_id:
                raise RuntimeError("Fal accepted the request but returned no request ID.")
            print(f"FAL video request accepted: model={model} request_id={request_id}")
            if on_submitted and request_id:
                # Persist the provider request ID before polling. If this callback
                # fails, return an ambiguous accepted state; never submit again.
                try:
                    on_submitted(model, request_id)
                except Exception:
                    logger.exception("Could not persist accepted video request ID")
                    return {
                        "success": False,
                        "accepted": True,
                        "ambiguous": True,
                        "request_id": request_id,
                        "model": model,
                        "error": "Provider accepted the request but its tracking record could not be confirmed.",
                    }

            deadline = time.monotonic() + 900
            poll_interval = 10
            while time.monotonic() < deadline:
                # fal_client==1.0.0 status() uses `with_logs` (default False), not `logs`.
                # Calling with positional (model, request_id) works across SDK versions and mocks.
                status = fal_client.status(model, request_id)
                state, status_error = _parse_fal_status(status)
                print(f"FAL video status: request_id={request_id} state={state}")
                if state == "COMPLETED":
                    result = fal_client.result(model, request_id)
                    video_url = _extract_fal_video_url(result)
                    if video_url:
                        print(f"Video generated successfully on attempt {attempt}; request_id={request_id}")
                        return {"success": True, "video_url": video_url, "request_id": request_id}
                    raise RuntimeError("Fal completed the video request without returning a video URL.")
                if state in ("FAILED", "EXPIRED"):
                    detail = f" ({status_error})" if status_error else ""
                    raise RuntimeError(f"Fal video request {state.lower()} (request_id={request_id}){detail}.")
                time.sleep(poll_interval)

            # A timeout is ambiguous: do not submit a duplicate billable job.
            raise TimeoutError(f"Fal video request exceeded the 15-minute render limit (request_id={request_id}).")

        except TimeoutError as e:
            # The provider may still be rendering after our wait window. Never
            # retry an ambiguous accepted request: that could create a second
            # billable video for the same scene.
            print(f"Video request timed out without resubmission: {redact_secrets(str(e))}")
            return {
                "success": False,
                "error": redact_secrets(str(e)),
                "request_id": request_id,
                "timed_out": True,
            }
        except Exception as e:
            error_str = str(e)
            last_error = error_str
            # Only explicit client/auth/billing/validation rejection codes prove
            # the provider refused the request before accepting billable work.
            definitive_rejection = bool(re.search(
                r"(?:HTTP\s*)?(?:400|401|402|403|422)\b", error_str, re.IGNORECASE
            ))
            print(
                f"Video attempt {attempt}/{attempts} failed: "
                f"{redact_secrets(error_str)}; request_id={request_id if 'request_id' in locals() else 'not-issued'}"
            )

            # Never retry an accepted/ambiguous request: that could bill twice.
            if (
                "Exhausted balance" in error_str or "403" in error_str or "401" in error_str
                or ("request_id" in locals() and request_id)
                or attempt >= attempts
            ):
                return {
                    "success": False,
                    "error": redact_secrets(error_str),
                    "request_id": request_id if "request_id" in locals() else None,
                    "definitive_rejection": definitive_rejection and not ("request_id" in locals() and request_id),
                }

            print(f"Retrying in {RETRY_DELAY} seconds...")
            time.sleep(RETRY_DELAY)

    return {"success": False, "error": redact_secrets(last_error or "Unknown FAL video error.")}


# Text-to-video models:
#   LTX-2.3 Fast         - fast text-to-video for anime/social styles (6-20s).
#   Kling t2v            - standard text-to-video for cinematic/realistic styles.
#   Kling t2v pro        - premium Movie Scene Studio generation for Studio/Director.
LTX_MODEL = VIDEO_MODEL_REGISTRY["text_to_video"]["legacy_fast"]
ANIMATEDIFF_MODEL = VIDEO_MODEL_REGISTRY["text_to_video"]["fast"]
KLING_T2V_MODEL = VIDEO_MODEL_REGISTRY["text_to_video"]["standard"]
KLING_PRO_MODEL = VIDEO_MODEL_REGISTRY["text_to_video"]["professional"]

ANIMATEDIFF_STYLES = {"anime", "social"}
# Styles that use Kling Pro for maximum cinematic quality (Director/Studio tier)
KLING_PRO_STYLES = {"movie"}

# Credit pricing. Premium Kling videos cost more than the cheaper AnimateDiff path.
KLING_VIDEO_COST = 10
CHEAP_VIDEO_COST = 5
KLING_CREDITS_PER_SECOND = 1.5


def estimate_fal_video_cost(model, duration="5"):
    """Estimate Fal spend for one video request in USD."""
    duration_seconds = int(str(duration or "5"))
    if "animatediff" in str(model).lower():
        return 0.0
    if "kling" in str(model).lower():
        if "image-to-video" in str(model).lower():
            return round(duration_seconds * 0.098, 3)
        return round(duration_seconds * 0.045, 3)
    return 0.02


def estimate_fal_image_to_video_cost(duration="5"):
    """Estimate Kling image-to-video spend using the midpoint of its price range."""
    return estimate_fal_video_cost("kling image-to-video", duration)


def text_to_video_cost(style, extended=False, duration="5"):
    """Credits for a text-to-video generation.

    Duration-based premium pricing lets Pro users extend the clip beyond the
    default 5s base. The legacy `extended` boolean remains supported for older
    call sites; newer ones can pass `duration` directly.
    """
    duration = str(duration or "5")
    if duration not in {"5", "10", "15", "20"}:
        duration = "5"

    from services.pricing import get_pricing
    cheap_video_cost = int(get_pricing("cheap_video_cost"))
    kling_video_cost = int(get_pricing("kling_video_cost"))
    kling_credits_per_second = get_pricing("kling_credits_per_second")
    if style in ANIMATEDIFF_STYLES:
        if duration in {"10", "15", "20"}:
            return int(duration)
        return cheap_video_cost

    # Movie Scene Studio uses Kling Pro — premium pricing (1.5x multiplier)
    if style in KLING_PRO_STYLES:
        base = math.ceil(int(duration) * kling_credits_per_second)
        return math.ceil(base * 1.5)

    if duration in {"10", "15", "20"}:
        return math.ceil(int(duration) * kling_credits_per_second)
    if extended:
        return kling_video_cost
    return cheap_video_cost

# AnimateDiff takes a video_size enum instead of an aspect_ratio string.
ANIMATEDIFF_VIDEO_SIZE = {
    "16:9": "landscape_16_9",
    "9:16": "portrait_16_9",
    "1:1": "square_hd",
}


def _build_t2v_request(prompt, style, aspect_ratio, extended, duration="5"):
    """Pick the text-to-video model + arguments for a given style/quality.

    The single source of truth shared by the website's async path
    (generate_video_async) and the bot's synchronous path (generate_video), so
    both produce identical high-quality videos:
      - anime/social  -> LTX-2.3 Fast (mapped to supported 6-20s durations)
      - all others    -> premium Kling AI (5s standard, 10s extended)
    """
    duration = str(duration or "5")
    if duration not in {"5", "10", "15", "20"}:
        duration = "5"

    if style in ANIMATEDIFF_STYLES:
        model = ANIMATEDIFF_MODEL
    elif style in KLING_PRO_STYLES:
        # Movie Scene Studio: Kling Pro for maximum cinematic quality
        model = KLING_PRO_MODEL
    else:
        # Standardize on Kling AI for cinematic, realistic, and African video generation.
        model = KLING_T2V_MODEL

    arguments = {"prompt": prompt}

    if model == ANIMATEDIFF_MODEL:
        # LTX-2.3 Fast accepts 6, 8, 10, 12, 14, 16, 18, or 20 seconds.
        # Preserve the existing UI choices by mapping 5s -> 6s and 15s -> 16s.
        arguments["duration"] = {"5": "6", "10": "10", "15": "16", "20": "20"}[duration]
        arguments["aspect_ratio"] = "9:16" if aspect_ratio == "9:16" else "16:9"
    elif model in (KLING_T2V_MODEL, KLING_PRO_MODEL):
        arguments["aspect_ratio"] = aspect_ratio if aspect_ratio in ("16:9", "9:16", "1:1") else "16:9"
        arguments["duration"] = "10" if str(duration) in {"10", "15", "20"} else "5"
        arguments["negative_prompt"] = (
            "blurry, distorted faces, deformed anatomy, low quality, warped, "
            "glitch, pixelated, amateur, oversaturated, text watermark"
        )

    return model, arguments


def generate_video_async(prompt, style="cinematic", aspect_ratio="16:9", webhook_url=None, extended=False, duration="5", request_id=None, original_prompt=None, allow_fal=False):
    if not allow_fal:
        return {"success": False, "error": "Video generation is a Pro feature."}
    model, arguments = _build_t2v_request(prompt, style, aspect_ratio, extended, duration=duration)
    prompt_text = prompt.strip() if isinstance(prompt, str) else ""
    if not prompt_text:
        print(f"FAL submission skipped request_id={request_id} status=invalid_prompt original_prompt={original_prompt!r} refined_prompt={prompt!r}")
        return {"success": False, "error": "The refined prompt was empty. Please try again."}

    arguments["prompt"] = prompt_text
    print(
        f"FAL submission request_id={request_id} status=attempting "
        f"original_prompt={original_prompt!r} refined_prompt={prompt_text!r} "
        f"model={model} arguments={arguments!r}"
    )
    try:
        # Submit exactly once. A timeout after acceptance is ambiguous and must
        # not trigger another potentially billable Fal job.
        handler = fal_client.submit(
            model,
            arguments=arguments,
            webhook_url=webhook_url
        )
        fal_request_id = getattr(handler, "request_id", None)
        print(
            f"FAL submission request_id={request_id} status=accepted "
            f"fal_request_id={fal_request_id}"
        )
        if not fal_request_id:
            return {"success": False, "error": customer_error("video")}
        return {"success": True, "request_id": fal_request_id}
    except Exception as e:
        error_str = str(e)
        print(
            f"FAL submission request_id={request_id} status=unknown_error "
            f"model={model} error={redact_secrets(error_str)}"
        )
        return {"success": False, "error": customer_error("video")}


def generate_video_from_image(image_url, prompt, duration="5", aspect_ratio="16:9", allow_fal=False):
    if not allow_fal:
        return None
    # Kling expects duration as the string "5" or "10". Guard against anything else.
    duration = str(duration)
    if duration not in ("5", "10"):
        duration = "5"

    if aspect_ratio not in ("16:9", "9:16", "1:1"):
        aspect_ratio = "16:9"

    models = VIDEO_MODEL_REGISTRY["image_to_video"]

    for model in models:
        last_error = None
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                print(f"Image-to-video attempt {attempt}/{MAX_RETRIES} - model: {model}")

                result = fal_client.subscribe(
                    model,
                    arguments={
                        "prompt": str(prompt),
                        "image_url": str(image_url),
                        "duration": duration,
                        "aspect_ratio": aspect_ratio
                    }
                )

                print("SUCCESS:", result)

                if result and "video" in result:
                    return result["video"]["url"]

                raise Exception("No video in response")

            except Exception as e:
                error_str = str(e)
                last_error = error_str
                print(f"Video model attempt {attempt} failed: {redact_secrets(error_str)}")

                if "Exhausted balance" in error_str or "403" in error_str or "401" in error_str:
                    print(f"Model unavailable for this request ({model}). Trying next fallback model.")
                    break

                elif "404" in error_str:
                    print(f"Skipping invalid model: {model}")
                    break

                if attempt < MAX_RETRIES:
                    print(f"Retrying in {RETRY_DELAY} seconds...")
                    time.sleep(RETRY_DELAY)

    if last_error:
        raise RuntimeError(customer_error("video"))

    return None


def generate_video_from_image_async(
    image_url,
    prompt,
    webhook_url,
    duration="5",
    aspect_ratio="16:9",
    allow_fal=False,
):
    if not allow_fal:
        return {"success": False, "error": "Image-to-video is a Pro feature."}

    duration = str(duration)
    if duration not in ("5", "10"):
        duration = "5"
    if aspect_ratio not in ("16:9", "9:16", "1:1"):
        aspect_ratio = "16:9"
    prompt_text = prompt.strip() if isinstance(prompt, str) else ""
    if not prompt_text:
        return {"success": False, "error": "The refined prompt was empty. Please try again."}

    model = "fal-ai/kling-video/v3/pro/image-to-video"
    try:
        handler = fal_client.submit(
            model,
            arguments={
                "prompt": prompt_text,
                "image_url": str(image_url),
                "duration": duration,
                "aspect_ratio": aspect_ratio,
            },
            webhook_url=webhook_url,
        )
        request_id = getattr(handler, "request_id", None)
        if not request_id:
            return {
                "success": False,
                "error": customer_error("video"),
            }
        return {"success": True, "request_id": request_id}
    except Exception as exc:
        print(f"Image-to-video submission failed: {redact_secrets(str(exc))}")
        return {"success": False, "error": customer_error("video")}


def add_text_overlay(video_url, text):
    """Burn `text` onto the finished video as a bold, legible caption.

    The AI video models render text poorly, so we overlay it ourselves with a
    real ffmpeg drawtext pass (ffmpeg binary shipped by the imageio-ffmpeg pip
    package - no system install needed). The captioned file is re-uploaded to
    fal's CDN so it survives the host's ephemeral disk.

    Best-effort: on ANY problem (no text, download/ffmpeg/upload failure) the
    original `video_url` is returned unchanged, so a caption never costs us the
    video itself.
    """
    if not text or not text.strip():
        return video_url

    import textwrap

    # Keep captions short and wrapped so they stay readable on screen.
    wrapped = "\n".join(textwrap.wrap(text.strip()[:80], width=22)[:3])

    in_path = out_path = txt_path = None
    try:
        import imageio_ffmpeg
        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()

        # Download the source video.
        fd_in, in_path = tempfile.mkstemp(suffix=".mp4")
        os.close(fd_in)
        with requests.get(video_url, stream=True, timeout=120) as r:
            r.raise_for_status()
            with open(in_path, "wb") as f:
                for chunk in r.iter_content(chunk_size=1 << 16):
                    f.write(chunk)

        # drawtext reads the caption from a file (textfile=), which sidesteps
        # all the filter-string escaping headaches for arbitrary user text and
        # handles multi-line cleanly.
        fd_txt, txt_path = tempfile.mkstemp(suffix=".txt")
        with os.fdopen(fd_txt, "w", encoding="utf-8") as f:
            f.write(wrapped)

        fd_out, out_path = tempfile.mkstemp(suffix=".mp4")
        os.close(fd_out)

        # Forward slashes + single quotes keep paths valid inside the filtergraph
        # on both Windows (local) and Linux (Render).
        font = FONT_PATH.replace("\\", "/")
        txt = txt_path.replace("\\", "/")
        drawtext = (
            f"drawtext=fontfile='{font}':textfile='{txt}'"
            ":fontcolor=white:fontsize=h/14:line_spacing=8"
            ":box=1:boxcolor=black@0.5:boxborderw=20"
            ":borderw=3:bordercolor=black@0.9"
            ":x=(w-text_w)/2:y=h-text_h-(h*0.08)"
        )

        cmd = [
            ffmpeg_exe, "-y", "-i", in_path,
            "-vf", drawtext,
            "-codec:a", "copy",
            out_path,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if result.returncode != 0:
            stderr_tail = (result.stderr or "")[-800:]
            lowered = stderr_tail.lower()
            if "drawtext" in lowered or "filter not found" in lowered or "no such filter" in lowered:
                print("DRAWTEXT FILTER UNAVAILABLE; skipping text overlay gracefully:", stderr_tail)
                return video_url
            print("DRAWTEXT FFMPEG ERROR:", stderr_tail)
            return video_url

        new_url = fal_client.upload_file(out_path)
        return new_url or video_url

    except Exception as e:
        print("TEXT OVERLAY ERROR:", str(e))
        return video_url
    finally:
        for p in (in_path, out_path, txt_path):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass


def add_watermark_to_video(video_url, watermark_text="Made with Afrigen.com.ng"):
    """Burn a subtle branding watermark badge on videos generated by free tier users.

    Best-effort: returns the original `video_url` on any error so a watermark
    never costs the user their video.
    """
    if not video_url:
        return video_url

    in_path = out_path = None
    try:
        import imageio_ffmpeg
        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()

        fd_in, in_path = tempfile.mkstemp(suffix=".mp4")
        os.close(fd_in)
        with requests.get(video_url, stream=True, timeout=120) as r:
            r.raise_for_status()
            with open(in_path, "wb") as f:
                for chunk in r.iter_content(chunk_size=1 << 16):
                    f.write(chunk)

        fd_out, out_path = tempfile.mkstemp(suffix=".mp4")
        os.close(fd_out)

        font = FONT_PATH.replace("\\", "/")
        drawtext = (
            f"drawtext=fontfile='{font}':text='{watermark_text}'"
            ":fontcolor=white@0.9:fontsize=h/30"
            ":box=1:boxcolor=black@0.45:boxborderw=6"
            ":borderw=1:bordercolor=black@0.8"
            ":x=w-tw-(w*0.04):y=h-th-(h*0.04)"
        )

        cmd = [
            ffmpeg_exe, "-y", "-i", in_path,
            "-vf", drawtext,
            "-codec:a", "copy",
            out_path,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if result.returncode != 0:
            print("WATERMARK FFMPEG ERROR:", (result.stderr or "")[-500:])
            return video_url

        new_url = fal_client.upload_file(out_path)
        return new_url or video_url

    except Exception as e:
        print("WATERMARK ERROR:", str(e))
        return video_url
    finally:
        for p in (in_path, out_path):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass


def add_watermark_to_image(image_url, watermark_text="Made with Afrigen.com.ng"):
    """Burn a subtle branding watermark badge on images generated by free tier users.

    Best-effort: returns the original `image_url` on any error so a watermark
    never costs the user their image.
    """
    if not image_url:
        return image_url

    try:
        from PIL import Image, ImageDraw, ImageFont
        from io import BytesIO

        # Download source image
        resp = requests.get(image_url, timeout=30)
        resp.raise_for_status()
        img = Image.open(BytesIO(resp.content)).convert("RGBA")
        width, height = img.size

        # Create transparent overlay for watermark badge
        overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)

        # Dynamic font sizing relative to image height
        font_size = max(14, int(height / 35))
        try:
            if os.path.exists(FONT_PATH):
                font = ImageFont.truetype(FONT_PATH, font_size)
            else:
                font = ImageFont.load_default()
        except Exception:
            font = ImageFont.load_default()

        # Measure text box
        bbox = draw.textbbox((0, 0), watermark_text, font=font)
        text_w = bbox[2] - bbox[0]
        text_h = bbox[3] - bbox[1]

        # Padding and position (bottom right)
        pad_x = 10
        pad_y = 6
        margin_x = int(width * 0.04)
        margin_y = int(height * 0.04)

        box_w = text_w + (pad_x * 2)
        box_h = text_h + (pad_y * 2)

        x1 = width - box_w - margin_x
        y1 = height - box_h - margin_y
        x2 = x1 + box_w
        y2 = y1 + box_h

        # Draw semi-transparent background badge and outline
        draw.rounded_rectangle([x1, y1, x2, y2], radius=4, fill=(0, 0, 0, 120), outline=(0, 0, 0, 180))

        # Draw text inside badge
        draw.text((x1 + pad_x, y1 + pad_y), watermark_text, fill=(255, 255, 255, 230), font=font)

        # Composite overlay with original image
        watermarked = Image.alpha_composite(img, overlay).convert("RGB")

        # Save to buffer
        out_buf = BytesIO()
        watermarked.save(out_buf, format="PNG", quality=95)
        out_bytes = out_buf.getvalue()

        # Persist the watermarked image in the application's Supabase Storage bucket.
        try:
            from services.media_storage import upload_media_bytes_to_supabase
            new_url = upload_media_bytes_to_supabase(out_bytes, "image/png", "png")
            if new_url and new_url.startswith("https://"):
                return new_url
        except Exception as exc:
            print(f"Supabase Storage watermark upload failed: {exc}")

        return image_url
    except Exception as exc:
        print("IMAGE WATERMARK ERROR:", str(exc))
        return image_url


def merge_audio_into_video(video_url, audio_url):
    """Bake an audio track into a video via fal's hosted ffmpeg endpoint.

    Returns the merged video's CDN URL, or None on failure (caller falls back
    to the original silent video).
    """
    try:
        result = fal_client.subscribe(
            "fal-ai/ffmpeg-api/merge-audio-video",
            arguments={
                "video_url": video_url,
                "audio_url": audio_url,
            }
        )
        return result.get("video", {}).get("url")
    except Exception as e:
        print(f"MERGE ERROR: {e}")
        return None


def generate_image(prompt, style="realistic", aspect_ratio="1:1", provider="cloudflare", allow_fal=False, watermark=False):
    if provider == "fal" and not allow_fal:
        return {"success": False, "error": "FAL image generation is a Pro feature."}
    if provider == "cloudflare":
        from services.cloudflare_ai import generate_cloudflare_image
        res = dict(generate_cloudflare_image(prompt, aspect_ratio))
        if watermark and res.get("success") and res.get("image_url"):
            watermarked = add_watermark_to_image(res["image_url"])
            if watermarked:
                res["image_url"] = watermarked
        return res
    if provider == "huggingface":
        res = dict(_generate_image_huggingface(prompt, aspect_ratio))
        if watermark and res.get("success") and res.get("image_url"):
            watermarked = add_watermark_to_image(res["image_url"])
            if watermarked:
                res["image_url"] = watermarked
        return res

    model = IMAGE_MODEL_REGISTRY.get(style, IMAGE_MODEL_REGISTRY["realistic"])

    api_key = os.environ.get('FAL_KEY_ID')
    if not api_key:
        api_key = os.environ.get('FAL_API_KEY') or os.environ.get('FAL_KEY')

    if not api_key:
        print("ERROR: FAL_KEY_ID environment variable not set")
        return {
            "success": False,
            "error": customer_error("image")
        }

    size_map = {
        "1:1": "square_hd",
        "16:9": "landscape_4_3",
        "9:16": "portrait_4_3"
    }
    image_size = size_map.get(aspect_ratio, "square_hd")
    url = f"https://fal.run/{model}"
    headers = {
        "Authorization": f"Key {api_key}",
        "Content-Type": "application/json"
    }
    payload = {
        "prompt": prompt,
        "image_size": image_size,
        "num_images": 1
    }
    if "schnell" in model:
        payload["num_inference_steps"] = 4
    else:
        payload["num_inference_steps"] = 28
        payload["guidance_scale"] = 7.5

    last_error = None

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            print(f"Image attempt {attempt}/{MAX_RETRIES} - sending request to {url}")
            response = requests.post(url, json=payload, headers=headers)
            print(f"Response status: {response.status_code}")

            if response.status_code == 401:
                return {"success": False, "error": customer_error("image")}

            elif response.status_code == 403:
                return {"success": False, "error": customer_error("image")}

            response.raise_for_status()
            result = response.json()
            print("API Response:", result)

            image_url = None
            if result.get('images'):
                image_url = result['images'][0].get('url')
            elif result.get('image', {}).get('url'):
                image_url = result['image']['url']

            if not image_url:
                raise Exception(f"No image URL in response: {result}")

            print(f"Image generated successfully on attempt {attempt}")
            if watermark and image_url:
                watermarked = add_watermark_to_image(image_url)
                if watermarked:
                    image_url = watermarked
            return {"success": True, "image_url": image_url}

        except requests.exceptions.RequestException as e:
            last_error = str(e)
            print(f"Image generation HTTP error on attempt {attempt}: {redact_secrets(last_error)}")
            if attempt < MAX_RETRIES:
                print(f"Retrying in {RETRY_DELAY} seconds...")
                time.sleep(RETRY_DELAY)

        except Exception as e:
            last_error = str(e)
            print(f"Image generation error on attempt {attempt}: {redact_secrets(last_error)}")
            if attempt < MAX_RETRIES:
                print(f"Retrying in {RETRY_DELAY} seconds...")
                time.sleep(RETRY_DELAY)

    return {"success": False, "error": customer_error("image")}


def _generate_image_huggingface(prompt, aspect_ratio):
    """Generate a free-tier image through Hugging Face Inference Providers with 3-account fallback."""
    from services.hf_fallback import execute_hf_with_fallback, get_all_hf_tokens

    tokens = get_all_hf_tokens()
    if not tokens:
        return {
            "success": False,
            "error": customer_error("image"),
        }

    model = os.environ.get("HF_IMAGE_MODEL", "black-forest-labs/FLUX.1-schnell")
    provider = os.environ.get("HF_IMAGE_PROVIDER", "auto")
    dimensions = {
        "1:1": (1024, 1024),
        "16:9": (1344, 768),
        "9:16": (768, 1344),
    }
    width, height = dimensions.get(aspect_ratio, dimensions["1:1"])

    def _attempt_with_token(token, acc):
        account_name = acc.get("name", "Account")
        masked = acc.get("masked_token", "token")
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                print(f"Hugging Face image ({account_name} - {masked}) attempt {attempt}/{MAX_RETRIES} - model: {model}")
                client_args = {"model": model, "token": token, "timeout": 180}
                if provider and provider != "auto":
                    client_args["provider"] = provider
                image = InferenceClient(**client_args).text_to_image(
                    prompt,
                    width=width,
                    height=height,
                    num_inference_steps=4,
                )
                from io import BytesIO
                image_buffer = BytesIO()
                image.save(image_buffer, format="PNG")
                image_bytes = image_buffer.getvalue()
                from services.media_storage import upload_media_bytes_to_supabase
                image_url = upload_media_bytes_to_supabase(image_bytes, "image/png", "png")
                if not image_url:
                    raise RuntimeError("Supabase Storage did not return a public image URL.")
                return {
                    "success": True,
                    "image_url": image_url,
                    "account_used": account_name,
                }
            except Exception as error:
                last_error = str(error)
                print(f"Image generation error on {account_name} attempt {attempt}: {redact_secrets(last_error)}")
                error_text = last_error.lower()

                # If auth error or rate limit, fail immediately to trigger next fallback account
                if any(err_signal in error_text for err_signal in ["401", "403", "429", "unauthorized", "invalid token", "rate limit"]):
                    raise RuntimeError(f"{account_name} ({masked}) error: {last_error}")

                if attempt < MAX_RETRIES:
                    print(f"Retrying on {account_name} in {RETRY_DELAY} seconds...")
                    time.sleep(RETRY_DELAY)
                else:
                    raise

    try:
        res = execute_hf_with_fallback(_attempt_with_token, operation_name=f"Hugging Face image generation ({model})")
        if isinstance(res, dict) and res.get("success"):
            return res
        return {"success": False, "error": customer_error("image")}
    except Exception as exc:
        error_text = str(exc).lower()
        if "402" in error_text or "payment required" in error_text or "pre-paid credits" in error_text:
            print("Hugging Face Inference Provider credits exhausted; free image generation is unavailable. Fal fallback is disabled for free users.")
        else:
            print(f"All Hugging Face accounts failed: {redact_secrets(str(exc))}")
        return {"success": False, "error": customer_error("image")}
