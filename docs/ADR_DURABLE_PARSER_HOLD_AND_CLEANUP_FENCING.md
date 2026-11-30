# ADR: durable parser holds and cleanup fencing

## Decision status
The schema foundation is implemented in draft PR #811; it is not integrated into parser admission or cleanup and is not accepted for runtime activation.

## Implemented durable record foundation
Migration `0092_resource_guards` adds:
- `StorageResourceGuard`: immutable storage profile reference, versioned namespace/object identity, scope, state, generation, transition token, and cleanup-outbox locator.
- `DurableParserHold`: hold ID, object-guard reference, unique token, generation, state (`preparing`, `active`, `unresolved`, `released_verified`), processing-job locator, host/boot identity, containment identity, and release-evidence code/timestamp.
- No cascading FK from a hold to user, attachment, or processing job. The guard and storage-profile references use `RESTRICT`.

This is only the data layer. Canonical identity resolution, transaction/lock services, cleanup enforcement, and a separately audited manual-recovery path remain to be implemented. Active/preparing/unresolved records must block cleanup once integration exists. A database outage when checking holds must block deletion.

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
