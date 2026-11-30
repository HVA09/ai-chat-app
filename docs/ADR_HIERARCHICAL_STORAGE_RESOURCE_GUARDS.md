# ADR: hierarchical database resource guards for parser admission and storage cleanup

Status: schema foundation implemented in draft PR #811; transaction protocol, cleanup integration, and runtime remain unimplemented and inactive.

## Context

The current implementation has three distinct mechanisms that must not be conflated:

- `FileAttachmentReadLease`: expiring protection for ordinary reads;
- `StorageCleanupOutbox`: retryable cleanup instruction with a worker lease token;
- `UploadCleanupIntent`: cleanup intent for an upload that did not become an attachment.

None is a durable parser execution hold, and the cleanup worker currently performs physical deletion after a separate read-lease query. The outbox lease token fences database status updates, not the storage side effect.

A transaction-scoped advisory lock alone is insufficient if it is released before physical deletion: a parser could acquire the same lock immediately after cleanup's check and begin reading while deletion is in progress. Holding a DB transaction open over arbitrary object-storage I/O is also undesirable and may exhaust the constrained Supabase connection pool.

## Decision candidate

Use durable hierarchical resource-guard rows with explicit state transitions. Row locks serialize transitions; persisted states fence activity after the transaction releases its lock.

### Resource identity

Every guard must be keyed by immutable storage identity, not a mutable attachment row:

- storage profile ID;
- resource scope: `namespace` or `object`;
- canonical namespace key;
- canonical object key for object scope.

The canonical identity must include provider/bucket/root identity and a normalized user namespace. Never include credentials or secret material. The identity format must be versioned and deterministic; do not rely on an unversioned hash as the only stored identity.

### Guard state

Candidate states:

- `active`: resource may be used, subject to other active holds;
- `deleting`: destructive cleanup has claimed the resource; new parser admissions are rejected;
- `deleted`: deletion is confirmed; new parser admissions are rejected for this identity.

State transitions are conditional and generation-fenced. An uncertain storage deletion remains `deleting`; it must not revert to `active` merely because a worker lease expires.

### Lock order

Use one global lock order for every operation:

1. namespace guard row;
2. object guard row;
3. parser-hold row(s), if needed.

Rows are acquired in this order and in a single transaction. Prefix cleanup locks only the namespace guard. Individual cleanup locks namespace then object. Parser admission locks namespace then object. This avoids object-vs-prefix races and lock-order deadlocks.

### Parser admission

1. Resolve and validate immutable storage identity without opening/materializing the object.
2. Begin a short DB transaction.
3. Lock namespace guard; reject if `deleting` or `deleted`.
4. Lock object guard; reject if `deleting` or `deleted`.
5. Insert a durable parser hold with a fresh generation/token and immutable source identity.
6. Commit the hold before source materialization or parser process creation.
7. Release the ordinary read lease independently; it must never release this hold.
8. Keep the hold active after parser timeout, uncertain termination, worker crash, job lease expiry, or host restart.
9. Release only with containment evidence for the exact host boot and execution boundary, or an audited manual recovery action. Release is conditional on the exact hold ID, generation, and token.

A parser hold must be durable and have no cascading FK to users, attachments, or upload jobs.

### Individual-file cleanup

1. Begin a short DB transaction and lock namespace then object guard.
2. If any active parser hold exists, defer cleanup.
3. If ordinary read leases are active, defer cleanup.
4. Transition the object guard to `deleting` with a fresh cleanup generation and persist the exact immutable target.
5. Commit. The persisted `deleting` state now rejects parser admission even though no DB lock is held during storage I/O.
6. Perform idempotent physical deletion.
7. On confirmed success, conditionally transition `deleting` -> `deleted` using the cleanup generation.
8. On timeout, ambiguous result, DB outage, or worker crash, leave `deleting`; reconcile only after checking the exact target safely. Never assume the object is gone.

### User-prefix cleanup

1. Begin a short DB transaction and lock the namespace guard.
2. If any active parser hold exists in that namespace, defer.
3. Check active ordinary read leases for the namespace.
4. Transition namespace guard to `deleting` with a new generation and persist immutable provider/bucket/prefix identity.
5. Commit. All future parser admissions must lock and inspect this same namespace guard and therefore reject while prefix deletion is in progress.
6. Delete the namespace idempotently.
7. Mark `deleted` only after confirmed completion; uncertain outcomes remain `deleting`.

Individual file deletion must not mark a namespace as deleted. Namespace deletion must dominate object-level admission.

## Important race outcomes

- Parser admission commits its hold first: cleanup sees the hold and defers.
- Cleanup commits `deleting` first: parser admission rejects before it can access the source.
- Either transaction crashes before commit: no state transition is visible; the other operation may proceed.
- Storage deletion is ambiguous after `deleting` commits: parser remains blocked; cleanup does not clear the state automatically.
- Parser process stop is ambiguous: hold remains active regardless of job/lease expiry.

## Schema implications

Schema entities now implemented in `0092_resource_guards` and registered in ORM metadata:

- `StorageResourceGuard`: immutable resource identity, scope, state, generation, deletion intent metadata, timestamps.
- `DurableParserHold`: independent hold ID, resource guard identity, immutable object target, processing job ID as nullable informational data (no cascading FK), generation/token, state/reason, host boot and containment evidence fields, timestamps.
- Optional append-only recovery audit record for manual release and state repair.

Unique constraints must enforce one canonical guard per resource identity. Hold indexes must support lookup by object and namespace. Do not use cascading FKs for the evidence records.

## Required PostgreSQL verification

Before production code is accepted, use two genuinely independent PostgreSQL sessions and prove:

1. parser hold commits first; both individual and prefix cleanup defer;
2. object cleanup commits `deleting` first; parser admission rejects;
3. prefix cleanup commits `deleting` first; all parser admissions in namespace reject;
4. object and prefix cleanup racing each other obey the fixed lock order;
5. transaction rollback leaves no partial guard/hold transition;
6. worker crash after `deleting` commit leaves parser blocked;
7. stale cleanup generation cannot mark a newer operation complete;
8. stale parser worker cannot release a newer hold;
9. missing guard row creation is serialized safely (unique insert + retry under transaction);
10. database outage fails closed for both parser admission and destructive cleanup.

Tests must run against PostgreSQL; SQLite does not prove row-lock behavior.

## Migration and rollout

The verified base revision was `0091_posthog_analytics_consent`; migration `0092_resource_guards` now chains from it. The revision identifier is intentionally kept within Alembic's 32-character version column limit.

Rollout must be fail-closed and staged:

1. schema and model foundation (present in the draft PR; CI verification still required);
2. backfill/identity validation with no parser dispatch;
3. cleanup guard integration in dry-run/blocked mode;
4. parser admission writes durable holds but remains non-dispatched;
5. containment capability proven on the actual target host class;
6. only then consider controlled parser dispatch.

No hosted migration, worker activation, cleanup execution, deployment, or merge is part of this ADR.
