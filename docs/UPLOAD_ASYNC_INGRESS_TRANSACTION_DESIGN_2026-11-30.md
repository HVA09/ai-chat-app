# Upload Ingress and Durable Parser-Hold Transaction Design

Date: 2026-11-30  
Status: design only; not implemented or CI-validated  
Branch: `audit/upload-route-durable-hold-gap-20261130`

## Scope and safety

This document specifies the transaction boundaries required before connecting asynchronous parsing to `POST /files/upload`. It does not activate a worker, dispatcher, broker, scheduler, cleanup runtime, migration, or hosted service. PR #767 remains untouched.

## Verified current upload-route sequence

The inspected route in `ai-backend/app/routers/files.py` currently:

1. Validates conversation/project/workspace access and checks preliminary user quotas.
2. Releases the database connection before reading upload bytes.
3. Streams bytes to a local temporary file, enforces upload/storage byte limits, sniffs content type, and validates Office ZIP metadata.
4. Renames the temp file to its destination and calls `put_file(...)` using an object key derived from `users/{user_id}/...`.
5. Reacquires the user row lock, rechecks quotas, then performs `extract_text(destination, sniffed)` synchronously while the user lock is held.
6. Only after extraction calls `get_or_create_active_storage_profile(db)`, creates and flushes `FileAttachment`, and commits it.
7. For non-empty extracted text, commits the attachment before embedding I/O, indexes chunks, then links the file to the conversation and commits final metadata.

The pre-finalization cleanup helper writes an upload cleanup intent and commits it before physical deletion. It returns without deleting after `attachment_committed` becomes true. This protects the existing synchronous route's ownership boundary but must be redesigned carefully for queued jobs.

## Confirmed gaps

- Durable parser hold admission is not called by the route.
- Storage profile identity is selected after the object has already been written, so the route cannot establish the durable hold against the canonical profile identity before parser access.
- No upload-processing job is atomically created with the attachment in this route.
- The route runs extraction synchronously before attachment persistence.
- `acquire_durable_parser_hold` creates a `preparing` hold and deliberately has no release/finalization API. It accepts an optional free-form `processing_job_id`; the inspected code does not validate that it refers to a matching persisted job, attachment, user, object key, or generation.
- Cleanup blocks on `preparing`, `active`, and `unresolved` holds. Therefore an unresolved hold safely blocks deletion but can become a permanent retention leak until a verified terminal transition is designed.
- Existing admission tests cover guard creation, blocking guard states, multiple holds, and concurrent independent-session admission. They do not cover admission racing with object or namespace cleanup across independent PostgreSQL sessions.

## Required target sequence

### Phase A — ingress and object registration

1. Validate caller, workspace/project/conversation permissions, declared limits, and upload metadata.
2. Resolve and persist the immutable storage-profile identity before writing the object. Do not silently switch profile during the upload.
3. Create an upload intent/lease with a unique upload ID and generation under the established user/workspace lifecycle lock order.
4. Stream to a temporary object and enforce byte limits; verify content signature and archive bounds.
5. Publish the object under a deterministic, generation-scoped object key. Treat ambiguous provider outcomes as unknown, not as success or safe-to-delete.
6. In one PostgreSQL transaction, lock user then workspace as required; revalidate ownership, quota, membership, project/conversation relationships, and upload generation; create the attachment, processing job, and durable parser hold; bind the hold to the exact job/attachment/profile/namespace/object/generation; write an outbox dispatch record; finalize the upload intent; commit.
7. Return a pending-processing attachment response. Do not run parser or embedding code in the HTTP request.

No parser may see source bytes before Phase A's transaction commits.

### Phase B — dispatch and parser admission

1. Dispatcher publishes only committed outbox jobs. Delivery is at-least-once; job claim must be idempotent and fenced by job generation/token.
2. Worker claims a job in a short DB transaction and verifies attachment ownership, storage profile identity, object key, job state, and durable hold linkage.
3. Worker materializes the source only after confirming the durable hold is still blocking cleanup and the exact job generation owns the claim.
4. A short-lived read lease may additionally protect an individual materialization/read operation, but it must not replace the durable parser hold.
5. Parser runs inside a verified per-job containment boundary. Process completion alone is not sufficient; descendants and open file descriptors must be proven gone before releasing source protection.
6. Persist extracted text/index result and job state with generation/token compare-and-swap semantics. Recheck that attachment and user/workspace remain valid before writing derived data.

### Phase C — terminal state and cleanup

1. Successful parse, permanent parse failure, cancellation, timeout, and worker crash must each have explicit state transitions.
2. Release a durable hold only after terminal job state is committed and containment evidence proves no process or descendant can still read the source. If proof is missing or ambiguous, retain `unresolved` and block cleanup.
3. Hold release must match hold ID, token, generation, job ID, attachment ID, and storage identity. A stale worker must not release a newer generation's hold.
4. Attachment deletion/account deletion must mark the job cancellation-pending and preserve the hold until the containment controller confirms termination. Only then may cleanup acquire the shared namespace/object fence.
5. A cleanup intent may delete an unfinalized object only if no committed attachment/job/hold owns that exact storage identity and generation. Unknown ownership must fail closed.

## Transaction and lock-order invariants

- All parser admission and cleanup operations use the same lock order: namespace guard, then object guard.
- Lifecycle operations preserve the existing user-then-workspace lock order; define and document how these locks compose with storage guards to avoid cycles.
- Never hold a DB checkout while awaiting upload bytes, object-storage I/O, broker I/O, embedding calls, or parser execution.
- Persist cleanup fences before physical deletion. Persist upload ownership and durable hold before parser materialization.
- The object key, storage profile ID, namespace key, upload generation, attachment ID, job ID, and hold ID must be linked by database constraints or validated transactional invariants—not merely optional text conventions.
- Every outbox consumer is idempotent. Every worker mutation is fenced by the current job generation and token.
- Storage/provider timeout or ambiguous outcome never implies that the object is absent or that parser descendants have stopped.

## Required PostgreSQL concurrency tests

1. Parser admission vs single-object cleanup: both orders, independent sessions, barriers; exactly one wins and no parser reads a deleting/deleted object.
2. Parser admission vs namespace/prefix cleanup: same requirements across namespace and object guards.
3. Two concurrent uploads for one user at quota boundary: no over-admission.
4. Upload object publication vs account deletion: no orphan object or attachment resurrection.
5. Attachment deletion vs queued/running parser: hold remains until containment proof; cleanup cannot win early.
6. Stale worker completion/release vs newer job generation: stale token cannot persist output or release the new hold.
7. Duplicate outbox delivery and worker crash/reclaim: exactly one active claim generation; no duplicate derived writes.
8. Storage provider ambiguous put/delete result: ownership remains conservative and cleanup retries safely.
9. Failure between object publication and DB commit: durable cleanup intent reconciles object without racing a parser.
10. Namespace cleanup vs in-progress object cleanup: serialization is deterministic and stale fences cannot finalize.

These tests must use PostgreSQL with independent sessions and explicit synchronization; SQLite-only coverage is insufficient.

## Process-containment acceptance gate

Before any worker is activated, prove per-job process-tree containment on the actual target host. A disposable Linux proof of concept must include a parser child that forks a descendant holding the source file open, supervisor crash, child crash, controller restart, timeout/kill, host reboot, PID reuse, and permission/delegation failures. The controller must verify the per-job boundary is empty before reporting termination. Do not assume Render provides cgroup-v2 delegation or equivalent isolation.

## Migration and integration sequence

1. Reconcile the parallel Alembic 0092 lineages from PR #767 and PR #811 only after full revision-reference search and graph validation.
2. Add one explicit merge revision after both parent revisions, then validate fresh install and upgrade from the current production/stage baseline on disposable PostgreSQL databases.
3. Integrate models/services on a new branch; do not modify PR #767's original branch.
4. Add route/job/hold/outbox code and PostgreSQL race tests before any worker registration.
5. Run complete CI on the integration branch; review migration SQL, lock graph, retention behavior, and failure recovery independently.
6. Keep hosted migrations, deployment, broker consumers, worker, dispatcher, scheduler, reconciler, and cleanup runtime disabled until all gates pass.

## Current decision

**Do not merge or activate anything yet.** The safest next implementation unit is the schema/API contract for a strongly linked processing job and durable hold, followed by PostgreSQL race tests. Only then should route integration be attempted.
