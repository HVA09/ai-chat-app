# Durable parser hold lifecycle and release-proof API design

Status: design checkpoint only; no runtime activation or migration.
PR: #813 — integration/upload-durable-hold-20261130

## Scope and safety boundary

This document specifies the minimum API/state contract for durable parser holds. It does not implement transitions, attest containment, authorize hold release, or change hosting. The current direct-child supervisor is not a process-tree proof source. Parser admission and production worker integration remain blocked pending a separately validated containment boundary and independent review.

## Identity binding

A hold must be bound to one immutable source/job identity, validated before source materialization:
- hold ID and monotonic hold generation;
- storage resource guard ID and generation;
- storage profile identity;
- namespace and object key;
- upload lease ID and committed status;
- attachment ID and user ownership;
- processing job ID, stage, stage revision, claim generation, and owner-token verification;
- containment controller identity, host-instance identity, host boot identity, and per-job containment ID (only after containment is provisioned).

The existing nullable job FK and service checks are a partial binding, not proof that every relationship is constrained at the database boundary. Constraints and locking must be reviewed before implementation.

## State machine

- preparing: durable admission transaction exists and fences cleanup; source must not be exposed to a parser until admission is committed and containment is provisioned.
- active: a trusted containment verifier has attested the exact hold/job/host/boot/containment identity and the parser is admitted inside that boundary.
- unresolved: execution or controller status is uncertain; source remains protected and no release is allowed.
- released_verified: terminal release state, reached only after trusted evidence establishes that the containment boundary is empty and the identity matches this hold's current generation.

Allowed transitions:
- preparing -> active only through an authenticated verifier-backed activation operation.
- preparing -> unresolved on ambiguous provisioning or startup failure.
- active -> unresolved on timeout, supervisor/controller loss, host identity mismatch, crash, or ambiguous evidence.
- active -> released_verified only through verifier-backed verified release.
- unresolved -> active only after recovery proves the same identity and safely resumes the protected operation; otherwise remain unresolved.
- unresolved -> released_verified only after verifier-backed recovery proves boundary emptiness for the same host/boot/containment identity, or an audited recovery protocol explicitly designed for host-loss cases. Missing cgroup, reboot, or PID disappearance alone never suffices.

No arbitrary state update or caller-provided evidence string may authorize release.

## Proof API contract (conceptual)

The trusted containment verifier must be the only component able to construct an accepted release proof. The persistence API should accept a verifier-owned proof object, not a raw caller string. Proof validation must bind:
- verifier identity/version and authenticated invocation;
- hold ID and generation;
- processing-job ID and fencing generation;
- host-instance and boot ID;
- containment kind and unique containment ID;
- evidence that the boundary is empty (kernel/runtime-backed, not PID enumeration);
- timestamp and bounded freshness policy;
- evidence integrity and replay protection.

Persistence should record a concise evidence code/reference, verified timestamp, verifier version, and proof digest/reference, not untrusted free-form claims. Proof storage and audit retention policy require review.

## Locking and fencing

Preserve and document a single lock order across admission, cleanup, transitions, and recovery. All transition APIs must compare hold generation and job claim generation/token, reject stale owners, and serialize with cleanup fencing. Never perform external storage or containment I/O while holding unnecessarily broad DB locks. Provisioning/verification must be structured as bounded phases with durable intermediate state and recovery.

## Fail-closed conditions

Keep the hold protected and mark unresolved when any of these occur: verifier unavailable; cgroup delegation unavailable; containment ID missing or reused; host/boot mismatch; boundary cannot be proven empty; controller crash; evidence stale, invalid, or replayed; DB transition conflict; process-tree escape or descendant observed outside boundary.

## Acceptance tests before implementation

- valid and invalid transition matrix and database constraints;
- stale hold generation and stale worker claim rejected;
- forged caller-supplied proof cannot release;
- proof replay rejected;
- host/boot/containment mismatch rejected;
- controller crash, worker crash, host reboot, PID reuse, cgroup missing/permission denied, and descendant escape fail closed;
- cleanup/admission/recovery race tests using independent DB sessions;
- durable protection persists across account or attachment deletion workflows;
- independent security review of schema, verifier trust boundary, locking, recovery, and auditability.

## Explicitly excluded

No hosted migrations, deployment, runtime activation, parser worker integration, broker/dispatcher/scheduler/reconciler activation, Render/Supabase/Upstash changes, or changes to original PR #767 or #811 branches.