# Faceless YouTube Studio

## Scope of the first implementation
- Adds a separate authenticated workspace at `/faceless-youtube/`.
- Generates original long-form or Shorts scripts through Afrigen's existing server-side ProviderManager.
- Produces a scene-by-scene visual plan and narration draft.
- Does not create database tables or alter Movie Studio / Educational Studio.
- Does not yet render video, connect YouTube OAuth, schedule uploads, or charge video credits.

## Follow-up production stages
1. Add a durable user-owned project/job model and migration only after schema review.
2. Add licensed-footage search and asset provenance records.
3. Add narration generation through existing audio providers.
4. Add an isolated FFmpeg render worker with progress, retry and refund-safe credit accounting.
5. Add YouTube OAuth, upload, scheduling and analytics with explicit user approval.
6. Add integration tests for ownership, CSRF, provider failures and credit invariants.

## Safety and quality
- Scripts must be original and factual claims marked for verification.
- Only licensed or user-owned footage may be used.
- Publishing remains manual until a user explicitly enables scheduled publishing.
