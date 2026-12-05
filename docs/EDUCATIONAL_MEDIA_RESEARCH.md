# Educational Studio: prompt-to-video pipeline

This feature is isolated on `feature/educational-studio-media-research` and is not merged or deployed.

## User experience

The Educational Studio asks for one thing only: a pasted learning prompt. Language, voice, scene planning, media discovery and rendering defaults are handled behind the scenes. The user does not have to write a production script or configure scenes.

## Pipeline

1. Validate the prompt and generate a structured lesson plan (4–7 scenes) using the configured text-generation integration.
2. Validate the generated lesson against the existing Script Studio parser.
3. Queue the existing recoverable instructional-video render job.
4. For each scene, search Wikimedia Commons and Openverse for a relevant, openly licensed still.
5. Download only candidates with licence and source-page metadata; validate the host, redirect chain, content type, file size and image decoding.
6. If no candidate passes, use the existing generated-still fallback.
7. Retain creator, licence, licence URL, source page and attribution alongside saved scene assets.
8. Synthesize narration and render the existing 1080p instructional master.

The user-facing form exposes only the prompt. The current first implementation renders English narration and storyboard-style visuals automatically.

## Safety and limitations

- Director-tier authentication remains required.
- Prompt length is capped at 4,000 characters; generated scripts must contain 4–7 complete scenes.
- Search results are not treated as licensed unless a licence and source page are present.
- Media downloads remain HTTPS-only, host-allowlisted, redirect-validated and capped at 80 MB.
- External media discovery is best-effort; a failed search does not abort an otherwise valid lesson.
- The existing final video storage configuration is still required for durable output.
- This branch has not been deployed, and no production service or database configuration has been changed.

## Configuration

The lesson planner uses the existing `GROQ_API_KEY` application environment variable. The optional `EDUCATIONAL_SCRIPT_MODEL` variable can override the default model. No new secret is committed to the repository.
