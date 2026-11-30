# ADR: durable parser holds and cleanup fencing

## Decision status
Proposed; not yet implemented or accepted for runtime.

## Durable record design (candidate)
A hold must identify the source independently of user/attachment cascade lifecycle:
- hold_id (UUID primary key)
- upload_lease_id (nullable, no cascade dependency)
- attachment_id (nullable locator only; no FK dependency)
- user_id (nullable locator only)
- object_key (immutable storage identity)
- materialized_source_identity (opaque stable identifier; never store sensitive content)
- host_instance_id and boot_id
- process_group_id and process start identity (not PID alone)
- state: preparing / active / unresolved / release_verified
- created_at, updated_at, recovery_note_code (bounded non-sensitive code)
- verifier evidence and timestamp when release_verified

Unique/locking rules must be specified and migration-reviewed before coding. Rows in active/unresolved states block cleanup. A database outage when checking holds blocks deletion.

## Critical limitation
A process group alone is not a sufficient containment boundary if child processes can escape or use daemon/thread/process spawning, and the existing multiprocessing daemon flag is not proof of OS-level containment. Production hold release requires an OS containment strategy that can establish no descendants remain capable of reading the source (for example, a dedicated OS sandbox/cgroup where available, with robust identity and recovery semantics). If the environment cannot provide this proof, do not start parser execution or automatically release the hold.

## Lock ordering and IO
Use a locator read without locking, then a short DB transaction for locks/record mutation. Do not hold DB locks across storage or OS inspection. Cleanup obtains a stable cleanup-intent claim, then checks durable holds before destructive I/O; checks must be fenced so concurrent hold acquisition cannot race physical deletion. Hold acquisition and cleanup fencing need a shared serialization key for object identity and user-prefix scope, or a proven equivalent protocol. Merely checking a row before deletion is insufficient because a hold can appear immediately afterward.

## Cleanup scope
- Object-key/file cleanup: check object identity and any unresolved execution hold; defer when blocked.
- User-prefix cleanup: check all holds for that user/prefix, including holds surviving account cascade; defer when blocked.
- If storage identity is uncertain or a hold lookup fails, defer fail-closed.

## Recovery
Never auto-clear based on stale timestamps, job lease expiration, PID absence, heartbeat timeout, or parser timeout. Recovery must verify host/boot/process identity and containment state. If verification is impossible, require explicit audited manual recovery; keep the source and hold.

## Required tests
- hold acquisition failure before parser launch: parser not launched, cleanup deferred/fail closed
- hold persistence commit failure: parser not launched
- context manager exit with uncertain child/descendant: hold remains unresolved
- verified containment and reaping: hold can transition to release_verified
- object cleanup defers while hold active/unresolved and proceeds only after verified release
- user-prefix cleanup defers for the same conditions
- concurrent hold acquisition vs cleanup intent is serialized, with no deletion race
- hold remains effective after attachment/user cascade
- DB errors on cleanup-side hold lookup defer physical deletion
- recovery refuses PID-only/stale lease proof
