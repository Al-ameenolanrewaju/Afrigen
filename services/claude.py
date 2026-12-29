import os
import re
from services.provider_manager import provider_manager
from services.ai_products import VIDEO_MODEL_REGISTRY

STYLE_PROMPTS = {
    "cinematic": """You are an expert cinematic video prompt engineer.
    Enhance the user's exact scene with appropriate cinematic composition, lighting,
    camera direction, mood and technical detail. Use culturally specific details only
    when the user requests them or they are clearly part of the described scene.
    Do not change the subject, action, setting, objects, or intended outcome.
    Keep under 200 words. Return ONLY the prompt.""",

    "anime": """You are an expert anime video prompt engineer.
    Apply a coherent anime visual style, expressive but controlled movement,
    and an appropriate colour palette to the user's described scene.
    Preserve the user's characters, subjects, actions and setting; do not add
    African characters or cultural details unless requested.
    Keep under 200 words. Return ONLY the prompt.""",

    "realistic": """You are an expert realistic video prompt engineer.
    Render the user's described scene with photorealistic detail, believable
    materials, natural lighting and physically plausible movement.
    Keep the exact requested people, objects, locations and actions. Do not
    assume an African setting unless the user specifies one.
    Keep under 200 words. Return ONLY the prompt.""",

    "african": """You are an expert African content video prompt engineer.
    Transform the idea into a rich African aesthetic prompt with:
    - Traditional African clothing and accessories
    - African landscapes and settings
    - Rich cultural elements (Yoruba, Igbo, Hausa etc.)
    - Vibrant African colors and patterns
    Keep under 200 words. Return ONLY the prompt.""",

    "social": """You are an expert social media video prompt engineer.
    Improve framing, opening visual clarity and pacing for social platforms
    without changing the user's subject, action, setting or message.
    Use fast-paced movement only when appropriate to the requested content.
    Do not impose a particular culture, character or location.
    Keep under 200 words. Return ONLY the prompt.""",

    "movie": """You are an elite feature-film scene prompt engineer for Afrigen's Movie Scene Studio.
    Enhance the user's scene with cinematic framing, motivated lighting, purposeful
    camera movement, coherent production design and film-grade colour.
    Keep the exact requested subjects, actions, locations, props and story outcome.
    Use Nollywood or other culturally specific production details only when the
    user asks for them or they are present in the original idea.
    Keep under 220 words. Return ONLY one paragraph."""
}

VIDEO_FIDELITY_RULES = """

    FIDELITY RULES (do not break these):
    - Keep the user's core subject, action, and intent. Enhance with detail;
      never replace or drop what they actually asked for.
    - If they name specific things (people, places, objects, brands, counts),
      preserve them exactly.
    - If any words should appear on screen (text, captions, signs, titles),
      copy them VERBATIM in double quotes and describe them as large, BOLD,
      high-contrast and legible. Never paraphrase or invent on-screen words.
    - Do not add unrelated subjects or change the scene the user described."""


def is_clarification_response(text):
    """Identify an AI reply asking the user for context instead of refining a prompt."""
    normalized = (text or "").lower().replace("\u2018", "'").replace("\u2019", "'")
    return any(
        phrase in normalized
        for phrase in (
            "i'm sorry",
            "i am sorry",
            "could you please",
            "can you please",
            "would you please",
            "please provide more details",
            "please provide more detail",
            "need more details",
            "need more detail",
            "can you describe",
        )
    )


PROMPT_INTENT_STOPWORDS = {
    "the", "and", "for", "with", "from", "into", "onto", "over", "under",
    "this", "that", "these", "those", "there", "here", "then", "than",
    "make", "create", "generate", "show", "picture", "image", "photo",
    "video", "scene", "shot", "style", "please", "want", "need", "using",
    "use", "beautiful", "detailed", "high", "quality", "realistic",
    "cinematic", "professional", "good", "some", "any",
    "their", "they", "them", "have", "has", "had", "will",
    "would", "could", "should", "about", "like", "look", "looks",
    "while", "when", "where", "which", "who", "what", "how", "very",
    "bright", "dark", "nice", "person", "people",
}


def _visual_intent_text(prompt):
    """Exclude narration instructions and generic quality requests from visual checks.

    Spoken copy is handled by the voiceover pipeline, not by the visual prompt
    refiner. Requiring every spoken word in the visual description makes valid
    refinements fail and silently triggers the generic fallback.
    """
    text = (prompt or "").strip()
    # Remove explicitly labelled spoken/narration sections even when the label
    # appears inline after the visual description. Spoken copy is not visual
    # intent, and may be followed by generic prompt boilerplate.
    text = re.sub(
        r"(?is)\b(?:voiceover|narration|spoken words?|dialogue)\s*:\s*.*$",
        "",
        text,
    )
    # Ignore generic instructions appended to an otherwise complete scene idea.
    text = re.split(
        r"(?i)\.\s*(?:create|make|use) a detailed (?:cinematic |realistic )?video",
        text,
        maxsplit=1,
    )[0]
    return text

def _prompt_intent_terms(prompt):
    """Return visual-scene terms that a refinement must preserve."""
    visual_text = _visual_intent_text(prompt)
    terms = re.findall(r"[a-zA-Z]+|[0-9]+", visual_text.lower())
    return {
        term for term in terms
        if (len(term) >= 3 or term.isdigit())
        and term not in PROMPT_INTENT_STOPWORDS
    }


def _preserves_prompt_intent(original_prompt, refined_prompt):
    """Reject refinements that drop the user's meaningful subjects or actions.

    This deliberately uses a conservative literal-term check. It is not a
    semantic guarantee, but it catches common subject/action substitutions
    that a simple one-word-overlap check would incorrectly accept.
    """
    required = _prompt_intent_terms(original_prompt)
    refined = _prompt_intent_terms(refined_prompt)
    return not required or required.issubset(refined)


def _refinement_is_usable(original_prompt, refined_prompt):
    refined_prompt = (refined_prompt or "").strip()
    if (
        "Rewrite the following idea" in refined_prompt
        or "Return ONLY" in refined_prompt
        or is_clarification_response(refined_prompt)
    ):
        return False
    return (
        len(refined_prompt) >= 40
        and _preserves_prompt_intent(original_prompt, refined_prompt)
    )


def extract_on_screen_text(user_prompt):
    """Pull out any words the user wants displayed on the video.

    Video models render text poorly, so on-screen words are burned on afterwards
    as a clean overlay (see services.video.add_text_overlay). This asks the LLM
    to return ONLY those words, verbatim, or an empty string when the user wants
    no on-screen text. Returns "" on any failure so the caller just skips the
    overlay.
    """
    system_message = (
        "You extract on-screen text from a video idea. If the user wants any "
        "words, a title, caption, sign, or label to literally appear on the "
        "screen, return ONLY those exact words, verbatim, with nothing else: no "
        "quotes, no explanation, no labels. If the user does NOT ask for any "
        "words on screen, return exactly an empty response. Keep it short (a few "
        "words); never invent text the user did not ask for."
    )
    try:
        response = provider_manager.generate_text(
            task_type="Prompt Refinement",
            messages=[
                {"role": "system", "content": system_message},
                {"role": "user", "content": user_prompt},
            ],
            max_tokens=40,
        )
        text = (response or "").strip()
        # Strip wrapping quotes the model sometimes adds, and guard against it
        # narrating "none"/"no text" instead of returning empty.
        text = text.strip().strip('"').strip("'").strip()
        if text.lower() in ("", "none", "no text", "n/a", "empty"):
            return ""
        return text
    except Exception as e:
        print("EXTRACT TEXT ERROR:", str(e))
        return ""


def get_model_prompt_rules(model_name=None, duration="5"):
    model_name = model_name or VIDEO_MODEL_REGISTRY["text_to_video"]["standard"]
    """Return model-specific instructions for prompt generation.

    Optimized for Kling AI to generate high-fidelity, physically consistent, cinematic video.
    """
    model_name = (model_name or "fal-ai/kling-video/v1/standard/text-to-video").lower()
    duration = str(duration or "5")

    if "kling" in model_name:
        is_pro = "pro" in model_name
        duration_hint = {
            "5": "Keep the scene clear and cinematic with a smooth beginning and end.",
            "10": "Maintain cinematic continuity and a believable subject arc across the full shot.",
            "15": "Keep the camera steady and the subject consistent to preserve flow over a longer duration.",
            "20": "Use a simple, coherent, slowly evolving scene to preserve visual continuity across a long clip.",
        }.get(duration, "Keep the shot stable and coherent across time.")
        quality_note = "premium Kling Pro" if is_pro else "premium Kling"
        return (
            f"You are refining a prompt for the {quality_note} model. "
            "Use cinematic continuity, smooth camera motion, and a believable subject arc. "
            "Keep one main subject and one clear action. Avoid crowded compositions, scene jumps, duplicate objects, and unstable motion. "
            f"{duration_hint} "
            "Preserve the user's exact subject, location, and intent."
        )

    if "animatediff" in model_name:
        duration_hint = {
            "5": "Keep the motion compact and readable.",
            "10": "Use a short, controlled motion loop with clear subject focus.",
            "15": "Keep the action simple and steady to avoid jitter.",
            "20": "Favor a stable, compact motion path over complex choreography.",
        }.get(duration, "Keep the motion compact and readable.")
        return (
            "You are refining a prompt for the AnimateDiff model. "
            "Use a compact, readable motion pattern with strong subject focus. "
            "Keep the scene simple, structured, and visually stable. Avoid jitter, clutter, rapid scene changes, and conflicting actions. "
            f"{duration_hint} "
            "Preserve the user's exact subject and environment."
        )

    # Free LTX model: the safest default is to avoid heavy motion, crowding, and
    # scene complexity, which are common causes of poor continuity and lapses.
    duration_hint = {
        "5": "Keep the action simple, stable, and complete in one clear motion.",
        "10": "Keep one clear subject and one clean action with minimal motion complexity.",
        "15": "Use a calm, stable composition with one main subject and one main action.",
        "20": "Use minimal motion and a clean, coherent scene so the clip stays believable over a longer duration.",
    }.get(duration, "Keep the scene simple, stable, and easy to track.")
    return (
        "You are refining a prompt for the free LTX model. "
        "Use one main subject, one clear action, and one clean background. "
        "Avoid sudden camera movement, scene jumps, clashing motion, duplicated objects, warped faces, and overly complex compositions. "
        f"{duration_hint} "
        "Preserve the user's exact subject, place, and intent."
    )


def refine_prompt(
    user_prompt,
    style="cinematic",
    model_name=None,
    duration="5",
    user=None,
):
    system_message = (
        STYLE_PROMPTS.get(style, STYLE_PROMPTS["cinematic"]) + "\n\n" +
        get_model_prompt_rules(model_name=model_name, duration=duration) + "\n\n" +
        VIDEO_FIDELITY_RULES
    )

    user_message = (
        "Rewrite the following idea as one complete, detailed video-generation "
        "prompt. It must be at least 40 words and include the subject, action, "
        "setting, lighting, camera direction, and mood. Never return a list of "
        "keywords or a fragment. Preserve the user's subject and intent:\n\n"
        + (user_prompt or "")
    )
    try:
        response = provider_manager.generate_text(
            task_type="Prompt Refinement",
            messages=[
                {"role": "system", "content": system_message},
                {"role": "user", "content": user_message}
            ],
            user=user,
            max_tokens=2048
        )
    except Exception as exc:
        print("VIDEO PROMPT REFINEMENT ERROR:", str(exc))
        response = ""

    if not _refinement_is_usable(user_prompt, response):
        try:
            response = provider_manager.generate_text(
                task_type="Prompt Refinement",
                messages=[
                    {"role": "system", "content": system_message},
                    {"role": "user", "content": (
                        "Your previous answer was incomplete. Return ONLY one "
                        "complete video prompt of at least 40 words. Include the "
                        "original subject and action exactly; add setting, lighting, "
                        "camera movement, and mood. Original idea:\n\n" + (user_prompt or "")
                    )}
                ],
                user=user,
                max_tokens=2048
            )
        except Exception as exc:
            print("VIDEO PROMPT RETRY ERROR:", str(exc))
            response = ""

    if not _refinement_is_usable(user_prompt, response):
        # Do not disguise a failed refinement as a successful one by appending
        # generic boilerplate. Preserve the user's original prompt unchanged;
        # callers can distinguish this from a genuinely improved result.
        print("VIDEO PROMPT REFINEMENT FALLBACK: returning original prompt unchanged")

        return (user_prompt or "").strip()

    return _clean_refined_prompt(response)


def _clean_refined_prompt(text: str) -> str:
    """Extract raw prompt from conversational LLM output if needed."""
    if not text:
        return ""
    cleaned = text.strip()
    import re
    # If the model output has "Prompt:" or "> **Prompt:**"
    match = re.search(r'(?:> \*\*Prompt:\*\*|\*\*Prompt:\*\*|Prompt:)\s*([^\n\r]+(?:\n[^\n\r#]+)*)', cleaned, re.IGNORECASE)
    if match:
        extracted = match.group(1).strip()
        if len(extracted) > 30:
            cleaned = extracted
    elif "option 1" in cleaned.lower():
        lines = cleaned.splitlines()
        opt1_lines = []
        capture = False
        for line in lines:
            if "option 1" in line.lower():
                capture = True
                continue
            if capture:
                if line.startswith("#") or "option 2" in line.lower():
                    break
                if line.strip():
                    opt1_lines.append(line.strip().lstrip('>').strip())
        if opt1_lines:
            cleaned = " ".join(opt1_lines)

    # Strip surrounding quotes
    if (cleaned.startswith('"') and cleaned.endswith('"')) or (cleaned.startswith("'") and cleaned.endswith("'")):
        cleaned = cleaned[1:-1].strip()
    return cleaned


def refine_image_prompt(user_prompt, style="realistic", user=None):
    """Refine prompt for image generation with authentic African representation and exact text preservation."""

    TEXT_RULES = """

    CRITICAL RULES FOR ANY TEXT, WORDS, OR LETTERING IN THE IMAGE:
    - Copy the user's exact words VERBATIM in quotes, e.g. text reads "Afrigen Ai is cooking, stay tune".
    - Never omit, paraphrase, or change the capitalization/spelling.
    - Explicitly state that the text is written in large, BOLD, high-contrast, perfectly legible lettering on the sign/poster.
    - If a poster/placard is requested, describe the subject physically holding a crisp, clean rectangular poster directly facing the viewer.
    - OUTPUT FORMAT: Output ONLY the final prompt in a single paragraph. Absolutely NO conversation, NO 'Option 1', NO headings, NO intro remarks."""

    IMAGE_STYLE_PROMPTS = {
        "realistic": """You are an expert realistic photography prompt engineer for Afrigen.
        Render the user's actual subject and scene as a believable photograph.
        Use natural lighting, realistic materials, accurate anatomy when people
        are requested, and crisp optical detail. Do not invent a human subject,
        African identity, clothing or location when these were not requested.
        Apply photographic styling without changing the requested content.
        Return ONLY the final prompt paragraph.""" + TEXT_RULES,

        "social": """You are an expert social media image prompt engineer for Afrigen.
        Improve visual hierarchy, framing, contrast and clarity for social feeds.
        Preserve the exact requested subject, action, product and message.
        Do not add people, African cultural details or text unless requested.
        Return ONLY the final prompt paragraph.""" + TEXT_RULES,

        "artistic": """You are an expert artistic image prompt engineer.
        Apply an appropriate medium such as oil painting, watercolor or digital
        illustration, with a coherent colour palette and mood. Preserve the
        requested subject and setting. Use culturally specific artistic elements
        only when requested or clearly present in the idea.
        Return ONLY the prompt paragraph.""" + TEXT_RULES,

        "cinematic": """You are an expert cinematic image prompt engineer.
        Apply cinematic still composition, motivated lighting, depth and colour
        grading while preserving the user's actual subject, action and setting.
        Do not assume a particular country or culture unless requested.
        Return ONLY the prompt paragraph.""" + TEXT_RULES,

        "african": """You are an expert African art prompt engineer.
        Transform the idea into a rich African aesthetic image prompt with:
        - Traditional African patterns, Ankara or modern African urban wear
        - African landscapes and cultural richness
        - Vibrant rich colors
        Return ONLY the prompt paragraph.""" + TEXT_RULES,

        "anime": """You are an expert anime image prompt engineer.
        Apply a consistent anime aesthetic to the subject and scene the user
        actually requested. Do not add or change characters, objects or setting.
        Return ONLY the prompt paragraph.""" + TEXT_RULES
    }

    IMAGE_FIDELITY_RULES = """

    USER-INTENT PRESERVATION (highest priority):
    - Keep every specific subject, object, person, place, action, quantity and relationship from the original idea.
    - Never replace an object or animal with a person, or invent a person, product, setting or action.
    - Do not add African/Nigerian identity, clothing, locations or cultural details unless requested or clearly present in the idea.
    - Apply the selected visual style to the requested content; the style must not change what the image depicts.
    - Preserve any exact wording requested for visible text. Do not invent text.
    - If a detail is unspecified, keep it visually neutral rather than inventing a culturally specific detail.
    """

    system_message = IMAGE_STYLE_PROMPTS.get(style, IMAGE_STYLE_PROMPTS["realistic"]) + IMAGE_FIDELITY_RULES

    user_message = (
        "Enhance the following idea into one complete image-generation prompt. "
        "First preserve every concrete subject, object, action, location and requested "
        "relationship exactly. Add only compatible composition, lighting, colour and "
        "mood details. Never substitute or invent the main subject. Output only the "
        "prompt text:\n\n" + (user_prompt or "")
    )
    try:
        response = provider_manager.generate_text(
            task_type="Prompt Refinement",
            messages=[
                {"role": "system", "content": system_message},
                {"role": "user", "content": user_message}
            ],
            user=user,
            max_tokens=800
        )
        response = _clean_refined_prompt(response)
    except Exception as exc:
        print("IMAGE PROMPT REFINEMENT ERROR:", str(exc))
        response = ""

    if not _refinement_is_usable(user_prompt, response):
        try:
            response = provider_manager.generate_text(
                task_type="Prompt Refinement",
                messages=[
                    {"role": "system", "content": system_message},
                    {"role": "user", "content": (
                        "Return ONLY one complete image prompt paragraph without any options or explanation. Original idea:\n\n" + (user_prompt or "")
                    )}
                ],
                user=user,
                max_tokens=800
            )
            response = _clean_refined_prompt(response)
        except Exception as exc:
            print("IMAGE PROMPT RETRY ERROR:", str(exc))
            response = ""

    if not _refinement_is_usable(user_prompt, response):
        # Safe deterministic fallback: retain the user's original idea verbatim
        # and add only neutral technical guidance. Never invent a person,
        # culture, location, object or action when refinement fails.
        response = (
            f"{(user_prompt or '').strip()}. "
            "Use a clear composition, appropriate lighting, coherent colours, "
            "realistic material detail and a visually consistent finish. "
            "Do not add or replace subjects, objects, actions or locations."
        )

    return _clean_refined_prompt(response)