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


## Implemented v2 surface

- Authenticated API namespace: `/api/v2/marketing`
- Brand endpoints: create/list, immutable version creation, asset create/list.
- Campaign endpoints: create/list, AI copy generation, item approval, campaign approval, schedule and queue execution.
- Automation endpoints: create/list, activate, manual run; campaign approval/completion events enqueue subscribed workflows.
- Workflow actions currently implemented: condition guards, durable delay, AI text generation and social publishing through registered existing provider adapters.
- Dedicated worker entrypoint: `python -m marketing_engines.worker`
- New schema migration: `migrations/versions/mktv2_20261210_create_marketing_engines_v2.py`

## Worker deployment contract

Deploy the worker as a separate background process only after the v2 migration has been reviewed and applied to a non-production database. The web process and worker share the same application configuration and database. Configure provider credentials exactly as required by the existing connected-account adapters. Do not run a second copy of legacy marketing schedulers as a substitute for the v2 worker.

The worker currently wires existing social publisher adapters and workflow text/social actions. Email, WhatsApp, website publishing, image generation and external webhook actions are deliberately not exposed as executable workflow steps until their consent, billing, security and provider contracts are implemented and tested.

## Verification state

A draft pull request exists for CI/review. No CI workflow run was returned by GitHub for the branch head at the time of this update; tests have been authored but are not yet reported as passing. No production migration, deployment, merge or legacy cutover has been performed.


## Safety and recovery behavior

- Campaign publication attempts are persisted separately from campaign content. A failed or uncertain delivery is not automatically reposted. A retry requires an explicit `confirmed_not_published=true` acknowledgement through the campaign item retry endpoint.
- If a worker lease expires after publication has started, the delivery is marked `unknown` and requires reconciliation rather than risking a duplicate post.
- Workflow social-publishing steps use the same fail-closed principle: a worker crash during a social side effect is marked as an unknown outcome, not blindly replayed.
- Text-generation and internal workflow steps may be retried through the durable outbox; external side effects are not blindly replayed.
- Scheduled workflows are one-time, timezone-aware schedules. Campaign approval/completion events can trigger active workflows. Pausing a workflow blocks queued runs from starting.
