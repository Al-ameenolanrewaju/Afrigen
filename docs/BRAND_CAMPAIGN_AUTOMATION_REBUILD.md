# Brand, Campaign & Automation Engine Rebuild

Status: Phase 1 — isolated foundation
Target: replace the current Brand, Campaign and Automation implementations after verified migration and explicit approval.

## Safety boundaries
- This branch is isolated from `main`.
- Existing production routes, tables, jobs, workers, integrations and user data remain untouched during development.
- No production deployment, database migration against production, data deletion, route cutover or merge is authorized by this work.
- New tables use a `v2_` namespace until a reviewed cutover plan is approved.
- Existing authentication, billing, subscription, credit ledger, connected social accounts and provider credentials remain owned by their existing platform services.

## Architecture
Three domain packages, one shared execution foundation:

- `brand_engine`: tenant-scoped brand profiles, versioned identity settings, voice rules, asset references, social destinations and immutable campaign snapshots.
- `campaign_engine`: campaign lifecycle, audience/channel configuration, content briefs, approval gates, schedules, campaign items, delivery attempts and analytics events.
- `automation_engine`: versioned workflow definitions, typed triggers/conditions/actions, durable runs, step attempts, leases, retry policies, idempotency keys and audit events.
- `marketing_platform`: shared contracts, authorization helpers, outbox, queue interfaces, clock and observability primitives.

## Domain invariants
1. Every record is tenant-owned and every lookup is scoped by authenticated user/tenant.
2. Campaigns snapshot the selected brand version; later brand edits do not silently mutate active campaigns.
3. Drafting never implies approval, scheduling never implies publishing, and publishing requires an explicit policy/approval decision.
4. All external side effects use stable idempotency keys and durable attempt records.
5. Jobs are claimed with database-backed leases; workers can recover expired leases safely.
6. Retries are bounded, classified, observable and never repeat a successful side effect.
7. Credit reservation/charge/refund is delegated to the existing credit service through an explicit adapter; retries cannot charge twice.
8. User-facing state is derived from persisted domain state, not in-memory scheduler state.
9. All timestamps are timezone-aware UTC.
10. Destructive schema/data changes require a separate migration and rollback review.

## Initial data model (new tables only)
- `v2_brands`, `v2_brand_versions`, `v2_brand_assets`
- `v2_campaigns`, `v2_campaign_items`, `v2_campaign_approvals`, `v2_campaign_deliveries`, `v2_campaign_events`
- `v2_workflows`, `v2_workflow_versions`, `v2_workflow_runs`, `v2_workflow_steps`, `v2_workflow_step_attempts`, `v2_job_outbox`

Use UUID primary identifiers, indexed tenant IDs, JSONB for versioned structured configuration, check constraints for state, and uniqueness constraints for idempotency.

## Delivery phases
1. Repository audit and architecture contracts.
2. Domain models and database constraints.
3. Brand service and API.
4. Campaign service and API.
5. Durable automation runner and worker.
6. Adapters to existing AI, media, credit, email and social providers.
7. Unit, integration, concurrency, retry, tenant-isolation and migration tests.
8. Shadow-mode verification and cutover plan.
9. Deployment and production cutover only after explicit approval.

## Out of scope
- No changes to Educational Studio, Movie Studio, other AI generation products or unrelated Afrigen services.
- No redesign of unrelated UI.
- No automatic social posting without the user's existing approval preferences.
- No merge to main or production deploy without explicit permission.
