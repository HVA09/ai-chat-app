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


## Addendum — exact schema and lifecycle contract review (2026-11-30)

This addendum was prepared after reading the exact PR #767 and PR #811 model, service, migration, and test files. Both PR branches remain read-only.

### Durable hold schema — useful protections and missing binding

Confirmed in PR #811:

- `StorageResourceGuard` has partial unique identities:
  - namespace: `(storage_profile_id, identity_version, namespace_key)`;
  - object: `(storage_profile_id, identity_version, namespace_key, object_key)`.
- Guard rows restrict deletion of the referenced storage profile and constrain scope/state/generation/transition-token combinations.
- `DurableParserHold` restricts deletion of its guard, has a unique token, positive generation, constrained lifecycle states (`preparing`, `active`, `unresolved`, `released_verified`), and requires both evidence code and verification timestamp for `released_verified`.
- Cleanup blocks on `preparing`, `active`, and `unresolved` holds.
- Admission locks namespace then object and inserts a `preparing` hold. Its contract explicitly requires the caller to commit before materializing or exposing bytes to a parser.

The following binding is not enforced by the schema:

- `DurableParserHold.processing_job_id` is nullable `String(128)`, not a foreign key to `upload_processing_jobs.id`.
- It is not unique, and the hold row has no direct foreign key to an upload lease or attachment.
- The hold references an object guard, which identifies a storage profile, namespace, and object key, but it does not itself prove that the referenced job, lease, attachment, user, and source generation are the same processing operation.
- The hold tests explicitly insert `processing_job_id="job-locator-only"` without a corresponding job. This demonstrates that the current database accepts an arbitrary locator rather than enforcing a job relationship.

**Required correction before integration:** make job association mandatory for extraction holds and enforce a referentially valid relationship to the persisted job. In the same transaction, validate the job -> lease -> attachment chain against the hold's exact storage profile / namespace / object key and the expected lease/source generation. Prefer a normalized FK/unique constraint or a carefully designed composite key over relying on a free-form string or application convention. Define separately how index-stage jobs relate to the source hold; do not silently create independent parser holds for stages that do not read the original object.

### Job lifecycle and hold lifecycle are currently independent

PR #767's job service confirms:

- `cancel_upload_processing_job()` marks a processing job `cancelled`, clears the owner-token hash and expiry, and documents that cancellation does not authorize source deletion.
- Success, retry, and terminal-failure transitions update only the job row and caller-owned stage transaction.
- An expired processing claim is deliberately not reclaimable because expiry is not proof that the prior worker process terminated.

PR #811's hold service intentionally implements admission only; it does not implement activation, recovery, or release. Its hold-state constraints allow verified release only when evidence fields are present, but no service in the reviewed change establishes a complete fenced transition protocol from preparing -> active -> unresolved/released_verified.

Therefore, a terminal job state cannot currently be treated as a hold-release event. The missing controller must bind evidence to hold ID/token/generation, job ID/generation, host instance and boot identity, and the enforceable process-containment boundary. Unknown or ambiguous controller state must leave the hold blocking cleanup.

### Migration graph — exact declarations rechecked

- PR #767 `0091_upload_processing_jobs` revises `0090_durable_file_read_leases`.
- PR #767 `0092_storage_profile_identity_guard` revises `0091_upload_processing_jobs`.
- PR #811 `0092_hierarchical_storage_resource_guards` declares revision `0092_resource_guards` and revises `0091_posthog_analytics_consent`.
- The PR #767 0092 migration adds the immutable-identity trigger/function to the existing `storage_profiles` table.
- The PR #811 0092 migration creates guard and hold tables referencing the existing `storage_profiles` table.

A merge revision with both 0092 branch heads as parents remains a plausible graph reconciliation, not a validated migration. Full repository revision-reference search, Alembic graph execution, clean PostgreSQL upgrade, representative upgraded-baseline upgrade, and downgrade-policy tests remain mandatory. No migration was created or applied.

### Test evidence boundary

The reviewed PR #811 tests demonstrate:
- uniqueness and check constraints for guard/hold rows;
- hold survival across user/attachment cascades;
- admission blocked by deleting namespace/object guards;
- two independent PostgreSQL sessions can serialize admission and create one guard pair with two holds.

They do not yet demonstrate the cross-operation races between admission and object cleanup, admission and namespace cleanup, finalization and account deletion, or cleanup reclaim and stale worker completion. Nor do they demonstrate hold release after a real process-tree containment proof. These remain required PostgreSQL integration tests; this source review did not run tests.

### Updated decision

The existing guard and hold schema provides useful persistent cleanup fences, but the hold-to-job/source relationship and complete hold lifecycle are not enforced. Keep PR #767 and PR #811 open and Draft. Do not merge, wire the route, activate workers, or release holds until the schema binding, atomic ingress transaction, process containment, migration graph, and independent-session race tests are complete.


### Repository-state consistency check

A read of `docs/PR_767_811_INTEGRATION_BLOCKERS_2026-11-30.md` on PR #811's reviewed head found stale or self-inconsistent PR metadata in that document: it identifies PR #811's head as `937562fcd29d299c66651872a65dc64b3a985d98` and later as `340c7a4cc4c7e283b34f5fbdaefbe775fdb2c1b9`, while the GitHub pull-request API currently identifies the actual PR #811 head as `f2e3d30c7ab1df350c971dd65f4df57172fe3579`. The document's own stated 9/9 check count therefore should not be reused as current-head evidence without a fresh check-run listing. This audit does not edit that PR document or its branch.

For the exact currently observed heads, GitHub reports completed successful workflow runs named CI, CodeQL, and Playwright E2E for PR #767's head; and CI and CodeQL for PR #811's head. This workflow-run summary is not a substitute for enumerating every required check or reviewing each job result. The PRs remain Draft and merge acceptance remains blocked by the source-level findings above.
