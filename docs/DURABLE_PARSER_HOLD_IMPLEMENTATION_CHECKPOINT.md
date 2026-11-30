# Implementation checkpoint: durable hold subsystem

This checkpoint is deliberately not a runnable hold implementation. The safe release boundary remains unproven.

## Existing behavior verified
- `leased_materialize_file()` in `app/services/file_read_leases.py` acquires a bounded read lease, commits before storage materialization, and unconditionally releases the lease in its context-manager `finally`.
- The bounded read lease is not a durable parser hold. It can expire and cannot establish whether a parser process or descendant remains capable of reading.
- A cleanup-side check for read leases alone cannot close the race between checking protection and destructive storage cleanup.
- Cleanup fencing must serialize object-key and user-prefix cleanup against hold creation and resolution, and must survive attachment/account cascades.

## Unsafe assumptions explicitly rejected
1. Treating PID absence as proof of process termination.
2. Treating parent-process termination as proof all descendants are gone.
3. Releasing protection when a bounded lease expires.
4. Adding a separate hold table without a shared fencing protocol with storage cleanup.
5. Checking a hold in a transaction then deleting outside the serialization boundary.
6. Starting parser execution before the durable protection record is committed.
7. Enabling processing runtime or migrations before recovery and containment are reviewed.

## Required design work before code
- Define object/prefix fencing with cleanup-intent and storage-profile lifecycle.
- Choose a containment boundary capable of enumerating and terminating descendants and verifying source access is no longer possible. If no such boundary is available, keep parser execution disabled.
- Define a durable, cascade-independent hold schema and audited recovery states.
- Define lock/serialization protocol and crash-window analysis, including acquisition vs cleanup and user-prefix sweeps.
- Write fault-injection tests for DB failure, host restart, orphan process, concurrent cleanup, and uncertain termination.
- Independently review code and migration before activation.

## Acceptance gate
No hold may be automatically released unless containment and source-access termination are positively verified. Uncertainty blocks cleanup. Runtime remains disabled.
