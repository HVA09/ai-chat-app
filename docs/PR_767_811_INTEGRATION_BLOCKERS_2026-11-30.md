# PR #767 / #811 integration blockers — 2026-11-30

Status: read-only source audit and integration-gate record maintained on the PR #811 reconstruction branch. This update records verified GitHub state and a proposed migration-graph reconciliation. It does not authorize runtime activation, hosted changes, or application-code changes.

## Latest verified GitHub state

- Current `main` commit observed: `cb3cd2a985c8569661e9ba084ccdb4c6c5f5c833`.
- PR #811 head: `937562fcd29d299c66651872a65dc64b3a985d98`.
- PR #811: open, Draft, `mergeable=true`, `mergeable_state=clean` after CI completion; 56 commits ahead of current main and 0 behind.
- PR #811 checks on that exact head: 9/9 completed successfully, including backend, frontend, SDK, preview-builder, production-compose, CodeQL Python, CodeQL JavaScript/TypeScript, and synchronize.
- PR #767 head: `54c5ad9d019216ee0e793ca8dcd871c73f259018`.
- PR #767: open, Draft. Its PR metadata reports `mergeable=true` / `mergeable_state=clean`, but comparison against current main is diverged: 156 commits ahead and 37 behind.
- PR #767 checks on that exact head: 10/10 completed successfully, including backend, Playwright, frontend, SDK, preview-builder, production-compose, CodeQL Python, CodeQL JavaScript/TypeScript, and synchronize.

Successful CI establishes the health of the tested commits; it does not close source-level integration, migration, concurrency, or process-containment gates. GitHub mergeability metadata is not an acceptance decision.

## Verified references

- PR #811 branch: `fix/upload-processing-safe-reconstruction-20261130`.
- PR #767 branch: `fix/upload-lease-runtime-integration-20261123`.
- Main upload route blob: `04d46d4cd794882822baff1f4c9352d64d020365`.
- PR #767 upload route blob: `cea681e04893c6a15de9aca9715db40c5c7b265d`.
- PR #767 parser supervisor blob: `8ba1a2db6a679a0f6422d1b2692d4f5cbf6723d9`.

## Finding 1 — parser supervisor and worker are not wired into the upload route

Static inspection of `ai-backend/app/routers/files.py` on current main and PR #767 found that both upload routes still invoke synchronous `extract_text(destination, sniffed)`. The call is at line 515 on main and line 553 on PR #767.

The PR #767 branch adds `file_extraction_supervisor.py`, upload-processing job/worker/dispatcher modules, and tests. However:
- The inspected upload route still calls `extract_text` inline.
- The supervisor module's own header says the durable worker may call it, but the worker is not wired into a production broker, scheduler, or route.
- PR #811 does not modify `ai-backend/app/routers/files.py`; its durable parser-hold and resource-guard foundations therefore do not connect the real upload ingress path.

Consequence: the existence of a worker, supervisor, durable job model, or parser hold does not prove the actual ingress path uses them. The request still performs parser work inline.

Required acceptance:
- Define the ingress-to-job transition and make it the single authoritative upload-processing path.
- Commit durable ownership/hold state before materializing or exposing source bytes to a parser.
- Prove cancellation, retries, finalization, and cleanup use the same resource identity and serialization boundary.
- Add route-level regression tests proving synchronous parsing is not invoked by ingress after the job flow is adopted.

## Finding 2 — migration branches conflict and need an explicit merge node

Verified migration declarations:

| Branch | Revision | Down revision | Purpose |
|---|---|---|---|
| main | `0091_posthog_analytics_consent` | `0090_durable_file_read_leases` | Explicit PostHog consent fields |
| PR #767 | `0091_upload_processing_jobs` | `0090_durable_file_read_leases` | Durable upload-processing jobs |
| PR #767 | `0092_storage_profile_guard` | `0091_upload_processing_jobs` | Immutable storage-profile identity |
| PR #811 | `0092_resource_guards` | `0091_posthog_analytics_consent` | Hierarchical storage guards and parser holds |

The PR #767 and PR #811 migration branches both depend on storage-profile structures created before revision 0090. Their inspected 0092 migrations do not declare a dependency on each other's newly created tables. This suggests they can remain separate Alembic branches and be reconciled with a deliberate merge revision, rather than renaming revision IDs or forcing an artificial linear order.

### Proposed reconciliation — not yet implemented or validated

1. Preserve the unique 0091 revisions as parallel children of `0090_durable_file_read_leases`.
2. Preserve each branch's 0092 child with its existing dependency:
   - `0092_storage_profile_guard` follows `0091_upload_processing_jobs`.
   - `0092_resource_guards` follows `0091_posthog_analytics_consent`.
3. Add one explicit merge revision (candidate ID: `0093_merge_upload_jobs_and_resource_guards`) whose `down_revision` is the tuple:
   `("0092_storage_profile_guard", "0092_resource_guards")`.
4. Before accepting this graph, search every migration and application reference to affected revision IDs, then run Alembic graph checks and database tests in a disposable PostgreSQL environment.

This is a graph design proposal based on the inspected parent declarations and table dependencies; it is not proof that the full repository migration graph is valid.

Required acceptance:
- Reconcile every migration file against the current main graph, including downstream migrations and revision references.
- Validate `alembic heads`, `alembic history`, and upgrade from each supported baseline.
- Test the merge revision against a clean disposable PostgreSQL database and a representative upgraded baseline.
- Define and test downgrade policy; do not assume destructive downgrades are safe.
- No hosted migration is authorized.

## Finding 3 — cross-operation concurrency proof remains incomplete

PR #811 includes persistent storage resource guards, durable parser-hold records, admission functions, cleanup fencing, and tests. The durable-hold service requires callers to commit the hold before source materialization; it intentionally does not release holds without separately implemented and verified containment proof.

The inspected tests do not yet establish the full independent-session race matrix for:
- parser admission versus file cleanup;
- parser admission versus namespace/prefix cleanup;
- upload finalization versus account deletion;
- cleanup claim/reclaim versus stale worker completion.

Required acceptance: add PostgreSQL integration tests with independent sessions and explicit barriers, asserting exactly one safe outcome for each race and proving stale generations cannot finalize.

## Finding 4 — process-tree containment is not established

The inspected supervisor uses multiprocessing spawn, Linux `PR_SET_PDEATHSIG`, bounded direct-child termination, and direct-child exit verification. Those controls do not prove every descendant has stopped accessing the source.

Required acceptance:
- Validate an enforceable per-job boundary (for example cgroup v2 with required delegation, or an equivalent dedicated container boundary) in a disposable Linux environment.
- Demonstrate termination and an empty containment boundary after supervisor/child failure, including a deliberate descendant process.
- Bind evidence to host/boot/job identity.
- Retain unresolved holds when containment evidence is absent or ambiguous.
- Do not assume Render supports the required cgroup permissions.

## Current decision

- PR #811 has 9/9 successful checks on head `937562fcd29d299c66651872a65dc64b3a985d98`, but remains Draft and is not accepted for merge because upload-route integration, migration validation, concurrency, and process-containment gates remain open.
- PR #767 has 10/10 successful checks on head `54c5ad9d019216ee0e793ca8dcd871c73f259018`, but remains Draft and is 37 commits behind current main. Its upload route still invokes synchronous extraction, and the same migration/containment gates remain open.
- Keep broker consumers, dispatcher, scheduler, reconciler, workers, parser dispatch, and cleanup runtime inactive.
- No application code, hosted database, storage, secrets, Render, Supabase, or Upstash changes were made in this audit. This document-only update does not change runtime behavior.
- Do not merge either PR until every required acceptance item is evidenced and independently reviewed.
