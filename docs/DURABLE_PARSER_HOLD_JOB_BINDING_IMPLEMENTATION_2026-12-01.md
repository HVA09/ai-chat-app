# Durable parser hold ↔ processing job binding — 2026-12-01

## Scope

Implementation checkpoint on `integration/upload-durable-hold-20261130`. This change is limited to binding parser holds to persisted extraction jobs and verifying the requested source object/namespace. It does not activate upload processing, parser workers, dispatch, cleanup, hosted migrations, or deployment.

## Changes committed

Implementation code commit: `02591bc2ea6cd68941419fe0b83a4dc5ae8696bc`

- `ai-backend/app/models/storage_resource_guard.py`
  - Added a nullable restrictive foreign key from `durable_parser_holds.processing_job_id` to `upload_processing_jobs.id`.
  - Added an index for processing-job lookups.
  - Kept the field nullable for legacy/unbound rows; new admission service calls now require a real job.
- `ai-backend/app/services/durable_parser_holds.py`
  - Rejects a missing/nonexistent job.
  - Requires the job stage to be `extract`.
  - Verifies that the job's lease owns the exact object key and that the namespace matches the lease owner's `users/{id}/` prefix.
  - Performs these checks before creating or locking storage guards.
- `ai-backend/tests/test_durable_parser_holds.py`
  - Replaced synthetic job IDs with real User, UploadLease, and UploadProcessingJob rows.
  - Uses separate persisted extraction revisions for the shared-object concurrency case.
  - Adds missing-job and mismatched-object rejection coverage.
- `ai-backend/migrations/versions/0094_durable_parser_hold_job_fk.py`
  - Adds an orphan-reference audit that aborts migration rather than silently rewriting old IDs.
  - Adds the FK with `ON DELETE RESTRICT` and the lookup index.
  - Downgrade removes the FK and index only.

## Verification status

- The branch and PR #813 head match the latest commit above.
- GitHub Actions were triggered for the implementation commit:
  - CI run: `46606147093`
  - CodeQL run: `46606147065`
  - Playwright E2E run: `46606147169`
- At the time of this checkpoint, CI had not yet published its jobs; CodeQL and Playwright were still running. No green result is claimed for this commit.
- Earlier successful CI for `71036ed0` does not validate these new changes.

## Remaining limitations

1. The service verifies job → lease → object key and user namespace, but it does not yet validate the storage profile against a finalized FileAttachment row.
2. Holds still lack the full preparing → active → unresolved → verified-release/recovery lifecycle.
3. There is no authenticated process-tree containment proof or verified release API.
4. The upload route and worker still do not acquire/hold this durable hold through parser lifetime.
5. Cleanup-vs-admission and account-deletion race coverage remains incomplete.
6. The migration has only CI disposable-database authorization; no hosted database migration is authorized or performed.

## Safety decision

PR #813 remains Draft and must not merge until the new-head CI, migration graph/upgrade/downgrade checks, source identity binding, parser-hold lifecycle, process containment, and cleanup race acceptance gates are independently satisfied. No main branch changes, hosted migrations, deployments, worker activation, or cleanup runtime changes were made.


## Follow-up CI diagnosis and correction

- E2E on the prior documentation/code head `64d636bad8088a85485c1de1f6f7ecd3e21d86d2` failed during the disposable PostgreSQL migration step, before backend/browser tests could run.
- Root cause from the workflow log: PostgreSQL's 63-character identifier limit rejected the FK name `fk_durable_parser_holds_processing_job_id_upload_processing_jobs`.
- Corrected the migration to use the shorter stable constraint name `fk_durable_parser_holds_job_id` in both upgrade and downgrade.
- Fix commit: `5a8362003897e871a1a67aaf884e57871853c214`.
- CI, CodeQL, and Playwright were re-triggered for the fix commit. Their final conclusions were still pending at the time this note was written; no passing result is claimed yet.
