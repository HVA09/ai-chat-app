# Durable parser-hold lifecycle — inactive design specification

**Status:** proposal only; not an implementation or activation authorization.  
**Scope:** design the durable ownership protocol that must exist after a release-grade Linux containment proof and before any upload parser worker can be connected.

## 1. Non-negotiable safety invariants

1. **Hold before bytes:** a parser must not materialize, open, map, or otherwise access source bytes until a durable hold has been committed and the worker has independently confirmed ownership of the matching job claim.
2. **One staged identity chain:** every transition and proof record is bound to `hold_id`, `hold_generation`, `upload_lease_id`, `upload_lease_generation`, the authoritative claim identity, `parser_invocation_id`, `owner/tenant namespace identity`, `object_key_sha256`, `host_id`, `boot_id`, `containment_id`, and a unique nonce. `attachment_id` is deliberately absent before parser completion because the current upload route creates the attachment after extraction and before the later embedding/indexing I/O; it is bound exactly once during atomic finalization. These are distinct identity domains; one generation value must never stand in for another.
3. **No caller-authorized release:** caller-supplied state labels, timestamps, booleans, PID exit codes, or “cleanup succeeded” strings are never sufficient evidence to release a hold.
4. **Fail closed:** missing, stale, contradictory, unverifiable, or identity-mismatched evidence leaves the hold unresolved and the source retained.
5. **No PID-only proof:** direct-child exit/reap is not proof that descendants have stopped accessing source bytes.
6. **No cross-generation reuse:** stale upload leases, job claims, hold generations, parser invocations, and recovery attempts cannot mutate or authorize a newer identity chain.
7. **Atomic admission:** upload lease ownership, job claim, and hold admission must be transactionally coordinated so no committed processing claim exists without its matching durable hold.
8. **No implicit cleanup:** storage deletion is a separate operation, permitted only after a verifier-bound release decision and an independent cleanup eligibility check.

## 2. Proposed state machine

| State | Meaning | Permitted next state |
|---|---|---|
| `preparing` | Durable hold row exists; parser admission is not yet authorized | `active`, `unresolved` |
| `active` | Matching upload lease, job claim, parser invocation, and containment identity are committed; parser may be admitted | `unresolved` |
| `unresolved` | Work or containment outcome is uncertain; source remains retained | `released_verified` only after fresh independent verification |
| `released_verified` | Trusted verifier has persisted a complete, identity-bound proof | terminal; cleanup remains separately gated |

A transition must use compare-and-swap semantics over state, hold generation, upload lease generation, and job claim generation. Terminal or superseded generations must not be reopened. Any transition not explicitly listed above is rejected.

## 3. Admission protocol (design)

### 3.1 Pre-attachment hold is the selected design

Use a pre-attachment hold rooted in the durable upload lease, not a placeholder `FileAttachment`. The current upload route creates `FileAttachment` after extraction and before later embedding/indexing I/O. Creating a pending attachment before parsing would introduce a new partially-visible attachment state and require auditing every read/download/list path; that is unnecessary for parser source protection and is not selected here.

At admission, the authoritative source identity is `upload_lease_id` + `upload_lease_generation` + current owner/tenant identity + `object_key_sha256`. The hold also binds its own `hold_generation`, one parser invocation ID, the authoritative claim identity, host/boot/containment identity, and nonce. `attachment_id` is nullable/unbound in `preparing` and `active` pre-finalization states. It may be bound once, in the same transaction that creates/finalizes the attachment and transitions the upload lease to `committed`; after binding it is immutable. A hold must never be authorized by an attachment ID supplied by a caller.

### 3.2 Atomic admission and claim authority

1. In one database transaction, lock/revalidate the actual `UploadLease` row and its owner under the repository's established account-deletion lock order. Require `status=processing`, the exact lease generation, matching owner, matching object-key digest, and the hash of the live worker token. A stale generation, missing owner, or token mismatch rejects admission.
2. The current `UploadLease` claim is the authoritative job claim for exactly one parser invocation in this initial design. Do not invent a separate job table or accept caller-provided `job_id`, claim generation, or token hash as proof. If future fan-out or independent retry semantics are introduced, they require a separately persisted claim model and a new reviewed design.
3. Create the `preparing` hold in the same transaction, binding the validated lease claim, unique hold generation, parser invocation ID, object digest, and owner/tenant identity. The lease claim and hold must commit or roll back together.
4. Commit before any parser/helper can materialize or open source bytes.
5. A separate admission step re-reads and locks the persisted lease and hold; verifies the same live lease generation/token hash and all hold identities; then moves the hold to `active` using a conditional update. The parser may proceed only after that transaction commits and containment placement is independently verified.
6. The worker requests a delegated cgroup subtree and creates the containment record. The source remains unopened until the helper and every parser descendant are confirmed inside the intended containment boundary and the supervisor has recorded the matching containment identity.
7. If any step is interrupted or cannot be proven, move/retain the hold as `unresolved`; do not open the source or attempt release.

### 3.3 Attachment finalization and identity binding

After extraction succeeds, and before any later embedding/indexing I/O that follows attachment creation, one database transaction must lock/revalidate the same lease and hold, verify lease generation/token hash and parser invocation identity, create the `FileAttachment`, bind its new ID to the hold exactly once, and finalize the lease to `committed` with that same attachment ID. All writes must commit or roll back together. A failed or stale finalization leaves the source retained and the hold unresolved; it must not create a committed attachment or authorize cleanup. Normal attachment read/download paths only see the row after this transaction commits.

The exact transaction boundary and lock order must be checked against the repository's actual database model and isolation level before implementation. The inactive foundation may persist identity fields, but fields supplied by a caller are not proof that the referenced lease/claim is current or owned. This document does not assert that the current worker or schema implements this protocol.

## 4. Evidence required for verified release

The verifier must be an independent component, not the parser worker asserting its own success. A release proof must include:

- exact hold ID/generation, upload lease ID/generation, authoritative lease-claim generation and token hash, parser invocation ID, owner/object digest, and (when finalized) the once-bound attachment ID;
- host and boot identity, plus the unique cgroup/containment identity;
- kernel-observed membership of the parser helper and all descendants in the intended subtree before source access;
- a recorded source-access boundary proving no source bytes were opened before containment admission;
- kernel-observed termination of the entire subtree, including a successful empty-population observation (not merely a successful write to `cgroup.kill`);
- supervisor-loss and parser-failure scenarios with the same whole-tree termination guarantee;
- evidence freshness, monotonic sequence or nonce, verifier identity/version, and tamper-evident linkage to the full hold identity;
- explicit negative results for escape attempts, permission loss, stale generations, and mismatched host/boot/cgroup identities.

Evidence must be persisted before the conditional `unresolved → released_verified` transition. A verifier timeout, reboot, host replacement, unavailable cgroup controller, or incomplete observation is an inconclusive result and therefore keeps the hold unresolved.

## 5. Recovery and concurrency rules

- Recovery must acquire a generation-scoped lease and re-read the hold, upload lease, authoritative claim, optional once-bound attachment, parser invocation, and proof in a fresh database transaction.
- A recovery lease is not a release proof. It only serializes recovery attempts.
- A restarted process on a different boot identity cannot reuse the prior host's in-memory or PID observations.
- Duplicate delivery is idempotent only for the exact same upload lease, job claim, hold generation, and parser invocation identity.
- Stale workers may not renew claims, change hold state, or write proof for a superseding generation.
- Concurrent cleanup must re-check the verified-release record and attachment/object identity immediately before deletion; cleanup must not infer release from job completion.
- Database races must be tested with independent sessions, including claim-vs-hold admission, stale claim takeover, verifier-vs-recovery, and cleanup-vs-new hold admission.

## 6. Required test matrix before any integration

| Area | Positive case | Negative/fault case |
|---|---|---|
| Atomic admission | actual upload lease claim and pre-attachment hold commit together | injected failure rolls back all |
| Ordering | hold and containment admission precede source open | source-open attempt before admission is denied |
| Identity | proof matches every immutable identity field; attachment is bound once at finalization | one-field mismatch or second attachment bind rejects release |
| Generation fencing | current lease/claim/hold generations can transition | stale generation or invocation cannot mutate state |
| Descendants | helper and descendants remain in subtree | attempted escape or untracked descendant blocks release |
| Supervisor loss | independent observer proves subtree empty | observer loss/timeout leaves hold unresolved |
| Host lifecycle | same-boot recovery follows verified evidence | reboot/host change invalidates old observations |
| Database concurrency | independent sessions serialize correctly | race cannot produce released state without proof |
| Cleanup | only verified hold is cleanup-eligible | missing/stale proof prevents deletion |
| Regression | existing upload, download, authorization, and retention behavior remains intact | protected file routes and tests remain unchanged |

Tests must include crash injection at every boundary between transaction commit, cgroup creation, source access, parser exit, proof persistence, release transition, and cleanup eligibility.

## 7. Acceptance gates

Implementation is blocked until all of the following are independently demonstrated:

- a disposable Linux host provides a delegated cgroup-v2 subtree with the required controllers and writable control files;
- a release-grade PoC demonstrates source-open ordering, helper/descendant placement, escape resistance, whole-tree kill, independent observation, supervisor-loss behavior, and fail-closed behavior under permission loss and reboot;
- the lifecycle and verifier contract are implemented and reviewed without enabling a worker;
- all database, recovery, race, stale-token, and cleanup tests pass;
- backend CI, Playwright, CodeQL, and migration-graph checks pass on the exact proposed head SHA;
- independent security review signs off on the exact code and evidence.

A successful local PoC does not establish that a hosted production platform delegates equivalent cgroup controls. Platform-specific proof and a separately approved deployment decision would still be required.

## 8. Explicitly out of scope

This specification does not create migrations, change runtime code, connect routes/queues/schedulers, start workers, enable dispatch/reconciliation, execute cleanup, alter hosted infrastructure, or authorize production changes. It does not modify the protected file router or its tests. No release path is enabled by this document.
