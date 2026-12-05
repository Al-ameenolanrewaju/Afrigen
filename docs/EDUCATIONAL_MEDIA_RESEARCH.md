# Educational Studio: Media Research (feature branch)

This branch adds a first isolated media-discovery layer for educational lessons.

## Scope of this first increment

- Wikimedia Commons search with creator and licence metadata.
- Openverse image search with creator and licence metadata.
- Optional Pixabay search when `PIXABAY_API_KEY` is configured.
- URL host allowlisting, HTTPS-only downloads, content-type validation and an 80 MB cap.
- Asset metadata is retained for attribution and audit.

## Explicit non-goals

- No production route or UI is wired in this increment.
- No external media is automatically inserted into a rendered video.
- No paid AI generation provider is called.
- No database schema or production environment variables are changed.

## Required follow-up before user-facing integration

1. Run unit tests and dependency/security checks.
2. Add authenticated Director-only research and download endpoints.
3. Add per-scene visual intent and review/approval in the Studio UI.
4. Persist approved media and attribution metadata to configured durable storage.
5. Integrate selected assets with the existing instructional-video renderer.
6. Run full rendering and regression tests on the isolated deployment.

Every asset must retain its source page, creator and licence. Search results are suggestions, not proof that a particular use is permitted; the final licence terms must be reviewed before publication.
