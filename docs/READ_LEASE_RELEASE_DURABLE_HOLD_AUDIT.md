# Read-lease release audit and required durable-hold integration

Status: static source audit of the reconstruction branch. No code/runtime changes.

## Exact current behavior

In `ai-backend/app/services/file_read_leases.py`, `leased_materialize_file()`:

1. creates a `FileAttachmentReadLease`;
2. commits it before materializing the object;
3. yields the materialized path to the caller;
4. unconditionally calls `release_file_read_lease(lease_id)` in `finally`.

This means any exception escaping the caller's `with leased_materialize_file(...)` body still reaches the unconditional release.

The original upload-processing proposal uses a preservation exception when its parser supervisor cannot prove that the parser child has stopped. If that exception crosses this context manager, the current unconditional `finally` release conflicts with the intended source-preservation behavior.

## Why a local exception special-case is not enough

Simply skipping `release_file_read_lease()` for one exception type is not a complete safety fix:

- the existing read lease is time-bounded;
- `has_active_file_read_leases()` deletes expired rows;
- the cleanup path treats expired leases as no longer protective;
- a durable hold must survive lease expiry, attachment/account deletion, and worker/job staleness.

Therefore the correct fix must atomically establish a separate durable hold before parser execution can begin, and the cleanup paths must honor it independently of read-lease expiry.

## Required implementation contract

1. Create a durable hold record with no cascading FK to the attachment or user.
2. Persist immutable source identity (storage profile/bucket/key or equivalent), file/user identifiers, processing-job identity, hold generation/token, and a reason/state.
3. Create the hold in a committed transaction before any parser process can access the source.
4. Hold creation and cleanup claim/deletion must share a documented serialization/fencing protocol. A check-then-delete query without a common lock is insufficient.
5. Ordinary read-lease release must never release the durable parser hold.
6. A parser preservation/uncertain-stop outcome must leave the hold active even if the worker crashes, the job lease expires, or metadata is cascaded.
7. Release requires verifiable process-tree containment evidence tied to the exact host boot and job boundary, or an audited manual recovery decision.
8. Both per-object cleanup and user-prefix cleanup must defer while any applicable durable hold exists.
9. Failure to create, query, or verify a hold must fail closed: do not start parser execution and do not delete the protected source.

## Minimum regression tests

- A preservation exception crosses `leased_materialize_file()`; ordinary read lease release does not erase the durable hold.
- Read lease expires and is pruned; durable hold remains.
- Attachment row is deleted; durable hold still blocks object deletion.
- User row is deleted; durable hold still blocks prefix deletion.
- Individual cleanup and prefix cleanup race with hold creation; exactly one serialized outcome wins, and no source is deleted after a hold has committed.
- Hold-store unavailable before parser start; parser is not started.
- Hold-store unavailable during cleanup; deletion is deferred.
- Worker lease expiry/stale job/PID disappearance do not release a hold.
- Verified containment release is generation-fenced; stale workers cannot release a newer hold.
- Manual recovery is audited and cannot be triggered by an ordinary worker code path.

## Acceptance gate

Do not transplant/activate the parser worker or wire it into upload ingress until the durable hold, cleanup fencing, containment proof, and these regression tests are implemented and pass. No hosted migration or runtime activation is authorized by this audit.
