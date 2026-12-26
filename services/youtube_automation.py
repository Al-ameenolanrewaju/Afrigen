"""Zero-Cost YouTube Shorts Automation Engine for Afrigen.

Fully autonomous video creation and publishing pipeline:
1. Script & Narrative Generation (Viral African stories & Afrigen awareness)
2. Free Photorealistic Scene Visuals (Cloudflare Workers AI FLUX.1 with 3-Account Failover)
3. Free High-Fidelity Voiceover (Microsoft Edge TTS Neural Voices)
4. Local Low-Memory Video Assembly (480x854, 15 FPS, one encode per scene)
5. Automated YouTube Data API v3 Upload (Zero API cost)
"""

import os
import json
import random
import tempfile
import asyncio
import subprocess
import requests
import logging
import threading
from typing import Dict, Any, List, Optional
from datetime import datetime, timezone

logger = logging.getLogger(__name__)
_YOUTUBE_AUTOMATION_LOCK = threading.Lock()

# ---------------------------------------------------------------------------
# Viral Story Catalog Designed for Afrigen Brand Awareness
# ---------------------------------------------------------------------------
VIRAL_AFRIGEN_STORIES = [
    {
        "id": "mansa_musa",
        "topic": "The Richest Man in Human History",
        "title": "The Richest Man to Ever Live Was African 👑 #Shorts #Afrigen",
        "hook": "You think Elon Musk or Jeff Bezos are rich? History's wealthiest human made them look like amateurs.",
        "narration": (
            "You think Elon Musk or Jeff Bezos are rich? History's wealthiest human made them look like amateurs. "
            "In 1324, Emperor Mansa Musa of Mali traveled across the Sahara with sixty thousand men and literal caravans of pure gold. "
            "He gave away so much gold in Cairo that he collapsed the regional gold market for over a decade. "
            "His empire controlled over half of the entire Old World's gold and salt supply. "
            "This video was generated 100% with AI on Afrigen. Bring your own African stories to life for free at afrigen.com.ng."
        ),
        "visual_prompts": [
            "Hyperrealistic portrait of Emperor Mansa Musa in opulent 14th century gold-threaded robes, wearing majestic crown, holding golden scepter, golden hour lighting, cinematic 35mm photography, vertical 9:16 framing",
            "Massive royal royal caravan of 60000 soldiers and camels carrying gleaming chests of gold crossing the golden Sahara desert dunes at sunset, epic scale, cinematic depth of field, vertical 9:16",
            "Mansa Musa distributing glowing gold coins to crowds in ancient grand Cairo market, opulent sandstone architecture, volumetric light rays, vertical 9:16",
            "Futuristic modern African storyteller looking at glowing holographic film screens, ultra-modern studio background, warm cinematic amber glow, high-end 8k render, vertical 9:16"
        ],
        "tags": ["Shorts", "Afrigen", "AfricanHistory", "MansaMusa", "RichHistory", "AIArt", "AIAnimation"],
        "description": (
            "The untold story of Mansa Musa — the wealthiest human in history.\n\n"
            "✨ Produced entirely with Afrigen Creative Intelligence.\n"
            "🚀 Create your own AI videos, images, and cinema stories for free: https://www.afrigen.com.ng\n\n"
            "#Shorts #Afrigen #MansaMusa #AfricanHistory #AIArt #Storytelling"
        )
    },
    {
        "id": "queen_amina",
        "topic": "The Warrior Queen Who Built Fortress Cities",
        "title": "The 16th-Century Warrior Queen of Zaria ⚔️ #Shorts #Afrigen",
        "hook": "Before modern military tacticians, a 16th-century African queen dominated thirty-four years of battlefield warfare.",
        "narration": (
            "Before modern military tacticians, a 16th-century African queen dominated thirty-four years of battlefield warfare without a single defeat. "
            "Queen Amina of Zazzau led twenty thousand cavalrymen into combat, expanding her kingdom across West Africa. "
            "She personally engineered massive earthen defensive walls that still stand today in modern Nigeria. "
            "Her bravery inspired generations of warriors across the continent. "
            "Directed and rendered with Afrigen AI. Create stunning African cinema and visuals at afrigen.com.ng."
        ),
        "visual_prompts": [
            "Fierce and regal portrait of Queen Amina of Zaria in leather battle armor and royal headwrap, holding steel battle spear, intense gaze, cinematic dramatic rim lighting, vertical 9:16",
            "Queen Amina leading a massive Hausa cavalry charge on horseback across the savanna plains, dust rising, dramatic motion blur, 8k cinematic shot, vertical 9:16",
            "Ancient monumental earthen mud ramparts and fortified watchtowers of ancient Zaria glowing under a starry night sky with torches, vertical 9:16",
            "Cinematic film director chair looking at an interactive AI visual monitor showcasing Queen Amina, modern dark studio aesthetic, vertical 9:16"
        ],
        "tags": ["Shorts", "Afrigen", "QueenAmina", "AfricanWarriors", "NigeriaHistory", "WomenInHistory", "AIArt"],
        "description": (
            "Meet Queen Amina of Zazzau — the warrior queen who built legendary fortress cities.\n\n"
            "🎬 Directed and generated with Afrigen Creative Intelligence.\n"
            "👉 Try Afrigen for free: https://www.afrigen.com.ng\n\n"
            "#Shorts #Afrigen #QueenAmina #AfricanHistory #WomenWarriors"
        )
    },
    {
        "id": "lagos_2050",
        "topic": "Lagos in the Year 2050 — Cyberpunk Megacity",
        "title": "What Will Lagos Look Like in 2050? 🏙️⚡ #Shorts #Afrigen",
        "hook": "By 2050, Lagos will be the world's most populous megacity. Here is what it will look like.",
        "narration": (
            "By 2050, Lagos is projected to become the world's most populous megacity with over thirty million residents. "
            "Imagine high-speed maglev transit gliding over Lekki Lagoon, while solar-glass skyscrapers tower into the Atlantic clouds. "
            "Afrobeats and holographic fashion bazaars illuminate the bustling night markets from Marina to Ikeja. "
            "African innovation is accelerating at lightspeed. "
            "This entire cinematic vision was designed using Afrigen AI. Build your own future stories at afrigen.com.ng."
        ),
        "visual_prompts": [
            "Hyperfuturistic Lagos Nigeria in 2050, sleek solar-glass skyscrapers towering over Lekki lagoon, glowing neon bridges, flying sky-transit, vertical 9:16",
            "Futuristic young Nigerian woman in glowing holographic Ankara streetwear walking through a cyberpunk night market in Marina Lagos, neon reflections, vertical 9:16",
            "High-speed solar maglev train speeding across modern architectural suspension bridge over ocean waters at sunset, vertical 9:16",
            "Creative tech designer wearing smart AR glasses visualizing African megacities, sleek amber glow, vertical 9:16"
        ],
        "tags": ["Shorts", "Afrigen", "Lagos2050", "Afrofuturism", "Cyberpunk", "FutureAfrica", "AIAnimation"],
        "description": (
            "A cinematic glimpse into Lagos, Nigeria in the year 2050.\n\n"
            "⚡ Visualized and rendered with Afrigen Creative Intelligence.\n"
            "🔥 Start creating AI videos & images: https://www.afrigen.com.ng\n\n"
            "#Shorts #Afrigen #Lagos2050 #Afrofuturism #TechInAfrica"
        )
    },
    {
        "id": "benin_bronzes",
        "topic": "The Lost Mathematical City of Benin",
        "title": "The African City Built on Fractal Mathematics 📐🏛️ #Shorts #Afrigen",
        "hook": "Did you know that in the 13th century, an African empire built city walls four times longer than the Great Wall of China?",
        "narration": (
            "In the 13th century, the Kingdom of Benin engineered earthworks four times longer than the Great Wall of China. "
            "Guinness World Records called it the largest earthworks ever constructed prior to the mechanical era. "
            "The city was designed with mathematical fractal precision and lit by streetlights centuries before European cities. "
            "Ancient African engineering was centuries ahead of its time. "
            "Discover and direct the greatest stories of our heritage with Afrigen AI at afrigen.com.ng."
        ),
        "visual_prompts": [
            "Ancient Kingdom of Benin royal palace with towering wooden turrets, bronze relief plaques on pillars, royal courtiers in coral beads, volumetric lighting, vertical 9:16",
            "Aerial cinematic panoramic view of the ancient Great Walls of Benin stretching infinitely across green rain forests, ancient earthwork architecture, vertical 9:16",
            "Intricate glowing ancient Benin bronze sculptured mask with master craftsmanship and coral bead crown, museum dramatic spotlight, vertical 9:16",
            "African digital creator editing high-definition historical documentary on a laptop in modern studio, warm ambient light, vertical 9:16"
        ],
        "tags": ["Shorts", "Afrigen", "BeninEmpire", "AfricanHistory", "AncientEngineering", "AIArt"],
        "description": (
            "The forgotten mathematical architecture of the ancient Benin Kingdom.\n\n"
            "🏛️ Produced with Afrigen Creative Intelligence.\n"
            "✨ Generate your own African cinematic media: https://www.afrigen.com.ng\n\n"
            "#Shorts #Afrigen #BeninKingdom #HistoryFacts #AfricanExcellence"
        )
    }
]


# Additional evergreen African stories, technology, culture and future-facing ideas.
EXTRA_SHORT_TOPICS = [
    ("great_zimbabwe", "Great Zimbabwe: The Stone City That Defied Time", "How did builders create a vast stone city without mortar?"),
    ("timbuktu", "Timbuktu: The Library City of the Sahara", "A desert city became one of the world's great centres of learning."),
    ("yoruba_cosmology", "The Yoruba Universe: A World of Orishas and Meaning", "Explore the layered universe in Yoruba traditional thought."),
    ("nok_culture", "The Nok Civilization: Africa's Ancient Terracotta Mystery", "Centuries-old terracotta art reveals a remarkable early culture."),
    ("swahili_trade", "The Swahili Coast: Africa's Ocean Trading Cities", "How coastal cities connected Africa with the wider world."),
    ("benin_bronze", "The Benin Bronzes: Masterpieces of Lost-Wax Casting", "The extraordinary craft behind the famous royal artworks."),
    ("kente", "Kente: The Meaning Woven Into Every Pattern", "The colours and patterns of Ghana's iconic woven cloth."),
    ("adinkra", "Adinkra Symbols: A Visual Language of Wisdom", "Symbols that carry proverbs, values and ideas."),
    ("african_drum", "How African Rhythms Travelled Around the World", "Trace the influence of African rhythm across global music."),
    ("mali_empire", "The Mali Empire: A West African Superpower", "A powerful empire shaped trade, scholarship and culture."),
    ("sankore", "Sankore University: The Scholars of Timbuktu", "Meet the scholars and manuscripts of a historic learning centre."),
    ("osun_osogbo", "Osun-Osogbo: The Sacred Forest of Yoruba Heritage", "A living cultural landscape recognised around the world."),
    ("alagomeji", "The Ancient Walls of Kano: A City Within Defences", "The story of the historic walls that once surrounded Kano."),
    ("lake_chad", "Lake Chad: The Changing Lifeline of the Sahel", "Why this lake matters to millions across the region."),
    ("afrobeats", "Afrobeats: From Lagos Streets to Global Stages", "How a sound from West Africa reached audiences worldwide."),
    ("nollywood", "Nollywood: How Nigeria Built a Film Powerhouse", "The creative system behind one of the world's largest film industries."),
    ("mobile_money", "How Mobile Money Changed African Commerce", "Digital payments reshaped everyday business across the continent."),
    ("solar_africa", "Solar Power: The Opportunity Across Africa", "Why distributed solar could transform energy access."),
    ("african_startups", "African Startups Solving Local Problems", "Innovators building practical products for African markets."),
    ("lagos_transport", "The Future of Transport in Lagos", "Imagine cleaner, faster ways to move through a megacity."),
    ("african_architecture", "African Architecture That Inspires the Future", "From earthen design to modern sustainable buildings."),
    ("sahel_great_green_wall", "The Great Green Wall: A Continental Restoration Project", "The ambitious effort to restore land across the Sahel."),
    ("ethiopian_coffee", "Coffee's Ethiopian Roots", "The story of coffee's origins and its journey around the world."),
    ("swahili_language", "Swahili: A Language Connecting East Africa", "How a coastal language became a bridge across borders."),
]

def get_story_catalog() -> List[Dict[str, Any]]:
    """Return the built-in stories plus additional structured topics."""
    stories = list(VIRAL_AFRIGEN_STORIES)
    for topic_id, title, hook in EXTRA_SHORT_TOPICS:
        stories.append({
            "id": topic_id,
            "topic": title,
            "title": f"{title} | African Stories #Shorts #Afrigen",
            "hook": hook,
            "narration": (
                f"{hook} This story is part of Africa's rich history, culture and innovation. "
                "There is much more to discover when we look beyond the headlines. "
                "Explore and create cinematic African stories with Afrigen at afrigen.com.ng."
            ),
            "visual_prompts": [
                f"Cinematic documentary establishing shot illustrating {title}, historically respectful, photorealistic, vertical 9:16",
                f"Detailed cinematic scene showing the central subject of {title}, rich natural textures, dramatic lighting, vertical 9:16",
                f"Wide cinematic environment connected to {title}, authentic African setting, atmospheric light, vertical 9:16",
                "Modern African creative studio with a filmmaker reviewing a cinematic documentary on a large screen, vertical 9:16",
            ],
            "tags": ["Shorts", "Afrigen", "Africa", "AfricanStories", "Culture", "History"],
            "description": f"{title}\n\nCreated with Afrigen AI. Explore more at https://afrigen.com.ng",
        })
    return stories


def get_available_topics() -> List[Dict[str, Any]]:
    """Return the complete catalog of available Shorts topics."""
    return [
        {"id": s["id"], "topic": s["topic"], "title": s["title"]}
        for s in get_story_catalog()
    ]


# ---------------------------------------------------------------------------
# Zero-Cost Voiceover Synthesis (Edge TTS + Google TTS Fallback)
# ---------------------------------------------------------------------------
async def _synthesize_edge_tts(script: str, voice: str, out_path: str):
    import edge_tts
    communicate = edge_tts.Communicate(script, voice)
    await communicate.save(out_path)


def _synthesize_fallback_tts(text: str, out_path: str) -> bool:
    """Zero-cost fallback speech synthesis via Google TTS when Edge TTS encounters 403 or network errors."""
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
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }
    for chunk in chunks:
        if not chunk.strip():
            continue
        encoded_q = urllib.parse.quote(chunk)
        url = f"https://translate.google.com/translate_tts?ie=UTF-8&q={encoded_q}&tl=en&client=tw-ob"
        try:
            resp = requests.get(url, headers=headers, timeout=12)
            if resp.status_code == 200 and resp.content:
                audio_bytes.extend(resp.content)
        except Exception as e:
            logger.warning(f"[TTS Fallback] Chunk synthesis warning: {e}")

    if len(audio_bytes) > 1000:
        with open(out_path, "wb") as f:
            f.write(audio_bytes)
        return True
    return False


def generate_short_voiceover(script: str, voice: str = "en-NG-AbeoNeural") -> str:
    """Synthesize voiceover using Microsoft Edge TTS with automatic Google TTS fallback (100% free)."""
    fd, tmp_audio = tempfile.mkstemp(suffix=".mp3")
    os.close(fd)
    try:
        try:
            asyncio.run(_synthesize_edge_tts(script, voice, tmp_audio))
            if os.path.exists(tmp_audio) and os.path.getsize(tmp_audio) > 1000:
                return tmp_audio
        except Exception as edge_err:
            logger.warning(f"[Voiceover] Edge TTS error ({edge_err}), engaging zero-cost Google TTS fallback...")
            if _synthesize_fallback_tts(script, tmp_audio):
                if os.path.exists(tmp_audio) and os.path.getsize(tmp_audio) > 1000:
                    logger.info("[Voiceover] Fallback TTS successfully generated audio.")
                    return tmp_audio
            raise RuntimeError(f"Edge TTS ({edge_err}) and fallback synthesis failed.")

        raise RuntimeError("Generated audio file is empty")
    except Exception as exc:
        if os.path.exists(tmp_audio):
            try:
                os.remove(tmp_audio)
            except Exception:
                pass
        raise RuntimeError(f"Voiceover synthesis error: {exc}")


def generate_long_voiceover(script: str, voice: str = "en-NG-AbeoNeural") -> str:
    """Synthesize long narration in bounded chunks and join them into one MP3."""
    import re
    import imageio_ffmpeg

    sentences = re.split(r"(?<=[.!?])\s+", str(script or "").strip())
    chunks, current = [], ""
    for sentence in sentences:
        if len(current) + len(sentence) + 1 > 3000 and current:
            chunks.append(current.strip())
            current = sentence
        else:
            current = (current + " " + sentence).strip()
    if current:
        chunks.append(current.strip())
    if not chunks:
        raise ValueError("Long-form narration is empty.")

    audio_parts = []
    output_path = None
    list_path = None
    try:
        for chunk in chunks:
            audio_parts.append(generate_short_voiceover(chunk, voice=voice))
        fd, output_path = tempfile.mkstemp(suffix="_long_voiceover.m4a")
        os.close(fd)
        fd, list_path = tempfile.mkstemp(suffix="_audio_concat.txt")
        os.close(fd)
        with open(list_path, "w", encoding="utf-8") as stream:
            for part in audio_parts:
                safe = os.path.abspath(part).replace(os.sep, "/").replace("'", "'\\''")
                stream.write(f"file '{safe}'\n")
        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        result = subprocess.run(
            [ffmpeg, "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
             "-i", list_path, "-c:a", "aac", "-b:a", "96k", output_path],
            capture_output=True, text=True, timeout=600,
        )
        if result.returncode != 0 or not os.path.isfile(output_path) or os.path.getsize(output_path) <= 1000:
            raise RuntimeError(f"Long narration audio assembly failed: {(result.stderr or '')[:400]}")
        return output_path
    except Exception:
        if output_path and os.path.exists(output_path):
            os.remove(output_path)
        raise
    finally:
        for part in audio_parts:
            if os.path.exists(part):
                os.remove(part)
        if list_path and os.path.exists(list_path):
            os.remove(list_path)


# ---------------------------------------------------------------------------
# Zero-Cost Visual Generation (Cloudflare Workers AI FLUX.1 Schnell)
# ---------------------------------------------------------------------------
def generate_short_scenes(visual_prompts: List[str], aspect_ratio: str = "9:16") -> List[str]:
    """Generate distinct cinematic scenes and reject blank, malformed, or duplicate outputs."""
    from io import BytesIO
    from PIL import Image, ImageStat
    import gc
    import hashlib
    from services.cloudflare_ai import generate_cloudflare_image

    scene_image_paths = []
    accepted_fingerprints = set()
    target_size = (1280, 720) if aspect_ratio == "16:9" else (720, 1280)

    for idx, prompt in enumerate(visual_prompts):
        accepted_path = None
        last_error = None
        for attempt in range(1, 3):
            image_bytes = None
            try:
                clean_prompt = (
                    f"{prompt}. Create one photorealistic cinematic documentary shot. "
                    "Make this scene visually distinct from other scenes: use a different camera angle, "
                    "subject distance, environment, and composition appropriate to this exact story beat. "
                    "Show a clear identifiable subject and rich natural detail, with balanced exposure. "
                    "Do not create a collage, split screen, poster, infographic, screenshot, code, "
                    "computer interface, payment alert, text, letters, numbers, subtitles, logos, "
                    "watermarks, signs, labels, or graphic overlays. "
                    f"Compose natively for {aspect_ratio}; keep the main subject inside safe margins."
                    + (" Use a noticeably different composition and camera viewpoint." if attempt == 2 else "")
                )
                result = generate_cloudflare_image(prompt=clean_prompt, aspect_ratio=aspect_ratio)
                image_bytes = result.get("image_bytes")
                if not image_bytes and result.get("image_url"):
                    resp = requests.get(result["image_url"], timeout=30)
                    try:
                        if resp.ok:
                            image_bytes = resp.content
                    finally:
                        resp.close()
                if not image_bytes:
                    raise RuntimeError(str(result.get("error") or "Image provider returned no image bytes"))

                with Image.open(BytesIO(image_bytes)) as source:
                    source.load()
                    if source.width < 256 or source.height < 256:
                        raise RuntimeError("Generated scene resolution is too small.")
                    frame = source.convert("RGB")
                    frame.thumbnail(target_size, Image.Resampling.LANCZOS)
                    stats = ImageStat.Stat(frame.convert("L"))
                    mean_luma = stats.mean[0]
                    std_luma = stats.stddev[0]
                    if mean_luma < 18 or mean_luma > 242 or std_luma < 12:
                        raise RuntimeError("Generated scene is blank, severely under/overexposed, or lacks visual detail.")
                    # A normalized thumbnail fingerprint catches exact and near-identical repeated frames.
                    fingerprint_image = frame.resize((16, 16), Image.Resampling.LANCZOS).convert("L")
                    fingerprint = hashlib.sha256(fingerprint_image.tobytes()).hexdigest()
                    if fingerprint in accepted_fingerprints:
                        raise RuntimeError("Generated scene duplicates an earlier scene.")
                    fd, img_path = tempfile.mkstemp(suffix=f"_scene_{idx}.jpg")
                    os.close(fd)
                    frame.save(img_path, format="JPEG", quality=88, optimize=True)
                    frame.close()
                    if os.path.getsize(img_path) < 5000:
                        os.remove(img_path)
                        raise RuntimeError("Generated scene file is suspiciously small.")
                    accepted_fingerprints.add(fingerprint)
                    accepted_path = img_path
                    break
            except Exception as exc:
                last_error = str(exc)
                logger.warning("[YouTube Automation] Rejecting scene %s attempt %s: %s", idx + 1, attempt, last_error)
            finally:
                image_bytes = None
                gc.collect()

        if accepted_path:
            scene_image_paths.append(accepted_path)
        else:
            logger.error("[YouTube Automation] Scene %s failed quality validation: %s", idx + 1, last_error)

    minimum = 10 if aspect_ratio == "16:9" else 8
    if len(scene_image_paths) < minimum:
        for path in scene_image_paths:
            if os.path.exists(path):
                os.remove(path)
        raise RuntimeError(
            f"Only {len(scene_image_paths)} of {len(visual_prompts)} scenes passed visual quality checks; "
            f"at least {minimum} distinct scenes are required. Render was stopped rather than using poor visuals."
        )
    return scene_image_paths


# ---------------------------------------------------------------------------
# Zero-Cost Video Rendering & Motion (imageio-ffmpeg)
# ---------------------------------------------------------------------------
def get_audio_duration(audio_path: str, ffmpeg_exe: str) -> float:
    """Determine audio duration using ffprobe or ffmpeg stdout."""
    try:
        cmd = [ffmpeg_exe, "-i", audio_path]
        res = subprocess.run(cmd, stderr=subprocess.PIPE, stdout=subprocess.PIPE, text=True, timeout=15)
        # Parse Duration: 00:00:34.50
        for line in res.stderr.splitlines():
            if "Duration:" in line:
                part = line.split("Duration:")[1].split(",")[0].strip()
                h, m, s = part.split(":")
                return float(h) * 3600 + float(m) * 60 + float(s)
    except Exception:
        pass
    return 35.0  # Fallback default duration in seconds


def render_short_video(scene_paths: List[str], audio_path: str, narration: str = "", video_format: str = "short") -> str:
    """Render a low-memory vertical Short or widescreen long-form video without captions."""
    import imageio_ffmpeg
    import textwrap
    from PIL import Image, ImageDraw, ImageFont

    if not scene_paths:
        raise ValueError("At least one scene image is required to render a video.")
    if video_format not in {"short", "long"}:
        raise ValueError("Unsupported YouTube video format.")
    canvas_width, canvas_height = (1280, 720) if video_format == "long" else (720, 1280)
    target_width, target_height = canvas_width, canvas_height

    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    total_duration = max(1.0, get_audio_duration(audio_path, ffmpeg_exe))
    scene_duration = total_duration / len(scene_paths)
    fd_out, output_mp4 = tempfile.mkstemp(suffix="_youtube_short.mp4")
    os.close(fd_out)
    temp_clips = []
    watermarked_scenes = []
    list_path = None
    completed = False
    ffmpeg_limits = ["-threads", "1", "-filter_threads", "1", "-filter_complex_threads", "1"]

    def stamp(seconds):
        millis = int(round(seconds * 1000))
        hours, millis = divmod(millis, 3600000)
        minutes, millis = divmod(millis, 60000)
        secs, millis = divmod(millis, 1000)
        return f"{hours:02}:{minutes:02}:{secs:02},{millis:03}"

    try:
        for idx, img_path in enumerate(scene_paths):
            # Render the brand mark with Pillow: imageio-ffmpeg builds do not
            # consistently include FFmpeg's optional drawtext/libfreetype filter.
            with Image.open(img_path) as source_image:
                branded = source_image.convert("RGBA")
            source_width, source_height = branded.size
            overlay = Image.new("RGBA", branded.size, (0, 0, 0, 0))
            draw = ImageDraw.Draw(overlay)
            # Subtle corner branding; avoid a heavy footer bar on every scene.
            try:
                font = ImageFont.truetype("DejaVuSans.ttf", max(12, int(source_width * 0.018)))
            except OSError:
                font = ImageFont.load_default()
            watermark = "afrigen.com.ng"
            bounds = draw.textbbox((0, 0), watermark, font=font)
            text_width = bounds[2] - bounds[0]
            text_height = bounds[3] - bounds[1]
            x = source_width - text_width - int(source_width * 0.035)
            y = source_height - text_height - int(source_height * 0.035)
            draw.text((x + 1, y + 1), watermark, font=font, fill=(0, 0, 0, 145))
            draw.text((x, y), watermark, font=font, fill=(255, 255, 255, 220))
            branded = Image.alpha_composite(branded, overlay).convert("RGB")
            fd_branded, branded_path = tempfile.mkstemp(suffix=f"_branded_{idx}.jpg")
            os.close(fd_branded)
            branded.save(branded_path, format="JPEG", quality=92)
            watermarked_scenes.append(branded_path)

            fd_clip, clip_path = tempfile.mkstemp(suffix=f"_clip_{idx}.mp4")
            os.close(fd_clip)
            temp_clips.append(clip_path)
            fps = 15
            zoom_filter = (
                f"scale={target_width}:{target_height}:force_original_aspect_ratio=increase,crop={target_width}:{target_height},"
                "zoompan=z='min(zoom+0.00025,1.04)':d=1:"
                "x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
                f"s={canvas_width}x{canvas_height}:fps={fps},"
                "format=yuv420p"
            )
            cmd = [
                ffmpeg_exe, "-y", "-loglevel", "error", *ffmpeg_limits,
                "-loop", "1", "-framerate", str(fps), "-i", branded_path,
                "-t", str(scene_duration), "-vf", zoom_filter, "-an",
                "-c:v", "libx264", "-preset", "ultrafast", "-threads", "1",
                "-r", str(fps), "-pix_fmt", "yuv420p", "-g", str(fps * 2),
                "-video_track_timescale", "90000", clip_path,
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
            if proc.returncode != 0:
                raise RuntimeError(f"Video scene {idx + 1} could not be rendered: {(proc.stderr or '')[:400]}")
        fd_list, list_path = tempfile.mkstemp(suffix="_concat.txt")
        os.close(fd_list)
        with open(list_path, "w", encoding="utf-8") as stream:
            for path in temp_clips:
                safe_path = path.replace(os.sep, "/").replace("'", "'\\''")
                stream.write(f"file '{safe_path}'\n")

        # Narration remains the storytelling layer. Do not burn full-sentence
        # subtitles into generated imagery: they duplicate text in scenes and
        # obscure demonstrations on small mobile screens.

        final_cmd = [
            ffmpeg_exe, "-y", "-loglevel", "error", *ffmpeg_limits,
            "-f", "concat", "-safe", "0", "-i", list_path,
            "-i", audio_path, "-map", "0:v:0", "-map", "1:a:0",
        ]
        # Enforce delivery aspect ratio at final mux to prevent square output.
        final_cmd += [
            "-vf", f"scale={target_width}:{target_height}:force_original_aspect_ratio=increase,"
                   f"crop={target_width}:{target_height},setsar=1",
            "-c:v", "libx264", "-preset", "ultrafast", "-threads", "1",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
            "-shortest", "-movflags", "+faststart", output_mp4,
        ]
        result = subprocess.run(final_cmd, capture_output=True, text=True, timeout=240)
        if result.returncode != 0:
            raise RuntimeError(f"Final video assembly failed: {(result.stderr or '')[:500]}")
        if os.path.exists(output_mp4) and os.path.getsize(output_mp4) > 10000:
            completed = True
            return output_mp4
        raise RuntimeError("Final rendered MP4 is empty or corrupted.")
    finally:
        for path in [output_mp4 if not completed else None, list_path, *temp_clips, *watermarked_scenes]:
            if path and os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    logger.warning("Could not remove temporary video asset")


# ---------------------------------------------------------------------------
# YouTube API Upload (Zero Cost via Google Data API v3)
# ---------------------------------------------------------------------------
def upload_short_to_youtube(
    admin_user_id: int,
    video_path: str,
    title: str,
    description: str,
    privacy_status: str = "public"
) -> Dict[str, Any]:
    """Upload MP4 video to connected YouTube channel using YoutubeAdapter."""
    from services.connected_accounts.adapters.youtube import YoutubeAdapter
    from models import ConnectedAccount
    from utils.encryption import decrypt_token

    account = ConnectedAccount.query.filter_by(user_id=admin_user_id, provider="youtube").first()
    if not account:
        return {
            "ok": False,
            "error": "No YouTube channel connected for admin. Connect your YouTube channel first in Connected Accounts."
        }

    adapter = YoutubeAdapter()
    expiry = account.token_expiry
    if expiry and expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    if account.encrypted_refresh_token and (not expiry or expiry <= datetime.now(timezone.utc)):
        refreshed = adapter.refresh(admin_user_id)
        if not refreshed.get("ok"):
            return refreshed
        access_token = refreshed["access_token"]
    else:
        access_token = decrypt_token(account.encrypted_access_token)

    try:
        video_size = os.path.getsize(video_path)

        metadata = {
            "snippet": {
                "title": title[:100],
                "description": description[:5000],
                "categoryId": "27",  # Education
            },
            "status": {
                "privacyStatus": privacy_status,
                "selfDeclaredMadeForKids": False
            }
        }

        # Resumable upload initialization
        init_res = requests.post(
            "https://www.googleapis.com/upload/youtube/v3/videos",
            params={"part": "snippet,status", "uploadType": "resumable"},
            headers={
                "Authorization": f"Bearer {access_token}",
                "X-Upload-Content-Type": "video/mp4",
                "X-Upload-Content-Length": str(video_size),
                "Content-Type": "application/json",
            },
            data=json.dumps(metadata),
            timeout=120,
        )

        if init_res.status_code not in (200, 201):
            return {"ok": False, "error": f"YouTube upload initialization failed: {init_res.text[:300]}"}

        upload_url = init_res.headers.get("Location")
        if not upload_url:
            return {"ok": False, "error": "YouTube did not return an upload location URL."}

        with open(video_path, "rb") as video_stream:
            upload_res = requests.put(
                upload_url,
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": "video/mp4",
                    "Content-Length": str(video_size),
                },
                # Requests streams this file handle instead of loading the
                # entire MP4 into the 512 MB web process.
                data=video_stream,
                timeout=360,
            )

        if upload_res.status_code not in (200, 201):
            return {"ok": False, "error": f"YouTube video upload failed: {upload_res.text[:300]}"}

        data = upload_res.json()
        video_id = data.get("id")
        return {
            "ok": True,
            "video_id": video_id,
            "url": f"https://youtu.be/{video_id}",
            "shorts_url": f"https://www.youtube.com/shorts/{video_id}"
        }

    except requests.RequestException as exc:
        return {"ok": False, "error": f"YouTube network error: {exc}"}


# ---------------------------------------------------------------------------
# Master Autonomous Pipeline Execution
# ---------------------------------------------------------------------------
def execute_youtube_automation_pipeline(
    admin_user_id: int,
    story_id: Optional[str] = None,
    privacy_status: str = "public",
    upload_now: bool = True
) -> Dict[str, Any]:
    """Execute complete zero-cost YouTube Short generation & upload."""
    # A single 512 MiB Render instance must never render two Shorts concurrently.
    if not _YOUTUBE_AUTOMATION_LOCK.acquire(blocking=False):
        return {
            "ok": False,
            "error": "A YouTube Short is already being generated. Wait for it to finish before starting another.",
        }
    story = None
    story_catalog = get_story_catalog()
    if story_id:
        for s in story_catalog:
            if s["id"] == story_id:
                story = s
                break
    if not story:
        story = random.choice(story_catalog)

    temp_files = []
    video_file = None
    try:
        # 1. Voiceover
        print(f"[YouTube Automation] Generating neural voiceover for: {story['title']}")
        voiceover_file = generate_short_voiceover(story["narration"])
        temp_files.append(voiceover_file)

        # 2. Visuals
        print(f"[YouTube Automation] Generating {len(story['visual_prompts'])} vertical scene images via Cloudflare Workers AI...")
        scene_files = generate_short_scenes(story["visual_prompts"])
        temp_files.extend(scene_files)

        # 3. Video Rendering
        print("[YouTube Automation] Assembling Short MP4 with Ken Burns zoom & branding...")
        video_file = render_short_video(scene_files, voiceover_file)
        temp_files.append(video_file)

        # 4. Upload or return preview
        if upload_now:
            print("[YouTube Automation] Uploading Short to YouTube channel...")
            upload_result = upload_short_to_youtube(
                admin_user_id=admin_user_id,
                video_path=video_file,
                title=story["title"],
                description=story["description"],
                privacy_status=privacy_status
            )
            return {
                "ok": upload_result.get("ok", False),
                "title": story["title"],
                "topic": story["topic"],
                "video_id": upload_result.get("video_id"),
                "video_url": upload_result.get("url"),
                "shorts_url": upload_result.get("shorts_url"),
                "error": upload_result.get("error")
            }
        else:
            return {
                "ok": True,
                "title": story["title"],
                "topic": story["topic"],
                "local_video_path": video_file,
                "message": "Rendered video preview successfully."
            }

    finally:
        # Always remove source audio and scene images. Keep only a preview MP4
        # when upload_now is false so the admin can review the rendered result.
        for fpath in temp_files:
            if not upload_now and video_file and fpath == video_file:
                continue
            if os.path.exists(fpath):
                try:
                    os.remove(fpath)
                except OSError:
                    logger.warning("[YouTube Automation] Could not remove temporary file: %s", fpath)
        _YOUTUBE_AUTOMATION_LOCK.release()



def dispatch_shorts_platform_alert(admin_user_id: int, platform: str, status: str, details: dict):
    """Persist an admin notification and send a Telegram alert for Shorts distribution."""
    import html
    import requests
    from models import Notification, db

    labels = {"youtube": "YouTube", "facebook": "Facebook Reels", "tiktok": "TikTok"}
    label = labels.get(platform, platform.title())
    title = str(details.get("title") or "Afrigen Short")[:180]
    topic = str(details.get("topic") or "African stories")[:180]
    error = str(details.get("error") or "")[:1000]
    state = status.upper().replace("_", " ")
    if status in ("published", "success"):
        heading = f"{label} post published"
        message = f'"{title}" was published successfully on {label}.'
        kind = "success"
    elif status in ("uploaded_to_inbox", "sent_to_inbox"):
        heading = "TikTok video sent to inbox"
        message = f'"{title}" was delivered to your TikTok inbox. Open TikTok to review and publish it publicly.'
        kind = "success"
    elif status == "processing":
        heading = f"{label} upload processing"
        message = f'"{title}" was accepted by {label} and is still processing; publication is not yet confirmed.'
        kind = "info"
    else:
        heading = f"{label} post failed"
        message = f'"{title}" failed on {label}. {error or "No error details were returned."}'
        kind = "warning"

    try:
        db.session.add(Notification(
            user_id=admin_user_id, title=heading, message=message,
            link="/admin/youtube-automation", type=kind,
        ))
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception("Shorts admin notification could not be saved")

    try:
        token = os.environ.get("TELEGRAM_BOT_TOKEN")
        chat_id = os.environ.get("TELEGRAM_ADMIN_CHAT_ID")
        if not token or not chat_id:
            logger.warning("Shorts Telegram notification skipped: bot token or admin chat ID is missing")
            return
        lines = [
            f"<b>{html.escape(heading)}</b>", "",
            f"📌 <b>Title:</b> {html.escape(title)}",
            f"🌍 <b>Topic:</b> {html.escape(topic)}",
            f"📡 <b>Platform:</b> {html.escape(label)}",
            f"📊 <b>Status:</b> {html.escape(state)}",
        ]
        if error:
            lines.append(f"❌ <b>Reason:</b> {html.escape(error)}")
        if status in ("uploaded_to_inbox", "sent_to_inbox"):
            lines.append("Open TikTok inbox to finish editing and publish.")
        url = details.get("url")
        if url:
            lines.append(f'🔗 <a href="{html.escape(str(url), quote=True)}">Open post</a>')
        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": "\n".join(lines),
                  "parse_mode": "HTML", "disable_web_page_preview": True},
            timeout=10,
        )
        if response.status_code != 200 or not response.json().get("ok"):
            logger.error("Shorts Telegram notification failed: %s", response.text[:400])
    except Exception:
        logger.exception("Shorts Telegram notification could not be sent")


def dispatch_youtube_automation_alert(admin_user_id: int, success: bool, details: dict):
    """
    Sends multi-channel notifications (In-App, Telegram, Email)
    to notify the admin when a YouTube Short is successfully posted or fails.
    """
    title = details.get("title", "Afrigen YouTube Short")
    topic = details.get("topic", "African Heritage & Tech")
    error = details.get("error")
    shorts_url = details.get("shorts_url") or details.get("video_url")
    uploaded = details.get("uploaded", False)

    # 1. In-App Notification (Database)
    try:
        from models import Notification, db
        if success:
            notif_title = "🎬 YouTube Short Published!" if uploaded else "🎬 YouTube Short Rendered (Preview)"
            notif_msg = (
                f'Short "{title}" was published to YouTube! Watch: {shorts_url}'
                if uploaded
                else f'Short "{title}" was rendered and is ready for review.'
            )
            notif_type = "success"
            notif_link = shorts_url or "/admin/youtube-automation"
        else:
            notif_title = "⚠️ YouTube Autopilot Failed"
            notif_msg = f'Failed to process YouTube Short ({topic}): {error or "Unknown error"}'
            notif_type = "warning"
            notif_link = "/admin/youtube-automation"

        notif = Notification(
            user_id=admin_user_id,
            title=notif_title,
            message=notif_msg,
            link=notif_link,
            type=notif_type,
        )
        db.session.add(notif)
        db.session.commit()
        logger.info(f"[YouTube Alert] In-app notification created for user {admin_user_id}")
    except Exception as e:
        logger.warning(f"[YouTube Alert] In-app notification failed: {e}")

    # 2. Telegram Alert (Direct to Admin Phone)
    try:
        tg_token = os.environ.get("TELEGRAM_BOT_TOKEN")
        tg_admin_chat_id = os.environ.get("TELEGRAM_ADMIN_CHAT_ID")
        if tg_token and tg_admin_chat_id:
            if success and uploaded:
                tg_text = (
                    f"🎬 <b>Afrigen YouTube Short Published!</b>\n\n"
                    f"📌 <b>Title:</b> {title}\n"
                    f"🌍 <b>Topic:</b> {topic}\n"
                    f"🔗 <b>Watch:</b> {shorts_url}\n\n"
                    f"🚀 <i>Zero-cost AI automation: Cloudflare + Edge TTS + FFmpeg</i>"
                )
            elif success and not uploaded:
                tg_text = (
                    f"🎬 <b>Afrigen YouTube Short Ready (Preview)</b>\n\n"
                    f"📌 <b>Title:</b> {title}\n"
                    f"🌍 <b>Topic:</b> {topic}\n"
                    f"Short rendered successfully and waiting for admin review at /admin/youtube-automation."
                )
            else:
                tg_text = (
                    f"⚠️ <b>Afrigen YouTube Autopilot Failed</b>\n\n"
                    f"🌍 <b>Topic:</b> {topic}\n"
                    f"❌ <b>Error:</b> {error or 'Unknown pipeline error'}\n\n"
                    f"Check dashboard at: /admin/youtube-automation"
                )

            requests.post(
                f"https://api.telegram.org/bot{tg_token}/sendMessage",
                json={
                    "chat_id": tg_admin_chat_id,
                    "text": tg_text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": False
                },
                timeout=5
            )
            logger.info(f"[YouTube Alert] Telegram alert dispatched to {tg_admin_chat_id}")
    except Exception as e:
        logger.warning(f"[YouTube Alert] Telegram alert failed: {e}")

    # 3. Email Alert (Resend via notify_admin_alert)
    try:
        from services.alerts import notify_admin_alert
        if success and uploaded:
            email_sub = f"🎬 YouTube Short Published: {title}"
            email_body = (
                f"Your automated YouTube Short has been published successfully!\n\n"
                f"Title: {title}\n"
                f"Topic: {topic}\n"
                f"URL: {shorts_url}\n\n"
                f"Created with zero cost using Afrigen AI."
            )
            notify_admin_alert(email_sub, email_body)
        elif not success:
            email_sub = f"⚠️ YouTube Autopilot Failure: {topic}"
            email_body = (
                f"An error occurred during YouTube automation execution:\n\n"
                f"Topic: {topic}\n"
                f"Error: {error or 'Unknown error'}\n\n"
                f"Please review your connected YouTube account and quotas in the admin command center."
            )
            notify_admin_alert(email_sub, email_body)
    except Exception as e:
        logger.warning(f"[YouTube Alert] Email alert failed: {e}")
