# Implementation checkpoint: durable hold subsystem

Status: schema foundation implemented in draft PR #811; admission, cleanup fencing, recovery, and runtime integration are not implemented or activated.

## Existing behavior verified
- `leased_materialize_file()` acquires a bounded read lease, commits before storage materialization, and unconditionally releases that lease in its context-manager `finally`.
- The bounded read lease is not a durable parser hold. It can expire and cannot establish whether a parser process or descendant remains capable of reading.
- A cleanup-side read-lease check alone cannot close the race between checking protection and destructive storage cleanup.
- The cleanup outbox lease token fences database status updates, not the physical storage side effect.

## Schema foundation now present on the reconstruction branch
- `StorageResourceGuard` stores versioned namespace/object identity, persistent state, generation, and transition token.
- `DurableParserHold` stores a non-expiring hold tied to an object guard, with no cascading FK to users, attachments, or processing jobs.
- Alembic revision `0092_resource_guards` follows `0091_posthog_analytics_consent`.
- The profile and guard foreign keys use `RESTRICT`; guard/hold rows cannot be silently removed through account or attachment cascades.

These records are not yet used by parser admission or cleanup. Their presence does not itself establish the safety invariant.

## Remaining implementation gates
1. Define and implement canonical storage-profile/namespace/object identity resolution, including legacy attachments with missing profile IDs.
2. Implement the shared short-transaction lock order and race-safe guard-row creation.
3. Persist parser holds before materialization or parser process creation; ordinary read-lease release must never release a durable hold.
4. Integrate both file and user-prefix cleanup with durable holds and persisted `deleting` states.
5. Add generation/token-fenced completion and audited recovery; no timestamp or PID-only release.
6. Prove PostgreSQL independent-session races and fail-closed database-outage behavior.
7. Validate process-tree containment on the actual target host class before considering parser dispatch.

## Unsafe assumptions explicitly rejected
- PID absence or direct-child exit proves all descendants are gone.
- A bounded read lease or job lease expiry is a durable parser hold.
- A check-then-delete sequence without shared serialization is safe.
- An ambiguous storage deletion may be reset to `active`.
- A schema-only change authorizes worker activation or hosted migration.

## Acceptance gate
No hold may be automatically released unless containment and source-access termination are positively verified. Uncertainty blocks cleanup. Runtime remains disabled.
