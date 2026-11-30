# Upload route and durable parser-hold integration audit — 2026-11-30

Status: source-only audit and proposed implementation contract. This branch is an isolated audit branch created from PR #811's latest reviewed commit. No application code, migration, runtime, hosted service, or original PR #767 branch was changed.

## Exact source findings

### 1. Upload ingress still performs parsing synchronously

On the PR #811 reconstruction head, `ai-backend/app/routers/files.py` still:
- calls `extract_text(destination, sniffed)` in the HTTP upload request;
- stores `extracted_text` in the `FileAttachment` row;
- commits the attachment, then performs chunk indexing/embedding work in the request path.

PR #767's upload route has the same synchronous extraction call. PR #811 does not change this route.

### 2. The PR #767 worker is not safe to connect as-is

The worker module is explicitly documented as not wired to an API route, broker consumer, scheduler, or application startup. Its extraction flow uses `leased_materialize_file()`.

On the PR #811 reconstruction head, `leased_materialize_file()` always calls `release_file_read_lease(lease_id)` in its `finally` block, including when an exception escapes the parser context. The read lease is time-bounded and expired leases are pruned. It is not a durable parser hold.

The PR #767 worker imports `PreserveMaterializedFile` and preserves the processing claim on that exception, but the context manager's unconditional read-lease release is independent of the job claim. Therefore the worker's current preservation path does not establish the durable source-protection contract required when a parser may still be reading a materialized file.

### 3. PR #811 durable hold foundation is not connected to the worker or upload route

`acquire_durable_parser_hold()` creates a non-expiring `preparing` hold under namespace/object guard locks. Its module contract requires the caller to commit that hold before materializing or exposing source bytes to a parser.

However, the PR #811 upload route does not call this function, and the PR #767 worker does not call it either. No durable hold is currently established by the actual upload ingress or extraction execution path.

### 4. Cleanup fencing also needs end-to-end call-site proof

PR #811 contains `begin_storage_cleanup()` and `mark_storage_cleanup_complete()`, but the presence of these helpers alone does not prove every physical deletion path invokes them. Before integration, trace both per-file cleanup and user-prefix cleanup call sites and prove that each commits the guard transition before physical storage I/O, then finalizes only with the exact generation/token.

## Cleanup call-site verification update

A follow-up trace of the PR #811 reconstruction branch confirms that the durable storage-cleanup outbox worker does invoke `begin_storage_cleanup()` and commits the returned fence before physical deletion for both:
- per-object `delete_file` cleanup; and
- user-prefix `delete_user_prefix` cleanup.

After successful physical deletion, it calls `mark_storage_cleanup_complete()` with the exact fence. The worker also defers on active durable parser holds, active read leases, and competing cleanup fences. This is positive evidence for the attachment/account-retention cleanup-outbox path.

The separate `cleanup_unfinalized_upload()` route helper uses `upload_cleanup_intents` and directly deletes an object after persisting its intent. Its current call sites are pre-attachment-finalization failure paths; the helper returns immediately once `attachment_committed` is true. The eventual async cutover must preserve that invariant: no parser may start until attachment + job + durable hold are committed, so pre-finalization cleanup cannot race a parser. Do not silently reuse this direct-delete helper for a committed attachment.

## Required integration architecture

Do not wire the current worker directly into ingress. First implement and test a single authoritative transaction contract:

1. Upload bytes are stored under a canonical immutable storage identity (profile, bucket/provider identity, namespace, object key). Do not reconstruct identity later from whichever storage profile is currently active.
2. Under the existing owner/lease lock order, create/finalize the attachment and durable extraction job atomically. The job must have a stable idempotency key and a defined attachment/lease lifecycle.
3. In a short database transaction, lock namespace then object guard, verify both are active, create a non-expiring parser hold bound to the exact object identity and job/generation, and commit it.
4. Only after that commit may the worker materialize bytes or launch a parser. A missing/ambiguous identity, database error, or guard conflict must fail closed and prevent parser start.
5. The parser containment boundary must be established before source access. Do not release the durable hold based on worker lease expiry, timeout, PID absence, direct-child exit, or ordinary exception handling.
6. On verified containment completion, release the exact hold using a generation/token-fenced transaction. If containment cannot be proven, keep the hold unresolved indefinitely pending audited recovery.
7. File cleanup and namespace/prefix cleanup must acquire the same namespace/object locks, reject blocking holds, commit their deleting fence before external storage deletion, and finalize only with the exact cleanup generation/token.
8. Extraction and indexing must be separate durable stages. The upload HTTP response must not wait for extraction, embeddings, or indexing after cutover.

## Mandatory regression and concurrency tests

- Route-level test proves upload ingress never calls `extract_text` or embedding/indexing synchronously after cutover.
- Attachment finalization and job creation are atomic; rollback leaves no dispatchable job and triggers safe cleanup intent.
- Duplicate upload/job delivery is idempotent.
- Durable hold is committed before any storage materialization or parser process creation.
- Hold-store unavailable or namespace/object guard non-active: parser is not started.
- A parser preservation/uncertain-stop outcome leaves the durable hold blocking both object and prefix deletion, even when the read lease is released or expires.
- Attachment/user metadata deletion does not cascade away the durable hold.
- Independent PostgreSQL sessions race parser admission against object cleanup and namespace cleanup with explicit barriers; only one serialized outcome wins.
- Cleanup claim/reclaim and stale parser/worker completion cannot cross generations or release a newer hold.
- Verified containment evidence is bound to host instance, boot identity, job identity, containment identity, and exact generation.
- Supervisor crash, parser crash, deliberate descendant, PID reuse, host reboot, permission loss, and ambiguous containment all leave no unsafe hold release.
- Both file cleanup and account/prefix cleanup call the guard protocol before physical storage I/O.

## Migration graph snapshot

The inspected revision declarations are:

- `0090_durable_file_read_leases` is the common parent.
- Main: `0091_posthog_analytics_consent` → `0092_resource_guards` on PR #811.
- PR #767: `0091_upload_processing_jobs` → `0092_storage_profile_guard`.
- The earlier storage lineage is `0083_upload_leases` → `0084_upload_cleanup_intents` → `0085_storage_cleanup_outbox` → `0086_storage_cleanup_lease_token` → `0087_storage_profiles` → `0088_transactional_file_delete` → `0089_file_attachment_read_leases` → `0090_durable_file_read_leases`. Some migration filenames have numeric prefixes that differ from their declared revision IDs; use the declared IDs when reasoning about Alembic.

A merge revision with both 0092 revisions as parents remains a candidate only. It must not be added until every migration's declared `revision`, `down_revision`, `depends_on`, and application references are audited and Alembic graph plus PostgreSQL upgrade tests pass from all supported baselines.

## Updated cleanup assessment

- **Verified:** committed-attachment object cleanup and user-prefix cleanup use the persistent resource guard fence before storage I/O.
- **Still required:** prove the complete independent-session race matrix against parser-hold admission, and preserve the distinction between pre-finalization orphan cleanup and committed-attachment cleanup.
- **Still blocked:** actual upload ingress and extraction worker do not yet establish or consume the durable parser hold.

## Explicit non-actions

- No change to PR #767's original branch.
- No parser/worker/dispatcher/scheduler/reconciler/cleanup runtime activation.
- No hosted database migration, deployment, storage deletion, or Render/Supabase/Upstash setting change.
- No merge authorization is implied by successful CI.


## Test-suite coverage review

The repository test fixture defaults to a dedicated PostgreSQL test database via `TEST_DATABASE_URL` (default local `ai_backend_test`), not SQLite.

Existing coverage found on this branch:
- `test_durable_parser_holds.py`: 5 tests, including a two-independent-session concurrent-admission test that verifies one namespace/object guard pair and two holds.
- `test_storage_resource_cleanup.py`: 12 tests covering blocking holds, persisted deleting fences, stale generation/token rejection, retry reuse, and cleanup worker fence-before-I/O behavior.
- `test_file_read_leases.py`: 9 tests covering stream heartbeat lifecycle, account-delete/read-lease ordering, and reader rejection after a persisted cleanup fence.

Remaining test gap: the inspected tests do not yet run the critical parser-admission-versus-object-cleanup or parser-admission-versus-prefix-cleanup race using two independent PostgreSQL sessions and barriers. The existing concurrent-admission test is not a substitute for those cross-operation races. There is also no route-level test proving that upload ingress avoids synchronous extraction, and no test proving a durable parser hold survives the worker's `leased_materialize_file()` finally-release path, read-lease expiry, attachment deletion, or user deletion.

No test command was run during this source audit; these are test cases present in the repository, not a claim that the new audit branch ran them.

## Follow-up: hold lifecycle and upload/job transaction gaps

A complete read of the PR #811 hold service and model, plus the PR #767 worker/job/lease services, narrows the integration blocker further:

### 1. The hold API is admission-only

app/services/durable_parser_holds.py exposes acquire_durable_parser_hold() only. The module explicitly states that it does not release holds; release requires a separately implemented and verified host-containment proof. There is no service operation in this module to:
- transition preparing to active or unresolved;
- record host/boot/containment identity;
- release a specific hold using generation/token and verified evidence.

The model permits preparing, active, unresolved, and released_verified states, with required release evidence fields for the final state. The schema is prepared for evidence, but the lifecycle service/API is not implemented. Consequently, the hold foundation cannot yet be safely operated end-to-end, even if ingress called its admission function.

### 2. Job association is currently descriptive, not referential

DurableParserHold.processing_job_id is a nullable string column, not a foreign key to upload_processing_jobs.id. The hold acquisition function accepts an optional job ID but does not verify the job exists, belongs to the same owner/attachment/object, or is at the expected generation. Integration must add a transactional cross-check (and decide whether a schema-level FK is appropriate) so a hold cannot be accidentally associated with an unrelated or stale job.

### 3. PR #767's worker still has no durable-hold protocol

The extraction worker:
- claims and commits an UploadProcessingJob processing fence;
- loads a committed UploadLease and matching FileAttachment;
- materializes through leased_materialize_file();
- runs the isolated parser and later fences the result write.

It does not import or call acquire_durable_parser_hold(), and it has no verified hold-finalization path. Its processing-job lease/generation protects database result writes; it does not prevent storage cleanup from removing the parser's source bytes.

### 4. The actual upload route has not adopted PR #767's durable ingress/job services

The PR #767 route still performs extract_text(destination, sniffed) synchronously. In the inspected route body there is no create_upload_lease(), finalize_upload_lease(), create_upload_processing_job(), or queue_upload_lease() call. The presence of lease/job service modules and tests therefore does not mean the live route creates the durable ingress ownership and dispatch record.

### 5. Required transaction design before implementation

The integration design must explicitly resolve these ordering and ownership questions before code is changed:

1. **Ingress ownership:** decide whether the upload lease is created under the user-row lock before bytes are accepted, or whether the existing upload staging/cleanup-intent protocol remains authoritative until the object is fully stored. Do not mix two independent ownership authorities without a state-transition map.
2. **Canonical storage identity:** capture the exact storage_profile_id, provider/bucket identity, namespace, and object key used for the write. The hold and cleanup guard must address the same immutable identity, not recompute it from the current active profile later.
3. **Atomic finalization:** in one transaction, lock/revalidate the user and workspace/project according to existing lock order; create the FileAttachment; finalize the matching upload lease; create the extraction job; acquire the parser hold bound to that job/object; and commit all dispatch eligibility together. If any step fails, no parser can be dispatched.
4. **Dispatch ordering:** dispatch only after the database commit. Delivery must be idempotent and duplicate-safe. A broker publish failure must leave a durable outbox state for retry, not roll back or delete a committed source.
5. **Parser admission:** before materialization or parser spawn, verify the job generation/token and exact attachment/lease/object identity, then commit the durable hold. A hold conflict or DB failure must prevent source access.
6. **Hold activation and release:** implement a fenced lifecycle service that records containment identity and only releases after positive proof the entire per-job containment boundary is empty/stopped. Unknown, stale, cross-host, post-reboot, or ambiguous evidence leaves the hold unresolved.
7. **Result and indexing stages:** commit extraction output only under the current job fence and exact attachment/source fingerprint. Create the index stage atomically with extraction completion; indexing must not retain a parser hold if it no longer reads source bytes, but must have its own explicit source/result retention contract.
8. **Failure and deletion:** account deletion, attachment deletion, worker cancellation, retries, terminal failures, and cleanup recovery must all preserve the same lock order and must never infer source-deletion permission from job timeout or ordinary read-lease release.

### 6. Existing route invariants that the cutover must preserve

The route currently performs early and post-storage quota checks, MIME/signature validation, Office archive bounds checks, owner-row locking after external storage I/O, workspace/project authorization and locking, storage-profile assignment, attachment creation, optional conversation linking, audit logging, and safe pre-finalization cleanup intent handling. An asynchronous cutover must preserve these controls and their transaction/lock semantics; it must not merely replace extract_text() with a queue publish.

No implementation or tests were run as part of this follow-up source review.


## Follow-up: canonical storage identity and dispatch semantics

### 7. Storage profile identity must be captured before object I/O

The PR #767 StorageProfile model records provider, bucket, sanitized endpoint URL, region, root path, and credential reference. Its profile service derives a deterministic profile ID by hashing those configuration fields. This is a useful immutable identity mechanism.

However, the upload route writes the object with put_file() before it calls get_or_create_active_storage_profile() to assign storage_profile_id to the FileAttachment. The route therefore does not persist the exact profile snapshot before the storage side effect. The eventual cutover should capture and persist the immutable profile identity before writing the object (or use an equivalent ingress lease identity), then use that same profile ID for the attachment, parser hold, and cleanup guard. Legacy attachments with a nullable storage_profile_id need an explicit fail-closed classification/reconciliation path; do not silently map them to whichever profile is active now.

The guard admission API also requires namespace_key from its caller. It does not derive or validate that namespace against the storage profile/provider configuration. The integration must define one canonical namespace function shared by object admission, object cleanup, and prefix cleanup, and test that every caller produces identical identity for the same object.

### 8. Dispatcher ordering is useful but remains inactive

The PR #767 dispatcher treats UploadProcessingJob as the outbox record, locks due rows, publishes the job ID while holding the row lock, then marks the row queued in the caller's transaction. Duplicate broker delivery is expected and is intended to be harmless through worker fencing. This is a viable dispatch pattern only after job creation is atomically coupled to attachment finalization and durable parser-hold admission. The dispatcher is not currently wired to production startup or a broker consumer, and must remain inactive until the integration and containment gates pass.

No implementation, deployment, hosted migration, or test execution was performed in this follow-up.
