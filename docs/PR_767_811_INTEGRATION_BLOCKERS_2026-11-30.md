# PR #767 / #811 integration blockers — 2026-11-30

Status: read-only source audit and integration-gate record on the PR #811 reconstruction branch. No runtime, hosted service, or application-code change is authorized by this note.

## Latest verified GitHub state

- PR #811 head: `3b6f98983d93c23f6013661600cceaa8c0071100`.
- PR #811: open, Draft, GitHub `mergeable=true`, `mergeable_state=clean`; 55 commits ahead of main and 0 behind at the comparison point.
- PR #811 checks on that exact head: 9/9 completed successfully — backend, frontend, SDK, preview-builder, production-compose, CodeQL Python, CodeQL JavaScript/TypeScript, synchronize, and CodeQL aggregate.
- PR #767 head: `54c5ad9d019216ee0e793ca8dcd871c73f259018`.
- PR #767: open, Draft, GitHub `mergeable=true`, `mergeable_state=clean` at the PR metadata endpoint; comparison against current main is diverged, 156 commits ahead and 37 behind. The PR metadata flag is not evidence that the branch is current or accepted.
- No inline review threads were returned for either PR at the time of this audit.

Successful CI establishes the health of the tested commit; it does not close the source-level integration, migration, concurrency, or containment gates below.

## Verified references

- Current main commit observed during comparison: `cb3cd2a985c8569661e9ba084ccdb4c6c5f5c833`.
- PR #811 branch: `fix/upload-processing-safe-reconstruction-20261130`.
- PR #767 branch: `fix/upload-lease-runtime-integration-20261123`.

## Finding 1 — parser supervisor and worker are not wired into the upload route

Static inspection of `ai-backend/app/routers/files.py` on current main (blob `04d46d4cd794882822baff1f4c9352d64d020365`) and the PR #767 branch (blob `cea681e04893c6a15de9aca9715db40c5c7b265d`) found the upload route still invokes synchronous `extract_text(destination, sniffed)`. On current main this call is at line 515.

The PR #767 branch adds `file_extraction_supervisor.py`, upload-processing job/worker/dispatcher modules, and tests, but the upload route excerpt inspected does not call `extract_text_isolated` or enqueue/dispatch an upload-processing job. The route therefore remains an inline parser path.

Consequence: the presence of a worker, supervisor, or durable job model does not prove the real ingress path uses them. The upload request still performs parser work inline, after writing the managed object.

Required acceptance:
- Identify the intended ingress-to-job transition and make it the single authoritative path.
- Commit durable ownership/hold state before materializing or exposing source bytes to a parser.
- Prove cancellation, retries, finalization, and cleanup use the same resource identity and serialization boundary.
- Add route-level regression tests proving synchronous parsing is not invoked in the ingress path once the job flow is adopted.

## Finding 2 — migration identifiers collide across main, PR #767, and PR #811

Observed migration declarations:

- Current main: revision `0091_posthog_analytics_consent`, down revision `0090_durable_file_read_leases`.
- PR #767: revision `0091_upload_processing_jobs`, down revision `0090_durable_file_read_leases`.
- PR #767: revision `0092_storage_profile_guard`, down revision `0091_upload_processing_jobs`.
- PR #811: revision `0092_resource_guards`, down revision `0091_posthog_analytics_consent`.

The current main migration file was verified at blob `be62069ffa5851b8e2a1d5fa085a5a77f644d3fb`; PR #767 migration blobs were `c3f2e21dcd8560216b243d7f142363a79ccc18d7` and `5a98443805d3d056bf20d447cdea4f200ac6278b`; PR #811 migration blob was `17aeaf38da7a3abc5fe89badc329789b84564306`.

These are distinct migration IDs at the same numeric positions and create competing revision branches if naively combined. Do not solve this by renaming IDs without rebuilding and validating the complete Alembic graph.

Required acceptance:
- Reconcile all migration files against the current main graph, including every downstream migration and any references to the affected revision IDs.
- Produce one intentional, linear or explicitly branched Alembic graph with unique revision identifiers and correct dependencies.
- Validate `alembic heads`, `alembic history`, upgrade from each supported baseline, and the downgrade policy in a disposable PostgreSQL database.
- No hosted migration is authorized.

## Finding 3 — PR #811 provides foundations, not complete cross-operation proof

PR #811 includes persistent storage resource guards, durable parser-hold records, admission functions, cleanup fencing, and tests. The durable-hold service explicitly requires callers to commit the hold before source materialization; it intentionally does not release holds because release requires separately implemented and verified containment proof.

The inspected tests do not yet establish the full independent-session race matrix for:
- parser admission versus file cleanup;
- parser admission versus namespace/prefix cleanup;
- upload finalization versus account deletion;
- cleanup claim/reclaim versus stale worker completion.

Required acceptance: add PostgreSQL integration tests with independent sessions and explicit barriers, asserting exactly one safe outcome for each race and proving stale generations cannot finalize.

## Finding 4 — process-tree containment is not established

The PR #811 containment decision records that the existing isolated parser implementation uses spawn, Linux `PR_SET_PDEATHSIG`, bounded direct-child termination, and direct-child exit verification. These do not prove every descendant has stopped accessing the source.

Required acceptance:
- Validate an enforceable per-job boundary (for example cgroup v2 with required delegation, or an equivalent dedicated container boundary) in a disposable Linux environment.
- Demonstrate termination and an empty containment boundary after supervisor/child failure, including a deliberate descendant process.
- Bind evidence to host/boot/job identity.
- Retain unresolved holds when containment evidence is absent or ambiguous.
- Do not assume Render supports the required cgroup permissions.

## Current decision

- PR #811 has 9/9 successful checks on its current audited head, but remains Draft and is not accepted for merge because the integration, migration, concurrency, and containment gates remain open.
- PR #767 remains Draft; its branch is 37 commits behind and 156 commits ahead of current main, and the same integration/migration/containment gates remain open.
- Keep broker consumers, dispatcher, scheduler, reconciler, workers, parser dispatch, and cleanup runtime inactive.
- No application code, hosted database, storage, secrets, Render, Supabase, or Upstash changes were made for this audit.
- Do not merge either PR until every required acceptance item is evidenced and independently reviewed.
