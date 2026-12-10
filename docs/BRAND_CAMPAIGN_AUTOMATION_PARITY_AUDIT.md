# Brand, Campaign and Automation v2 — Phase 2 Parity Audit

**Status:** Audit baseline only. No production changes.
**Branch:** `rebuild/brand-campaign-automation-v1`
**Legacy baseline:** `main` at audit time.
**Rule:** v2 remains additive until data migration, parity tests, and cutover are explicitly approved.

## Executive finding

The v2 foundation is structurally sound enough to continue, but it is not yet a feature-complete replacement. The most important gap is not the database schema alone: legacy Afrigen has two campaign concepts, a mature social publishing pipeline, user-configurable social automation controls, and a node-based creative workflow. Those behaviors must be represented and tested before any cutover.

## Existing legacy surface

### Brand

Legacy `Brand` records include:
- Identity: name, logo URL, cover image URL, website, social links.
- Visual system: primary, secondary and accent colors; typography; preferred art and video styles.
- Voice and audience: voice, tone, industry, country, target audience, languages.
- Strategy: mission, vision, keywords, negative keywords.
- AI preferences: voice preference, default AI models, custom instructions.

Legacy HTTP surface:
- `GET /brands` — brand page.
- `GET /api/brands` — list the authenticated user's brands.
- `POST /api/brands` — create a brand (currently accepts a smaller subset).
- `DELETE /api/brands/<brand_id>` — delete an owned brand.

### Campaign

There are two separate legacy campaign domains and they must not be conflated:

1. **Production/task campaign** (`Campaign`, `CampaignTask`, `CampaignAsset`):
   - Goal, business goal, audience, tone, industry, brand/project association.
   - Planned tasks with provider, priority, progress, start/completion state and errors.
   - Generated campaign assets and retry/pause/resume lifecycle.
   - API under `/api/campaigns`: create, list, detail, asset media, retry, pause, resume.

2. **Social marketing campaign** (`SocialCampaign`, `SocialPost`):
   - Objective, target audience, start/end dates, selected platforms, content strategy, creative requirements and status.
   - AI-generated platform posts, scheduled times, post editing, cancellation and immediate publishing.
   - Campaign post generation and campaign deletion endpoints under `/social-automation/campaigns/*`.

### Social publishing and automation

Legacy social stack includes:
- Per-user settings: enabled/disabled, emergency pause, Facebook/LinkedIn switches, daily limits, preferred posting hours, content pillar ratios, image/video generation switches and model preferences.
- Strategy and post generation: content pillar selection, platform-specific copy, duplicate/originality checks, creative generation, quality audit/correction.
- Publishing lifecycle: scheduled jobs, distributed leases, retries, idempotency keys, remote post IDs/URLs and cancellation.
- Analytics synchronization for supported platform metrics.
- Social campaign generation can create a coordinated set of scheduled posts.

The current `/social-automation` page handler returns 404, but its API actions, models, scheduler and publishing services remain in the codebase. Treat those as legacy capabilities to account for, not proof that the page is currently available to users.

### Workflow automation

Legacy workflow builder exposes:
- Triggers: manual, daily, weekly, monthly; webhook is labelled future/placeholder.
- Context: linked campaign and brand.
- Node choices: image generation, video generation, content/blog generation, social publishing, email notification.
- Runtime also contains handlers for blog, image, video, social publish, voice generation, AI assistant and prompt refinement.
- Persisted workflow runs, node results, generated assets and user content.
- Run/list/save/delete endpoints and scheduled workflow runner.

Some legacy UI choices and runtime node handlers are not aligned (for example, email is exposed in the builder but the inspected runtime does not show a corresponding working email branch). These must be verified individually rather than blindly copied.

## V2 baseline and parity gaps

| Area | Legacy capability | V2 baseline | Remaining work |
|---|---|---|---|
| Brand fields | Rich brand profile described above | Versioned JSON groups: identity, voice, audience, channels, guidelines; separate HTTPS assets | Define a lossless field mapping and validation contract; add brand detail/update/archive API; preserve every legacy field in snapshots |
| Brand history | Mutable legacy row | Immutable versions and campaign snapshots | Import/compatibility plan for existing brands; test updates do not rewrite past campaign snapshots |
| Production campaigns | Task planner, progress, assets, retry/pause/resume | Campaign, items, approvals, scheduled delivery, events | Map task/asset semantics and progress; support pause/resume/cancel/retry with safe state transitions |
| Social campaigns | Multi-platform campaign dates, strategy, creative requirements and generated posts | General campaign + channel content items | Represent start/end dates, selected channels, strategy/creative requirements, batch post generation and post-level editing |
| Social posts | Draft/ready/scheduled/published/failed/cancelled lifecycle, QA and analytics | Campaign items and delivery records | QA gate, edit/cancel/publish-now semantics, platform post metadata, analytics sync |
| Publishing | Existing connected-account adapters and durable legacy queue | V2 adapters, leases, idempotency and unknown-outcome protection | Provider-by-provider contract tests and credential/connected-account verification; never auto-retry uncertain publishes |
| User controls | Per-user enable/pause, platform toggles, quotas, pillar ratios, model preferences | Workflow activation/pause only | Port user settings and global emergency stop into v2; ensure pause blocks queued work |
| Workflow builder | Legacy node graph and context selection | Versioned definitions, manual/event/scheduled triggers | Add explicit migration for supported node types and reject unsupported types clearly |
| Workflow actions | Blog/image/video/social/voice/assistant/refinement; email offered in UI | condition, delay, generate_text, publish_social | Implement only after billing/provider contracts are verified; preserve credit gates and avoid duplicate charges |
| Workflow history | Runs, per-node results, assets, user content | Runs, step attempts and output payloads | Add run detail API and asset linkage; verify durable recovery after worker restart |
| Tenant security | User ownership checks in legacy routes | Tenant-scoped v2 queries and RLS | Cross-tenant negative tests for every endpoint, nested object and worker lookup |
| Data transition | Existing integer IDs and records in legacy tables | New UUID-keyed v2 tables | Build a read-only migration inventory and deterministic mapping; no destructive conversion |

## Phase 2 implementation order

1. **Brand compatibility:** document a canonical field schema, preserve the full legacy Brand profile in immutable versions, and add authenticated detail/update/archive endpoints.
2. **Campaign domain consolidation:** explicitly model production campaigns and social campaigns without losing task, asset, schedule, platform or post-level information.
3. **Social operations:** add user automation preferences, emergency pause, platform controls, post editing/cancellation and analytics contracts. Reuse existing connected-account infrastructure; do not duplicate OAuth tokens.
4. **Workflow parity:** add a compatibility mapper for legacy node definitions. Only expose executable actions whose provider, credit, idempotency and recovery behavior has been tested. Mark unsupported nodes as blocked with a clear reason.
5. **Migration rehearsal:** inventory legacy rows and associations; build deterministic import mapping and run it only against disposable test data.
6. **Verification:** unit, route, authorization, worker restart, concurrency, idempotency, provider-mock, billing and migration upgrade/downgrade tests.

## Phase 2 implementation update

The isolated v2 branch now includes the following campaign compatibility work:

- Production-planning tasks have their own durable records, priority, provider, input/result payloads, progress, lifecycle timestamps and validated state transitions.
- Campaign assets can be linked to a production task or social content item. External asset URLs are restricted to HTTPS.
- Campaign detail returns task progress, active task, task counts, assets, content items, delivery records and event history.
- Legacy campaign fields (business goal, target audience, tone, industry, project reference, social platforms, date range, content strategy and creative requirements) are retained in the v2 campaign brief. Campaign kind distinguishes production, social and general marketing campaigns.
- Social campaign content supports batch draft generation, post editing, explicit approval, per-item scheduling and cancellation. Generated content remains a draft until approved; generation does not publish automatically.
- Campaign pause/resume/cancel operations now have explicit state transitions. Resume creates a durable outbox job; cancellation stops pending tasks/items and queued campaign execution.
- The campaign runner respects per-item schedules and campaign-wide schedule gates, checks pause/cancel state between items, and re-queues future items with deduplicated outbox jobs. Production task campaigns are explicitly blocked from the social publishing runner until their dedicated executor is connected.
- Tenant-scoped social automation settings now cover enable/emergency pause, per-channel toggles, daily limits, optional posting hours/timezone, content pillar ratios, image/video generation switches, model preferences, monthly video budget and notifications. Global/per-channel pauses and daily quotas are enforced by the dispatcher. Posting-hour restrictions are enforced by the campaign runner in UTC when configured; an empty list means unrestricted. Workflow image/video actions respect media-generation switches. Workflow video generation checks the monthly budget and reserves capacity against other running/succeeded video steps while holding the tenant settings row lock. Model selection and notification delivery are still pending provider/notification contract integration.
- New campaign task/asset tables are included in the isolated Alembic migration and the Supabase RLS table list.

## Automation implementation update

The workflow v2 engine now also supports:
- Legacy-compatible manual, daily, weekly and monthly triggers. Recurring schedules use an explicit IANA timezone and local HH:MM time; weekly/monthly schedules validate their weekday/day-of-month settings.
- Durable recurring-run chaining: a successful scheduled run queues its next occurrence in the same transaction as run completion.
- Image, video, voice, AI-assistant and prompt-refinement actions, in addition to text generation and social publishing.
- Existing Afrigen image/video credit gates and charge functions are reused. External generation and publishing steps are marked outcome-unknown after worker loss and are not automatically replayed, preventing accidental duplicate provider charges or posts.
- Workflow run detail now exposes step status and persisted output payloads, including generated media URLs.

Explicitly not enabled:
- Blog generation: the legacy runtime explicitly reports that blog generation has been removed.
- Email notification: the legacy builder showed this option, but the inspected legacy runtime did not provide a functioning handler. It remains unavailable until a real provider/consent contract is implemented.
- Webhook triggers: still a legacy placeholder, not an executable v2 trigger.

### Remaining campaign work before parity sign-off

- Integrate model preferences with verified provider model-selection contracts, and implement publish/failure notification delivery with user consent and delivery tests.
- Add social publishing provider contract tests against mocked connected-account adapters, including media and provider-specific response handling.
- Preserve legacy social preferences during a non-destructive import; model selection and notification delivery remain unimplemented pending verified provider and notification contracts.
- Add admin reconciliation for external-action outcomes marked unknown, without automatic replays.
- Complete post-level QA/originality checks and analytics synchronization contracts.
- Build the v2 workflow editor and legacy workflow import mapper. The old builder does not collect a schedule time, so recurring imports must require an explicit timezone/time instead of silently guessing one.
- Build the v2 campaign/automation screens against the new APIs; the legacy UI is not yet cut over.
- Verify legacy campaign planner/executor task types and map each one to a supported v2 task handler; unsupported work must remain visibly blocked rather than silently omitted.
- Add API-level tests for campaign endpoints, tenant isolation, pause/cancel races and migration upgrade/downgrade on disposable PostgreSQL.

## Non-negotiable safety rules

- Do not modify or delete legacy tables or records during the rebuild.
- Do not change authentication, accounts, subscriptions, payment logic, connected-account OAuth or unrelated Afrigen features.
- Do not spend real AI/provider credits in CI.
- Do not automatically retry a social publish when the provider outcome is uncertain.
- Do not run the v2 migration against production.
- Do not merge or deploy without explicit user approval.
