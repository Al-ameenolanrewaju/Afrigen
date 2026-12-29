import os
import asyncio
import tempfile
import requests

# Nigerian English neural voice via Microsoft Edge TTS (free, no API key).
# Options: "en-NG-AbeoNeural" (male) or "en-NG-EzinneNeural" (female).
VOICEOVER_VOICE = os.environ.get("VOICEOVER_VOICE", "en-NG-AbeoNeural")


def _fallback_google_tts(text, out_path):
    """Zero-cost fallback TTS using Google Translate TTS."""
    import re
    import urllib.parse
    sentences = re.split(r'([.?!,;:\n]+)', text)
    chunks = []
    current = ""
    for part in sentences:
        if len(current) + len(part) < 140:
            current += part
        else:
            if current.strip():
                chunks.append(current.strip())
            current = part
    if current.strip():
        chunks.append(current.strip())

    audio_bytes = bytearray()
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    for chunk in chunks:
        if not chunk.strip():
            continue
        url = f"https://translate.google.com/translate_tts?ie=UTF-8&q={urllib.parse.quote(chunk)}&tl=en&client=tw-ob"
        try:
            resp = requests.get(url, headers=headers, timeout=10)
            if resp.status_code == 200 and resp.content:
                audio_bytes.extend(resp.content)
        except Exception:
            pass
    if len(audio_bytes) > 500:
        with open(out_path, "wb") as f:
            f.write(audio_bytes)
        return True
    return False


def generate_speech_audio(script, voice=VOICEOVER_VOICE):
    """Synthesize speech with a selected Nigerian English neural voice and upload it."""
    tmp_path = os.path.join(tempfile.gettempdir(), f"speech_{os.urandom(8).hex()}.mp3")
    try:
        import edge_tts
        import fal_client

        async def _synthesize():
            communicate = edge_tts.Communicate(script, voice)
            await communicate.save(tmp_path)

        try:
            asyncio.run(_synthesize())
        except Exception as e:
            print(f"Edge TTS error in generate_speech_audio ({e}), falling back to Google TTS...")
            _fallback_google_tts(script, tmp_path)

        audio_url = fal_client.upload_file(tmp_path)
        if not audio_url:
            raise RuntimeError("No audio URL returned from upload")
        return audio_url
    except Exception as exc:
        print(f"Speech synthesis error: {exc}")
        return None
    finally:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass


def generate_voiceover(script):
    """Synthesize a Nigerian-voice narration and return a public audio URL.

    Renders an MP3 locally with edge-tts (free Microsoft neural voices), then
    uploads it to fal storage so the ffmpeg merge step can fetch it by URL.
    Returns None on failure, in which case the caller keeps the silent video.
    """
    print("generate_voiceover called!")
    tmp_path = os.path.join(tempfile.gettempdir(), f"vo_{os.urandom(8).hex()}.mp3")
    try:
        import edge_tts
        import fal_client

        async def _synthesize():
            communicate = edge_tts.Communicate(script, VOICEOVER_VOICE)
            await communicate.save(tmp_path)

        asyncio.run(_synthesize())

        # The merge endpoint needs a publicly fetchable URL; fal storage gives a
        # CDN link without relying on the app's ephemeral local disk.
        audio_url = fal_client.upload_file(tmp_path)
        if not audio_url:
            raise Exception("No audio URL returned from upload")

        print(f"Voiceover generated: {audio_url}")
        return audio_url

    except Exception as e:
        print(f"TTS error: {e}")
        return None
    finally:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass


def transcribe_voice_note(audio_file_path):
    """Transcribe a voice note into text using Groq's high-speed Whisper model.

    Handles accents, dialects (including Pidgin and African English), and background noise.
    """
    import os
    from groq import Groq

    api_key = os.environ.get("GROQ_API_KEY")
    if not api_key:
        raise ValueError("GROQ_API_KEY is not configured.")

    client = Groq(api_key=api_key)
    with open(audio_file_path, "rb") as audio_file:
        transcription = client.audio.transcriptions.create(
            file=(os.path.basename(audio_file_path), audio_file),
            model="whisper-large-v3",
            response_format="text"
        )
    return str(transcription).strip()


def extract_explicit_voiceover_text(prompt):
    """Return user-authored spoken text when explicitly labelled in a prompt."""
    import re

    source = (prompt or "").strip()
    if not source:
        return None
    match = re.search(
        r"""\b(?:voice[- ]?over|narration|spoken words|say)\s*[:=]\s*(["'])(.+?)\1""",
        source,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not match:
        return None
    script = match.group(2).strip()
    return script or None


def generate_video_script(prompt, style="cinematic", visual_prompt=None):
    """Create narration that follows the visual sequence described for a video.

    The refined prompt is the visual source of truth; the original prompt supplies
    the user's intent. The script must describe visible actions in order rather
    than adding generic narration unrelated to the generated clip.
    """
    from services.provider_manager import provider_manager

    visual_direction = (visual_prompt or prompt or "").strip()
    creative_brief = (prompt or "").strip()

    response = provider_manager.generate_text(
        task_type="Audio Script",
        messages=[
            {
                "role": "system",
                "content": """You are a scene-aware video narrator and script editor.
Write narration for the exact video described in the visual direction.

Rules:
- Follow the visual sequence from beginning to end, in the same order.
- Describe the subject, visible action, setting, and meaningful visual changes actually specified.
- Give each distinct visual beat its own short narration phrase, with natural transitions.
- Never narrate an action before it appears, refer to a scene that is not described, or invent people, places, objects, facts, or outcomes.
- Do not write generic inspirational, promotional, cultural, or introductory filler.
- Keep the narration concise enough for a short generated clip; prefer clear spoken language and natural pauses.
- The user's creative brief gives intent, but the visual direction is the source of truth for what appears on screen.
Return only the narration text. Do not include scene labels, timestamps, notes, or quotation marks."""
            },
            {
                "role": "user",
                "content": (
                    f"User's original idea: {creative_brief}\n\n"
                    f"Exact visual direction used to generate the video: {visual_direction}\n\n"
                    f"Write narration that tracks those visuals in order."
                )
            }
        ],
        max_tokens=120
    )

    return (response or "").strip()
