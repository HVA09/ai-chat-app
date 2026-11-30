# PR #767 Worker-to-Hold Contract Review

Date: 2026-11-30  
Status: source review only; no code changes to PR #767  
Reviewed head: `54c5ad9d019216ee0e793ca8dcd871c73f259018`

## Scope

Reviewed the PR #767 versions of:

- `upload_processing_jobs.py`
- `upload_processing_dispatcher.py`
- `upload_processing_worker.py`
- `upload_leases.py`
- `upload_lease.py`
- `file_extraction_supervisor.py`
- `upload_processing_job.py`
- `0091_upload_processing_jobs.py`
- `0092_storage_profile_identity_guard.py`
- extraction worker tests

The original PR branch was read only.

## Confirmed existing interfaces

### Upload lease

`create_upload_lease()` creates a receiving lease before managed object write, with a UUID, user ID, object key, generation 1, and hashed ingress token. The service requires the caller to hold the same user-row lock used by account deletion.

`finalize_upload_lease()` binds an attachment ID to the lease in the caller's transaction. The worker later requires a committed lease and joins it to the attachment.

### Processing job

`UploadProcessingJob` references `UploadLease` by a restrictive foreign key. It has stage/revision idempotency, status, generation, owner-token hash, attempts, heartbeat, expiry, and timestamps.

The service provides create, claim, heartbeat, complete, retry, cancel, and terminal-fail transitions. These helpers do not commit; callers own transaction boundaries. Job locking uses User -> UploadLease -> UploadProcessingJob.

A job is therefore linked to the lease, and the lease is linked to the attachment. This is a useful existing chain, but it is not a durable parser-source hold.

### Worker

The extraction worker:

1. Claims and commits a fenced processing job.
2. Resolves the committed lease and attachment.
3. Releases its DB checkout before storage materialization and parser execution.
4. Uses `leased_materialize_file()` for a short-lived file-read lease.
5. Runs `extract_text_isolated()` with a bounded heartbeat and timeout.
6. Rechecks the processing fence and attachment identity before persisting extracted text.
7. Completes the extraction job and creates the index-stage job in the same DB transaction.

The worker is explicitly not wired to the upload route, scheduler, broker consumer, or application startup.

## Critical integration gaps

### 1. No durable parser hold in PR #767 worker

The worker imports and calls `leased_materialize_file()`, but does not acquire a `DurableParserHold`. The ordinary read lease is released by its context manager when materialization/extraction exits, including normal completion and exceptions. It protects the read operation's bounded lifetime; it does not encode ownership for the whole durable job or survive process/worker uncertainty.

The PR #811 hold service therefore cannot be considered integrated with the PR #767 worker.

### 2. Job terminal state is not proof of process-tree termination

The worker marks jobs succeeded/failed/cancelled based on its job and supervisor flows. The supervisor uses a spawned multiprocessing child and verifies termination of that direct child. It does not prove arbitrary descendants have exited or released inherited/open file descriptors.

A direct child can exit while a forked descendant remains. Consequently, normal return from `extract_text_isolated()` and ordinary read-lease release do not establish a process-tree containment proof. A durable hold must remain unresolved until the containment controller verifies the entire per-job boundary is empty.

### 3. Cancellation fences database writes but does not itself stop the parser

`cancel_upload_processing_job()` makes the job terminal and clears its owner token. Its docstring says a worker's next heartbeat will fail, preventing stale completion. This is a DB fencing mechanism, not an OS-level kill. The controller must separately stop the job's full process boundary and record verified termination before releasing the durable source hold or permitting cleanup.

### 4. Job model lacks direct source identity

The processing job stores `lease_id`, stage, and fencing state, but does not directly store attachment ID, storage profile ID, object key, namespace identity, or source generation. These can be derived through lease -> attachment, but a durable hold must be bound and validated against the same immutable source tuple. Avoid duplicating mutable identity without constraints; either add validated composite identity/constraints or make the hold reference the lease/job and verify the full chain transactionally.

### 5. Upload route remains outside the workflow

The route on the reviewed PR #767 head still invokes synchronous `extract_text(destination, sniffed)`. No route-level atomic transaction creates the upload lease, attachment, extraction job, and durable hold together. The worker's existence and passing unit tests do not demonstrate an asynchronous production ingress path.

### 6. Tests are component tests, not the required integration races

The PR includes tests for job creation/claim concurrency, worker success/failure/fencing, and supervisor behavior. Those tests are useful but do not establish:

- parser-hold admission vs object cleanup race;
- parser-hold admission vs prefix cleanup race;
- cancellation/deletion while descendants still hold the source;
- a committed upload transaction atomically creating attachment + lease + extraction job + durable hold + dispatch intent;
- release of a hold only after containment proof;
- worker recovery after host/controller restart with unknown process state.

## Recommended integration contract

The smallest safe contract between the two PR workstreams is:

1. Ingress creates the storage identity and upload lease before object publication.
2. After object publication and final authorization/quota revalidation, one PostgreSQL transaction creates the attachment, finalizes the lease, creates the extraction job, acquires a durable parser hold bound to the exact source identity and job generation, and persists a dispatch outbox record.
3. Parser worker claims the job and validates the linked attachment/lease/hold tuple before reading.
4. Ordinary read lease remains an additional short-lived read guard, never the durable ownership mechanism.
5. On success/failure/cancellation, worker records a terminal processing outcome but does not release the durable hold merely because the job is terminal.
6. A separate containment controller verifies the per-job process boundary is empty. Only a fenced, idempotent terminalization transaction may release the matching hold.
7. Cleanup continues to block on preparing/active/unresolved holds. Ambiguous controller state leaves the hold unresolved and source retained.
8. PostgreSQL integration tests prove the atomicity and races using independent sessions and barriers.

## Specific next code prerequisites

- Define a durable-hold schema relationship to the processing job/lease and immutable storage identity. Decide whether job ID is required and enforce referential integrity where possible.
- Implement hold activation/preparing -> active only after the ingress transaction is committed and the exact job/attachment tuple is verified.
- Implement fenced hold terminalization/release with a unique terminal evidence record from the containment controller.
- Define recovery for worker/controller crash, host reboot, stale job claim, and unknown process state. Never infer safe release from lease expiry or job terminal status alone.
- Add PostgreSQL race tests before touching the route.
- Integrate on a new branch after Alembic 0092 reconciliation. Keep PR #767 unchanged.

## Decision

PR #767 provides reusable upload lease, processing job, dispatcher, worker, and direct-child parser-supervision primitives. It does **not** provide durable parser-source ownership or verified process-tree containment, and it does not wire asynchronous processing into upload ingress.

Do not merge or activate the worker based on component-level checks alone.
