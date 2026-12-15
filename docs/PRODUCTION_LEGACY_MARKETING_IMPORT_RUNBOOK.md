# Production Runbook: Legacy Brand, Campaign & Automation Import

**Status:** Preparation only — not an authorization to run production changes.  
**Code baseline:** `main` after PR #131; importer and import-ledger migration are included.  
**Production migration/import:** NOT RUN.  
**Scope:** Legacy Brand, production Campaign, Social Campaign/Post, and Automation/Workflow data only. Educational Studio, Movie Studio, video generation, billing, and unrelated services are out of scope.

## 1. Non-negotiable safety gates

Do not begin the production migration or import until the owner explicitly approves that specific operation.

- Keep the legacy tables and records intact. The importer is additive; it must not update or delete legacy source rows.
- Never bulk-assign unowned workflows to a customer. The previously inspected production snapshot showed 20 workflows without a tenant owner, with 45 runs and 141 workflow assets. These and their dependent history must remain excluded until ownership is proven from authoritative records.
- Import one tenant at a time. Do not run the endpoint as an administrator against another user's tenant.
- Do not enable imported workflows, schedules, social delivery, or any publisher/outbox processing as part of the import.
- Do not manually create delivery/outbox rows or replay historical tasks/posts.
- Do not run the Alembic downgrade as an import rollback. The downgrade drops the import ledger and can destroy the evidence needed for reconciliation.
- If any gate fails, stop. Do not “fix forward” against production without a reviewed plan and explicit approval.

## 2. What the importer does

The authenticated endpoint is `POST /api/v2/marketing/legacy-import/import` and requires JSON `{"confirm": true}`. It imports only the currently authenticated user's tenant. The read-only preview is `GET /api/v2/marketing/legacy-import/preview`.

The importer runs one tenant's work inside the request's database transaction and uses a unique ledger key of tenant + source table + source ID to make repeat requests idempotent.

| Source records | Import treatment |
|---|---|
| Legacy Brands | Create v2 brand and initial immutable version; retain full legacy field snapshot. HTTPS logo/cover URLs are referenced as brand assets. |
| Production Campaigns | Create v2 campaigns marked `campaign_type=production`, initially draft. |
| Production Tasks | Map to v2 tasks; legacy `running` is parked as `paused` so work cannot resume automatically. |
| Production Assets | Map to v2 campaign assets. |
| Social Campaigns | Create separate v2 campaigns marked `campaign_type=social`, initially draft. |
| Social Posts | Preserve published/failed/cancelled history; non-terminal/scheduled work is imported as draft with no active schedule. No post is sent. |
| Compatible Workflows | Only supported manual-trigger workflows with valid prompt inputs are imported, always as draft. |
| Unsupported workflows | Record as `review_required`; do not activate or schedule them. |
| Workflow tasks, runs and assets | Preserve as `snapshot_only` history. They are not replayed. |

No publishing delivery or outbox job should be created by the importer. The import response should report that no posts were published and no workflows were started.

## 3. Previously observed production data — reference only

The following counts came from an earlier read-only production inspection. They are **not a current preflight** and must be refreshed immediately before any approved migration/import.

| Record type | Earlier observed count |
|---|---:|
| Brands | 0 |
| Production campaigns | 2 |
| Production tasks | 18 |
| Production assets | 2 |
| Social campaigns | 0 |
| Social posts | 41 |
| Workflows | 21 |
| Workflow tasks | 1 |
| Workflow runs | 45 |
| Workflow assets | 141 |

Earlier social-post status breakdown: 12 published, 26 failed, and 3 in processing/ready/uploaded-to-inbox states. Earlier workflow ownership inspection found one tenant-owned workflow and 20 workflows with no tenant owner; the 20 unowned workflows had 45 associated runs and 141 associated assets. Recheck all figures and relationships against the live database before relying on them.

**Ownership rule:** the 20 previously unowned workflows, and their associated runs/tasks/assets, are not part of any tenant import. Do not infer ownership from names, email addresses, workflow contents, timestamps, or proximity to other records.

## 4. Preflight checklist (read-only until approval)

### A. Release and application
- [ ] Confirm the exact deployed application commit and that it contains the merged PR #131 changes.
- [ ] Confirm the app and worker processes are healthy and the v2 import routes are present.
- [ ] Confirm the production Alembic current revision and that there is one expected migration head.
- [ ] Confirm no unrelated code or schema changes are bundled into this release.
- [ ] Confirm the deployed importer code matches the reviewed source commit.

### B. Database protection
- [ ] Take a provider-supported, restorable point-in-time backup/snapshot of the production database.
- [ ] Record backup identifier, timestamp, retention, and a successful restore-validation result in a separate staging environment.
- [ ] Record the current Alembic revision and baseline row counts for every source and target table.
- [ ] Verify available storage, connection capacity, and maintenance window.
- [ ] Confirm the migration can be applied without dropping or rewriting legacy tables.
- [ ] Do not expose service-role credentials in logs, tickets, or client-side code.

### C. Fresh ownership and data inventory
- [ ] Re-run read-only counts by tenant for brands, production campaigns/tasks/assets, social campaigns/posts, workflows/tasks/runs/assets.
- [ ] Re-run orphan and ownership checks for every child table.
- [ ] List all unowned workflows separately; exclude them and all dependent history.
- [ ] Recheck social post statuses, scheduled timestamps, remote IDs, and campaign parent links.
- [ ] Check for duplicate source IDs, missing parents, invalid foreign keys, and unexpected null tenant IDs.
- [ ] Save a timestamped, access-controlled preflight report.

### D. Outbound side-effect protection
- [ ] Confirm no import path invokes providers, social publishers, billing/credit deduction, or workflow execution.
- [ ] Confirm imported workflows remain draft and no scheduled triggers are registered.
- [ ] Confirm no delivery/outbox rows are created by the importer.
- [ ] Agree an operational pause/monitoring plan for outbound workers during the migration window if required by the release operator.
- [ ] Ensure no operator will manually replay old scheduled or failed posts during the import.

## 5. Migration and tenant import sequence (only after explicit approval)

1. Announce the approved maintenance window and freeze unrelated schema/data changes.
2. Reconfirm the backup and preflight report. If either is missing or stale, stop.
3. Apply only the approved Alembic upgrade to add the import ledger. Do not run a downgrade.
4. Verify the ledger exists, its unique constraint is present, PostgreSQL RLS is enabled, and access is restricted as intended.
5. Run the read-only preview for the first approved tenant. Compare every category and review-required reason with the signed-off preflight.
6. Obtain confirmation that the preview is the intended tenant and expected record set.
7. Invoke the tenant-scoped import endpoint once for that tenant.
8. Capture the complete response and immediately run read-only reconciliation.
9. Verify imported counts, ledger counts, source fingerprints, parent/child links, and the exact target records.
10. Verify there are zero import-created delivery/outbox jobs, zero workflow runs, zero provider submissions, and zero posts published.
11. Confirm legacy source rows are unchanged by comparing their pre-import and post-import counts/fingerprints.
12. Only after the first tenant passes every check may the operator seek approval to continue with the next tenant. Repeat one tenant at a time.
13. Keep imported workflows disabled/draft and social publishing paused until a separate parity review and explicit activation approval.

**Do not automate a loop over all tenant IDs.** Each tenant is a separate approval and verification checkpoint.

## 6. Per-tenant acceptance criteria

A tenant import is accepted only when all conditions below pass:

- Preview counts match the approved tenant inventory.
- Every imported source row has exactly one import-ledger mapping.
- No source row is mapped to a target owned by another tenant.
- No source row changed or disappeared.
- Every campaign item/task/asset points to the correct imported parent.
- Production and social campaigns remain distinct by campaign type.
- Historical published posts remain history; scheduled/unresolved posts are drafts with no active schedule.
- Imported workflows are drafts; unsupported workflows are clearly marked for review.
- Workflow execution history is snapshot-only and no run is created.
- No delivery/outbox row, external post, provider call, or credit charge was created by the import.
- Reconciliation reports no unexplained pending rows, source drift, missing sources, or ownership ambiguity.
- A second import attempt produces no duplicate target records.

Any discrepancy means the tenant is not accepted. Stop before importing another tenant.

## 7. Rollback and recovery

### Before migration
- If the backup cannot be restored or the preflight is inconsistent, do not migrate.
- No production data has been changed by this preparation document.

### Migration-only failure (before any tenant import)
- Stop application rollout/import activity.
- Preserve logs and the database state.
- Do not drop the ledger table as an improvised rollback.
- Have the database owner and release operator choose either a tested forward repair or a provider-supported restore to the pre-migration snapshot. Restore only with explicit approval because it can discard unrelated writes made after the snapshot.

### Import failure or incorrect tenant data
- Stop all further tenant imports and keep outbound automation/publishing disabled.
- Preserve the import ledger, source snapshots, request/worker logs, and before/after counts.
- Do not delete target rows by broad tenant filters and do not remove ledger rows first.
- Determine whether the transaction rolled back. If it committed, prepare a reviewed, tenant-scoped compensation script from the ledger mappings. It must delete only records created by this import, in verified child-before-parent order, and only if they have not been edited or referenced by later user activity.
- If any imported target has been edited, linked, or used after import, do not automatically delete it; reconcile manually or restore from the approved backup under change control.
- Re-run reconciliation after compensation and confirm legacy source rows remain untouched.
- Because the importer must not perform external side effects, external post/provider refunds should not be necessary. If logs show any external side effect, stop and investigate separately; do not assume the database rollback reverses it.

### Important limitation
The migration's Alembic downgrade removes the import ledger. It is not a safe operational rollback after import. Preserve the ledger for audit/reconciliation. A full database restore is a last-resort recovery operation and may discard unrelated production changes.

## 8. Go / no-go decision

**GO only when:** explicit owner approval is recorded for the migration and the specific tenant import; restorable backup is verified; live inventory and ownership checks are signed off; deployed code is pinned; outbound side effects are controlled; and the first tenant's preview is approved.

**NO-GO when:** backup/restore is unverified; tenant ownership is ambiguous; source counts drift unexpectedly; there are multiple migration heads; the deployed code differs from reviewed code; any workflow/post can execute during import; reconciliation is unavailable; or any import-created delivery/outbox/provider activity is detected.

## 9. Current execution status

- PR #131: merged to `main`.
- CI suite and disposable PostgreSQL importer rehearsal: passed on the merged source commit.
- Production migration: **not run**.
- Production import: **not run**.
- Production database: **not intentionally modified by this runbook preparation**.
- Unowned workflow records: **excluded pending authoritative ownership proof**.

This document is an operational checklist, not an authorization. Obtain explicit approval before each production migration/import step.
