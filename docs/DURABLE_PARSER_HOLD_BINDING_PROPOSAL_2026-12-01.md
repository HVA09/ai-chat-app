# Durable parser hold binding proposal — review gate (2026-12-01)

Status: design proposal only. No migration or runtime implementation in this document.

## Problem
The current hold record is anchored to an object guard but its optional `processing_job_id` is free-form text. The hold cannot reliably prove which persisted job and upload source it protects. The existing guard identity (profile, namespace, object key, identity version) is indirect, and release evidence is not authenticated merely because code/timestamp columns are populated.

## Preferred relational strategy
Avoid denormalizing mutable source identifiers into the hold if they can be resolved through immutable/unique relations:
- Hold -> guard (existing restrictive FK).
- Hold -> extraction job (required FK after compatibility/data audit).
- Job -> upload lease (existing restrictive FK).
- Lease -> finalized attachment (existing relationship).
- Attachment -> storage profile and object key (validate exact identity against guard under shared locks).
- Job stage/revision and hold generation/token form the fenced processing attempt identity.

A migration should not force a non-null job FK until the existing row inventory and fixtures/data migration plan are known. First introduce nullable FK/index, audit all rows, backfill or quarantine invalid rows, then tighten requiredness in a subsequent migration when safe.

## Identity validation at admission
Before materialization/parser start, in one short transaction and under consistent serialization locks:
1. Lock owner (if still present), lease, job, attachment, then namespace guard and object guard; reconcile lock ordering with existing account deletion, job claim, and cleanup paths before implementation.
2. Validate job stage=extract, lease finalized/committed, attachment identity and ownership, object key equality, profile identity, guard identity_version and active states.
3. Reject stale generation/token or any mismatch; never infer identity from filename alone.
4. Persist hold and exact binding, commit; only afterward materialize and expose source bytes.

## Trusted release proof contract
Release must not accept free-form code, PID, timestamp, or a worker assertion. Define a verifier result type that is only produced by the containment-verification module, including:
- hold/job IDs and generations, exact token hashes/IDs;
- host instance and boot identity;
- containment backend/type and exact boundary ID;
- verification time, verifier version, and evidence digest/record;
- verified-empty boundary state (not merely direct-child exit).

A recovery path must conservatively set unresolved when host/boot/boundary continuity is lost. Do not automatically release on timeout, lease expiry, process disappearance, or restart. An auditable manual recovery remains a separately authorized and reviewed process, not an ordinary worker transition.

## Containment acceptance
The parser must run in an enforced boundary that covers descendants and open file descriptors. A candidate Linux cgroup v2 boundary must be verified to be delegated, writable and enforceable on the target runtime. Require successful kill operation and independently verified empty boundary before release. If the platform cannot prove this, parser execution remains disabled. Direct-child terminate/kill/join is insufficient.

## Tests before integration
- job/lease/attachment/guard identity mismatch and null linkage rejected;
- stale job generation, hold generation and release token rejected;
- preparing/active/unresolved block both object and prefix cleanup;
- admission-vs-cleanup serialized at shared namespace/object locks;
- source hold survives ordinary read-lease release, account/attachment metadata deletion and worker process crash;
- verifier rejects incomplete evidence, host/boot mismatch, boundary mismatch, nonempty boundary and stale generation;
- verified release can occur once and only once;
- DB errors fail closed;
- upgrade/downgrade tested on clean PostgreSQL and both migration branches merged;
- no hosted runtime activation until separate acceptance.

## Execution order
1. Validate migration graph, lock order, row inventory and attachment/profile identity rules.
2. Implement relational binding in isolated migration/model change with PostgreSQL tests only.
3. Implement admission identity validator and tests; no parser invocation.
4. Implement verifier interface and mocked negative tests, then disposable local containment experiment.
5. Implement route-level atomic ingress only after these gates.
6. Independent review; remain Draft until acceptance.
