# Faceless YouTube Studio

## Current implementation
- Adds an authenticated workspace at `/faceless-youtube/`.
- Generates original scripts for long-form videos and Shorts through Afrigen's existing server-side ProviderManager.
- For Shorts, converts the reviewed script into a structured narration and 3–5 visual prompts.
- Synthesizes voiceover using the existing zero-cost TTS path.
- Generates vertical scene stills through the existing Cloudflare Workers AI integration.
- Assembles a 480x854, 15 FPS MP4 using the existing low-memory FFmpeg pipeline.
- Stores the finished MP4 in the configured Supabase Storage bucket and previews it in the workspace.
- Does not create database tables or migrations, and does not charge FAL/video credits.
- Does not publish to YouTube or schedule uploads.

## Current limits
- Automated rendering is currently for YouTube Shorts only.
- The current render uses generated stills with Ken Burns-style motion, not sourced stock footage or full generative video clips.
- A render is synchronous in the web request; move it to a durable background worker before enabling long-form jobs or broad production use.
- Rendered media is stored in Supabase, but durable project/job history and progress reporting are not implemented yet.

## Next production stages
1. Add a durable user-owned project/job model and migration after schema review.
2. Add licensed-footage search, attribution and asset provenance records.
3. Add scene-level captions, subtitle styling, and optional licensed background music.
4. Move rendering to an isolated worker with progress, retry, cancellation and storage cleanup.
5. Add YouTube OAuth upload, scheduling and analytics with explicit user approval.
6. Add integration tests for ownership, CSRF, provider failures, storage failures and credit invariants.

## Safety and quality
- Scripts must be original and factual claims marked for verification.
- Only licensed, user-owned or generated visuals may be used.
- Publishing remains manual until a user explicitly enables it.

## Manual live-provider smoke test

A standalone GitHub Actions workflow is available at
`.github/workflows/faceless-youtube-live-smoke.yml`. It is manual-only and
requires the boolean confirmation input before making provider calls.

Before running it, configure these repository Actions secrets:
- `CLOUDFLARE_ACCOUNT_ID`
- `CLOUDFLARE_API_TOKEN`
- `SUPABASE_URL`
- `SUPABASE_SERVICE_ROLE_KEY`
- `SUPABASE_STORAGE_BUCKET` (optional; defaults to `generated-media`)

Run **Actions → Faceless YouTube Live Provider Smoke Test → Run workflow**,
select branch `feat/faceless-youtube-studio`, and set the confirmation input
to true. The test generates three Cloudflare images, creates one Edge TTS
voiceover, assembles an MP4, uploads it to Supabase Storage, and checks that
the public URL returns an MP4. It then attempts to delete the temporary
Supabase objects. It never calls FAL or YouTube and does not deploy the app.

This test performs real provider requests and temporary Storage writes. Run it
only when the listed secrets are configured and the provider usage is approved.
