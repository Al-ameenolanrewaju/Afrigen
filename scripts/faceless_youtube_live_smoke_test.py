"""Live provider smoke test for Faceless YouTube Studio.

This test creates three Cloudflare scene images, an Edge TTS voiceover, a local
MP4, uploads it to Supabase Storage, verifies public retrieval, then attempts
to delete every temporary Storage object. It never calls FAL or YouTube.
"""
import os
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

import requests
from PIL import Image

from services.cloudflare_ai import generate_cloudflare_image
from services.media_storage import (
    delete_supabase_media_object,
    upload_media_bytes_to_supabase,
)
from services.youtube_automation import (
    generate_short_voiceover,
    render_short_video,
)

PROMPTS = [
    "Cinematic vertical 9:16 establishing shot of a peaceful African coastal city at sunrise, photorealistic, no text.",
    "Cinematic vertical 9:16 close-up of a creative filmmaker editing a video in a modern African studio, photorealistic, no text.",
    "Cinematic vertical 9:16 hopeful wide shot of a modern African city skyline at golden hour, photorealistic, no text.",
]
NARRATION = (
    "Creativity grows when powerful tools become accessible. "
    "Tell your story, shape your vision, and bring your ideas to life."
)


def require_env():
    names = [
        "SUPABASE_URL",
        "SUPABASE_SERVICE_ROLE_KEY",
        "CLOUDFLARE_ACCOUNT_ID",
        "CLOUDFLARE_API_TOKEN",
    ]
    missing = [name for name in names if not os.environ.get(name, "").strip()]
    if missing:
        raise RuntimeError("Missing required GitHub Actions secrets: " + ", ".join(missing))


def main():
    require_env()
    generated_urls = []
    local_files = []
    voice_path = None
    video_path = None
    uploaded_video_url = None
    checks = []

    try:
        for index, prompt in enumerate(PROMPTS, start=1):
            result = generate_cloudflare_image(prompt=prompt, aspect_ratio="9:16")
            if not result.get("success") or not result.get("image_url"):
                raise RuntimeError(f"Cloudflare scene {index} failed: {result.get('error', 'no image URL')}")
            image_url = result["image_url"]
            generated_urls.append(image_url)

            response = requests.get(image_url, timeout=45)
            response.raise_for_status()
            from io import BytesIO
            with Image.open(BytesIO(response.content)) as image:
                image.verify()
            suffix = ".jpg" if response.headers.get("Content-Type", "").lower().startswith("image/jpeg") else ".png"
            handle, path = tempfile.mkstemp(suffix=suffix)
            os.close(handle)
            Path(path).write_bytes(response.content)
            local_files.append(path)
        checks.append("Cloudflare Workers AI: 3 generated and retrievable scene images")

        voice_path = generate_short_voiceover(NARRATION)
        if not os.path.isfile(voice_path) or os.path.getsize(voice_path) <= 1000:
            raise RuntimeError("TTS returned an empty or undersized audio file.")
        checks.append("Edge TTS voiceover: generated audio file")

        video_path = render_short_video(local_files, voice_path)
        if not os.path.isfile(video_path) or os.path.getsize(video_path) <= 1000:
            raise RuntimeError("FFmpeg returned an empty or undersized MP4.")
        with open(video_path, "rb") as stream:
            if b"ftyp" not in stream.read(32):
                raise RuntimeError("Rendered output does not have an MP4 file signature.")

        import subprocess
        probe = subprocess.run(
            [__import__("imageio_ffmpeg").get_ffmpeg_exe(), "-i", video_path],
            capture_output=True, text=True, timeout=30,
        )
        media_info = probe.stderr
        if "Video:" not in media_info or "Audio:" not in media_info:
            raise RuntimeError("Rendered MP4 is missing its video or narration audio stream.")
        if "480x854" not in media_info:
            raise RuntimeError("Rendered MP4 is not the expected 480x854 vertical format.")
        if "15 fps" not in media_info and "15 tbr" not in media_info:
            raise RuntimeError("Rendered MP4 does not report the expected 15 FPS frame rate.")
        checks.append("FFmpeg: MP4 verified with 480x854 vertical video, 15 FPS and audio stream")

        with open(video_path, "rb") as stream:
            uploaded_video_url = upload_media_bytes_to_supabase(
                stream, content_type="video/mp4", extension="mp4"
            )
        playback = requests.get(uploaded_video_url, timeout=60, stream=True)
        playback.raise_for_status()
        content_type = playback.headers.get("Content-Type", "").lower()
        first_bytes = next(playback.iter_content(chunk_size=64), b"")
        playback.close()
        if "video/mp4" not in content_type or b"ftyp" not in first_bytes:
            raise RuntimeError(
                f"Supabase playback verification failed (Content-Type: {content_type or 'missing'})."
            )
        checks.append("Supabase Storage: MP4 uploaded and public playback URL verified")

        print("LIVE_PROVIDER_TEST=PASS")
        for check in checks:
            print(f"PASS: {check}")
    finally:
        for path in [voice_path, video_path, *local_files]:
            if path and os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    print("WARNING: temporary local file cleanup failed")
        for url in [uploaded_video_url, *generated_urls]:
            if url and not delete_supabase_media_object(url):
                print("WARNING: temporary Supabase object cleanup was not confirmed")


if __name__ == "__main__":
    main()
