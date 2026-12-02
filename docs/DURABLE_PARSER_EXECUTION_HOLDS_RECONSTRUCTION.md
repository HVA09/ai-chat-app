# Durable parser execution holds — reconstruction plan

Status: design checkpoint; runtime integration is not yet safe to enable.

## Problem
The extraction supervisor verifies termination of its direct multiprocessing child, but this is not proof that all descendants capable of reading the materialized source are gone. The current reader lease is time-bounded and its context manager releases it in a `finally` block. Cleanup must not infer safety from lease expiry, worker heartbeat/job timeout, or direct-child termination alone.

## Safety invariants
1. Persist a source-protection hold before any parser or storage operation can expose the source to a parser.
2. Hold records must survive attachment/account cascades and ordinary reader lease expiration.
3. Per-file cleanup and user-prefix cleanup must both consult the durable hold, and defer fail-closed if lookup is unavailable.
4. Do not clear a hold based on timeout, stale job status, lease expiry, or a missing PID alone.
5. Clear holds only after positively establishing that the process identity and any permitted descendants are no longer capable of reading the source. Unknown identity, reboot/host identity mismatch, or failed verification means manual recovery and continued protection.
6. Keep lock ordering documented and consistent; avoid holding database locks while doing storage I/O or process inspection.
7. Ingress must persist upload lease and extraction-job intent before object-storage write, using a recoverable staging protocol. The attachment and job finalization must be atomic or reconciled without orphaning source data.

## Proposed implementation stages
- Stage A: selectively transplant the durable processing-job state machine and migration, reconcile migration revision IDs after `0091_posthog_analytics_consent`, and add model imports.
- Stage B: design and implement a durable execution-hold schema and recovery protocol with explicit host/boot/process identity. Process containment must account for descendants; if this cannot be demonstrated, leave holds unresolved.
- Stage C: integrate hold acquisition/release with the supervised parser, fail closed on uncertain termination, and protect materialized source paths.
- Stage D: add cleanup checks for both object-key deletion and user-prefix deletion, deferring work on active or unresolved holds.
- Stage E: add tests covering exception propagation across the materialization context manager, individual file cleanup, account-prefix cleanup, DB failures, recovery, and uncertain process state.
- Stage F: reconstruct upload ingress with a transactional staging flow, verify privacy/security and migrations, run required CI, and independently review the complete diff.

## Explicitly disabled
No broker/worker/dispatcher/scheduler/reconciler or cleanup runtime activation, no hosted migrations, no deployment, and no production service/database changes.

## Known blockers
- Direct child containment does not establish containment of all descendants.
- The original long-lived PR branch diverged materially from current main and must not be blindly merged or rebased.
- Ingress currently performs object storage and synchronous extraction without a durable processing-job handoff.
- Migration revision collision in the original PR must be reconciled against main's PostHog consent migration.
