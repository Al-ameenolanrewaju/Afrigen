# Legacy Marketing Data Compatibility Plan

## Scope and safety

This is a compatibility specification for the isolated v2 rebuild. It does not execute an import.
The preview API at `GET /api/v2/marketing/legacy-import/preview` is tenant-scoped and read-only.
No legacy table is updated, no v2 record is created by preview, and no job is queued.

## Canonical mapping

### Brand

Every legacy `Brand` field must survive in the first immutable `V2BrandVersion`.
The mapping groups the profile for normal v2 use while retaining a complete copy under
`guidelines.legacy_profile` so that fields not yet surfaced by the new editor are not lost.

| Legacy fields | V2 destination |
|---|---|
| name | `V2Brand.name` |
| logo_url, cover_image_url | `V2BrandAsset` references (preserve original URL and kind) |
| primary_color, secondary_color, accent_color, typography | `identity` |
| voice, tone | `voice` |
| industry, country, target_audience, languages | `audience` |
| website, social_links | `channels` |
| mission, vision, keywords, negative_keywords, preferred_art_style, preferred_video_style, voice_preference, default_ai_models, custom_instructions | `guidelines.legacy_profile` |
| all legacy columns | `guidelines.legacy_profile` (lossless snapshot) |

### Production/task campaigns

Each legacy `Campaign` becomes a v2 campaign with `brief.campaign_type = production`.
Keep goal, business goal, audience, tone, industry, legacy project ID and original status in
the brief. Each `CampaignTask` maps to a `V2CampaignTask` preserving task type, provider,
priority, status, progress, input/result/error data and timestamps. Each `CampaignAsset`
maps to `V2CampaignAsset` with its original URL, provider, metadata and task association.
The v2 production executor is not yet connected; imported production tasks remain planning
records and must not be submitted to the social publishing dispatcher.

### Social campaigns and posts

Each legacy `SocialCampaign` becomes a separate v2 campaign with
`brief.campaign_type = social`. Preserve objective, target audience, platform list,
start/end dates, content strategy, creative requirements and original status.
Each `SocialPost` becomes a v2 campaign item under its matching social campaign, preserving
platform, format, caption, hashtags, CTA, media URL/type, scheduled/published timestamps,
remote post ID/URL, QA fields and historical state in its content/metadata snapshot.
Published and in-flight legacy posts are historical data only: import must never enqueue,
republish, or create duplicate external posts.

### Workflows

A legacy workflow becomes a v2 workflow with a new immutable definition version.
Only verified node types may be mapped: text, image, video, voice, AI assistant,
prompt refinement and social publishing. The old workflow node graph and dependencies
must be retained in a legacy metadata snapshot while a supported linear execution order
is derived. Unknown nodes are blocked and surfaced for manual review.

Legacy manual triggers can be mapped directly. Daily/weekly/monthly triggers are held for
review because legacy rows do not record a reliable local HH:MM time and IANA timezone.
No schedule time is guessed. Webhook triggers, email notifications and removed blog
generation remain blocked until a working v2 contract exists.

Legacy run history and workflow assets are preserved as historical snapshots; old runs are
never re-executed. An imported workflow always starts as `draft`, regardless of legacy
status.

## Import protocol required before any real migration

1. Take a consistent read-only inventory per tenant.
2. Create a deterministic source-to-target mapping record for each imported legacy row.
3. Import in a transaction with idempotent uniqueness on tenant + source table + source ID.
4. Preserve original IDs in metadata and never mutate legacy rows.
5. Validate counts, ownership, associations, field-level snapshots, media references and statuses.
6. Keep all imported workflows in draft and all social posts non-publishable until separately reviewed.
7. Compare before/after inventories and verify no legacy row changed.
8. Run upgrade/downgrade rehearsals against disposable PostgreSQL only.
9. Production import/cutover requires explicit approval and a tested rollback plan.

## Current implementation boundary

Implemented now: read-only inventory, brand field checklist, campaign-domain separation,
workflow action compatibility report, unsupported-node warnings, and schedule review guard.
Not implemented yet: source-to-target mapping table, write/import operation, production
executor, social analytics parity, provider-specific contract tests, and disposable PostgreSQL
rehearsal. These remain release blockers rather than being silently treated as complete.
