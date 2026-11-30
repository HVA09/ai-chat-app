# Upload Lease / Processing Job / Durable Parser Hold Schema Contract Review

Date: 2026-11-30  
Scope: source-level review of PR #767 and PR #811 heads only  
No code changes to either PR; no database or runtime operations.

## Reviewed source

PR #767 head: `54c5ad9d019216ee0e793ca8dcd871c73f259018`
- `ai-backend/app/models/upload_lease.py`
- `ai-backend/app/models/upload_processing_job.py`
- `ai-backend/app/models/file_attachment.py`
- `ai-backend/app/services/upload_leases.py`
- `ai-backend/app/services/upload_processing_jobs.py`

PR #811 head: `f2e3d30c7ab1df350c971dd65f4df57172fe3579`
- `ai-backend/app/models/storage_resource_guard.py`
- `ai-backend/app/services/durable_parser_holds.py`
- `ai-backend/app/services/storage_resource_cleanup.py`

## Current relationship graph

The current schema establishes these relationships:

```text
User --(SET NULL on delete)--> UploadLease
UploadLease --(RESTRICT on delete)--> UploadProcessingJob
UploadLease --(SET NULL on delete)--> FileAttachment
FileAttachment --(CASCADE on delete)--> User
StorageProfile --(RESTRICT on delete)--> StorageResourceGuard
StorageResourceGuard --(RESTRICT on delete)--> DurableParserHold
```

The processing job has a required `lease_id`, stage/revision uniqueness, bounded state vocabulary, and generation/token fencing fields. The durable hold points to an object-scope storage guard, which in turn binds the hold to storage profile, namespace, and object key.

## Positive guarantees already present

1. Upload lease creation is designed to happen before managed object writes. The lease carries a hashed ingress token, generation, status, user reference, object key, and heartbeat.
2. Lease finalization is a caller-owned transaction and can bind an attachment ID while transitioning the lease to committed.
3. Processing jobs are idempotent by (lease_id, stage, stage_revision); their helpers do not commit and document User -> Lease -> Job lock ordering.
4. Job lease expiry is explicitly not treated as proof that an old worker has stopped. Expired processing jobs are not automatically reclaimed.
5. Durable hold admission locks namespace then object guards, refuses non-active guards, inserts a non-expiring preparing hold, and documents that the caller must commit before materializing source bytes.
6. Cleanup takes the same namespace -> object lock order, refuses active/preparing/unresolved holds, persists a deleting fence before physical I/O, and requires the exact generation/token to mark deletion complete.
7. Hold release is deliberately absent from PR #811's helper. This prevents a cancellation, timeout, or worker status transition from being mistaken for proof that parser descendants have stopped.

## Contract gaps to close before integration

### G1 — Durable hold is not relationally bound to the processing job

`durable_parser_holds.processing_job_id` is nullable free-form text. It has no FK to `upload_processing_jobs.id`, no uniqueness rule, and no enforced match to the job's lease. The PR #811 branch does not contain the processing-job table, so the FK cannot be added there independently without changing its migration lineage.

**Required integration:** on the combined schema, add a restrictive FK from hold to processing job (or a carefully designed durable job/hold association table), require the ID for extraction holds, and enforce one active hold per extraction job/source generation. If an index-stage job does not read the original object, it should not inherit an extraction hold by default.

### G2 — Hold does not carry or enforce the full immutable source tuple

The hold references an object guard, but it does not itself persist or constrain:
- upload lease ID and lease generation;
- attachment ID;
- storage profile identity version and namespace/object identity snapshot;
- source content/version fingerprint (where available).

The guard does bind profile + namespace + object key, but the database does not prove that the referenced job's lease and attachment resolve to that exact object. The lease object key and attachment object key are separately stored values.

**Required integration:** define one canonical source identity contract and verify, in the same admission transaction, the complete chain Job -> Lease -> Attachment -> StorageProfile/namespace/object key. Prefer restrictive FKs and composite constraints where the existing schema permits; otherwise enforce under a documented lock order with immutable snapshot columns and explicit consistency checks.

### G3 — No terminal hold lifecycle exists

The current hold states are preparing, active, unresolved, and released_verified. The acquisition helper creates preparing holds only. No activation, unresolved transition, fenced release, or recovery reconciliation helper is present in the reviewed PR #811 source.

This is a deliberate fail-safe but means holds can block cleanup indefinitely once wired into a live path.

**Required integration:** implement a monotonic state machine:
- preparing -> active only after containment is created and bound;
- preparing/active -> unresolved on ambiguous worker/host/process outcome;
- any blocking state -> released_verified only after independently verified empty containment boundary;
- never release on job succeeded/failed/cancelled, lease expiry, heartbeat timeout, child PID exit, or coroutine cancellation alone.

Every transition must compare hold ID, token, generation, job identity, host instance, boot ID, containment kind/ID, and the relevant evidence. A retry must be idempotent and stale generations must fail closed.

### G4 — Account deletion and orphaned lease need an explicit hold policy

The user FK on UploadLease uses SET NULL while FileAttachment.user_id cascades. Processing-job ownership helpers require an extant user and matching lease owner. The hold has no user FK, which is appropriate for retaining cleanup protection after account deletion, but the integrated worker/recovery policy must define how orphaned leases and jobs are handled.

**Required integration:** account deletion may revoke future authorization and cancel dispatch, but it must not release a parser hold or delete its object while containment remains uncertain. Preserve the hold and enough immutable source/cleanup metadata for recovery independent of the deleted User row.

### G5 — Storage guard identity version and hold uniqueness need explicit operational rules

Storage guards use partial unique indexes for namespace and object identity and an identity_version default of 1. Holds have a unique random token, but no uniqueness rule prevents multiple holds for one job. Multiple holds may be valid for separate process attempts only if each attempt is fenced and independently tracked.

**Required integration:** define whether one hold is created per logical job or per worker attempt. Recommended default: one stable hold per job/source generation, with attempt/containment generations advanced under a row lock. If multiple holds are intentionally supported, enforce idempotency by job + source generation + attempt identity.

### G6 — Namespace cleanup safety relies on common lock discipline

The cleanup and admission helpers both lock namespace before object and use the same guard identity. This is a sound serialization strategy, but every other object/prefix cleanup path must route through these helpers and preserve the lock order. A bypassing cleanup implementation would invalidate the guarantee.

**Required integration:** inventory all physical deletion call sites and prove that each commits the persistent cleanup fence before storage I/O, checks blocking holds, and finalizes with the exact fence. Add race tests for admission vs object cleanup and admission vs namespace cleanup using independent PostgreSQL sessions.

## Recommended integrated state model

```text
Upload ingress transaction:
  User lock -> create UploadLease -> write/publish object
  -> revalidate owner/quota
  -> one DB transaction:
       FileAttachment
       UploadLease committed
       UploadProcessingJob(extract)
       DurableParserHold(preparing)
       transactional dispatch/outbox intent
  -> commit
  -> return pending attachment

Worker:
  claim job with fencing generation/token
  -> verify job/lease/attachment/source tuple
  -> create and bind OS containment boundary
  -> activate hold transactionally
  -> materialize source and run parser inside containment
  -> persist result only after current job fence is revalidated
  -> verify containment empty
  -> release hold with evidence
  -> complete job / create downstream index job atomically
```

The exact order of job completion and hold release must be designed so a crash between them is recoverable without permitting cleanup early. A conservative sequence is to persist parser result and a "containment verification pending" job state, verify empty containment, then atomically record release evidence and terminal job state. If the process boundary cannot be inspected after restart, keep the hold unresolved.

## Required tests

- job ID mismatch, missing job, wrong lease, wrong attachment, wrong object key/profile/generation;
- duplicate admission and repeated delivery for the same job/attempt;
- two concurrent parser admissions and two concurrent cleanup sessions;
- parser admission racing object cleanup;
- parser admission racing namespace/prefix cleanup;
- account deletion while a hold is preparing, active, or unresolved;
- cancellation and stale heartbeat while a descendant still has the source open;
- direct child exits while a grandchild retains an open file descriptor;
- controller crash, worker crash, host reboot, and ambiguous containment lookup;
- release with stale token/generation/host boot ID must fail;
- successful release must require explicit evidence that the entire containment boundary is empty;
- outbox redelivery must not create duplicate parser execution or lose the hold.

## Decision

The individual building blocks have useful transaction and fencing properties, but their schemas are not yet joined by enforceable job-to-hold and job-to-source constraints, and the durable hold has no terminal lifecycle. This is an integration blocker, not a reason to discard the components.

Do not merge PR #767 or PR #811 based on component-level checks alone. Do not wire the upload route or activate workers until the source tuple, hold lifecycle, process containment proof, transaction boundaries, and PostgreSQL race tests are implemented and reviewed together.
