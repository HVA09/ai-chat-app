# PR #767 / #811 integration blockers — 2026-11-30

Status: read-only source audit recorded on the PR #811 reconstruction branch. No runtime, hosted service, or application-code change is authorized by this note.

## Verified references

- PR #811: `fix/upload-processing-safe-reconstruction-20261130`
- Audited PR #811 head at review time: `e409df9e2e862ec7e633ece8462b9a8a1fb2ff71`
- PR #767 branch: `fix/upload-lease-runtime-integration-20261123`
- Current main commit observed during comparison: `cb3cd2a985c8569661e9ba084ccdb4c6c5f5c833`
- PR #767 branch comparison against main: diverged; 156 commits ahead and 37 behind. GitHub's PR-level `mergeable` flag alone must not be interpreted as a clean or accepted integration state.

## Finding 1 — parser supervisor and worker are not wired into the upload route

Static inspection of `ai-backend/app/routers/files.py` on both current main and PR #767 branch found the upload route still invokes synchronous `extract_text(destination, sniffed)`.

The PR #767 branch adds `file_extraction_supervisor.py`, upload-processing job/worker/dispatcher modules, and tests, but the upload route excerpt inspected does not call `extract_text_isolated` or enqueue/dispatch an upload-processing job. Repository code search on default branch also did not find an active integration point.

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

These are distinct migration IDs at the same numeric positions and create competing revision branches if naively combined. Do not solve this by renaming IDs without rebuilding and validating the complete Alembic graph.

Required acceptance:
- Reconcile all migration files against the current main graph.
- Produce one intentional, linear or explicitly branched Alembic graph with unique revision identifiers and correct dependencies.
- Validate `alembic heads`, `alembic history`, upgrade from the supported baseline, and downgrade policy in a disposable database.
- No hosted migration is authorized.

## Finding 3 — PR #811 provides foundations, not complete cross-operation proof

PR #811 includes persistent storage resource guards, durable parser-hold records, admission functions, cleanup fencing, and tests. Its own PR description states parser admission and cleanup are not wired into these records yet.

The inspected tests cover independent-session concurrent admissions and several cleanup/admission state transitions. They do not yet establish the full independent-session race matrix for:
- parser admission versus file cleanup;
- parser admission versus namespace/prefix cleanup;
- upload finalization versus account deletion;
- cleanup claim/reclaim versus stale worker completion.

Required acceptance: add PostgreSQL integration tests with independent sessions and explicit barriers, asserting exactly one safe outcome for each race and proving stale generations cannot finalize.

## Finding 4 — process-tree containment is not established

The PR #767 supervisor uses spawn, Linux `PR_SET_PDEATHSIG`, bounded direct-child termination, and direct-child exit verification. The PR #811 containment decision correctly records that these do not prove every descendant has stopped accessing the source.

Required acceptance:
- Validate an enforceable per-job boundary (for example cgroup v2 with required delegation, or an equivalent dedicated container boundary) in a disposable Linux environment.
- Demonstrate termination and an empty containment boundary after supervisor/child failure, including a deliberate descendant process.
- Bind evidence to host/boot/job identity.
- Retain unresolved holds when containment evidence is absent or ambiguous.
- Do not assume Render supports the required cgroup permissions.

## Current decision

- PR #811 remains Draft and not merge-ready despite successful CI and CodeQL on the audited head.
- PR #767 remains Draft and not merge-ready.
- Keep broker consumers, dispatcher, scheduler, reconciler, workers, parser dispatch, and cleanup runtime inactive.
- No application code, hosted database, storage, secrets, Render, Supabase, or Upstash changes were made for this audit.
