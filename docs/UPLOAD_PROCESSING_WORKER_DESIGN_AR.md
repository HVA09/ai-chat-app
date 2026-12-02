# Upload Processing Worker — Design and Safety Gate

Status: implementation foundations exist in PR #767, but all processing runtime remains inactive. This document describes the current code boundary; it is not authorization to register workers, start consumers, schedule dispatch, deploy, migrate a hosted database, or enable cleanup.

## Current implementation

- Upload ingress uses durable lease records, generation/token fencing, and transactional attachment finalization.
- Cleanup intents are persisted with lease ownership context. Immediate deletion may be attempted, but there is no enabled retry consumer or destructive reconciler.
- Durable extraction and indexing job models and state-transition helpers exist.
- `process_upload_extraction_job` and `process_upload_index_job` implement claim, external-work, revalidation, and fenced persistence stages. They are service functions only; they are not registered with application startup, a broker consumer, or a scheduler.
- The extraction worker calls `extract_text_isolated`; the supervisor uses multiprocessing `spawn`, a bounded IPC result, a parser timeout, heartbeat callbacks, and terminate/kill/join verification.
- `leased_materialize_file` protects the source while it is materialized and consumed. If child termination cannot be verified, `PreserveMaterializedFile` prevents deletion of that exact temporary source.
- The dispatcher helper publishes a job ID while holding its selected row lock. Its callback is supplied by the caller; the helper itself does not enforce a publish timeout.

## Verified limits — do not overstate isolation or deadlines

1. **Not a credential sandbox.** A spawned child inherits the parent process environment, OS identity, and filesystem permissions. Omitting credentials from function arguments does not remove inherited access.
2. **Direct child only.** Linux `PR_SET_PDEATHSIG` protects the direct parser child from its supervising parent. It does not establish containment of descendants that parser/native-library code might create.
3. **No hard resource sandbox.** The parser has an execution timeout and output/IPC limits, but these do not impose OS-enforced CPU or memory ceilings. Archive expansion and parser-library peak memory still require separate controls.
4. **Job lifetime is not yet an end-to-end hard stop.** The worker checks `MAX_JOB_LIFETIME_SECONDS` at selected stage boundaries. This does not forcibly interrupt every storage read or synchronous embedding-provider call. A check after a blocking call is not a deadline.
5. **Storage materialization is a separate wait.** The parser timeout starts after materialization. The complete storage-read + parse + persistence lifecycle therefore does not yet have one enforced wall-clock deadline.
6. **Heartbeat timeout is not cancellation.** A timed-out heartbeat thread may continue until its database operation returns. The supervisor treats the lease as lost and stops/reaps the parser, but this does not cancel the database operation.
7. **Dispatcher bound is external.** A finite broker connection/socket timeout must be enforced by the actual publish adapter. A comment or caller convention is not an enforced timeout.

## Required lock and transaction rules

- Keep the lock order used by lease/job state helpers: `User -> UploadLease -> UploadProcessingJob`.
- Claim a job in a short transaction and commit before storage, parser, or embedding I/O.
- Do not hold a database row lock or checked-out connection across external I/O.
- Before persisting extracted text or index chunks, revalidate the current generation/token, attachment owner and identity, committed lease, and (for indexing) extracted-text fingerprint.
- Persist the stage result and mark the job successful atomically.
- Treat database ambiguity, failed fencing, failed heartbeat, and unverified process termination as fail-closed. None grants retry, reclaim, or deletion authority.
- Keep cleanup intent ownership tied to the exact lease/generation/object key. Never delete an object if attachment commitment or ownership is ambiguous.

## Acceptance work still required

### Issue #761 — durable upload lease and orphan recovery

- Enforce one hard maximum lifetime across request/job work, including storage reads and provider calls, or prove an equivalent runtime termination boundary.
- Prove cancellation and process termination before any stale lease can be reclaimed. The current parser guarantee is limited to the direct child.
- Establish a defensible parser privilege boundary (reduced OS identity/environment/filesystem/network access) or explicitly retain the inherited-privilege limitation and keep untrusted parsing inactive.
- Add process-tree/descendant tests if descendants remain possible; otherwise enforce and test a no-descendant policy.
- Add bounded storage-read and indexing-provider operations, with heartbeat failure stopping subsequent side effects.
- Complete concurrency tests for account deletion, lease creation, heartbeat, finalization, worker persistence, and reconciliation.
- Implement a bounded, idempotent, dry-run-capable reconciler only after the hard-stop and fencing guarantees are proven. DB/listing/permission/pagination ambiguity must stop deletion for the affected batch.
- Preserve legacy attachments, including rows whose `object_key` is null, using verified legacy-key derivation.

### Issue #764 — durable cleanup intent/outbox

- The durable intent persistence path exists, but there is no enabled retry worker.
- Add bounded retry/backoff, durable attempt/status observability, and idempotent duplicate-delivery behavior.
- Prove that retries cannot target committed attachments or objects with uncertain ownership.
- Test object-write success + finalization failure + delete failure + cleanup-intent persistence failure, including account-deletion races and storage timeout/ambiguous outcomes.
- Distinguish confirmed not-found from timeout or ambiguous deletion; fail closed when the outcome cannot be established.

### Dispatcher and broker adapter

- Supply a production adapter with finite connection and socket timeouts.
- Test broker acceptance followed by database rollback/crash, publish timeout, batch failure after earlier publishes, and duplicate delivery.
- Do not connect the dispatcher to a live broker or scheduler until those tests pass and transaction semantics are reviewed.

## Runtime safety boundary

Until every applicable acceptance gate is independently verified:

- Keep the worker, broker consumer, dispatcher schedule, reconciler, and cleanup retry runtime unregistered/inactive.
- Do not infer worker termination, lease expiry, or stale timestamps as deletion authority.
- Do not run hosted/staging/production migrations, access hosted object storage, deploy, or mutate production data.
- Do not enable age-based deletion, bucket-wide scans, or automatic lease reclaim.
- Keep the existing upload request path unchanged during worker acceptance work; any cutover must be a separate, tested change.

## Evidence discipline

Record the exact PR head SHA for every CI/CodeQL claim. A green CI run verifies only the tested code and environment; it does not prove deployment-runtime process containment, broker timeout configuration, hosted storage behavior, or operational acceptance. Update this document whenever implementation status changes, and do not retain historical SHAs as if they described the current head.
