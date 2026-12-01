# Durable parser hold — implementation checkpoint (2026-12-01)

## CI snapshot

Verified GitHub Actions on integration head `e0efeb913a43ee2d7429a905b5020a7422d6f0fa`:
- backend job: success (pip-audit, compileall, Alembic upgrade, ORM/schema comparison, migration downgrade/re-upgrade, backend tests)
- frontend: success (npm tests and build)
- SDK: success (Python and JavaScript)
- preview-builder: success
- production-compose validation/build: success
- Playwright isolated browser/backend integration: success
- CodeQL Python and JavaScript/TypeScript: success

This evidence applies only to the cited commit; it does not validate parser containment or hosted/runtime operations.

## Observed model gaps

- `DurableParserHold.processing_job_id` is currently nullable text without a foreign key.
- Hold rows only have a preparing admission path. Activation, recovery and trusted verified release are not implemented.
- The hold does not directly bind the storage-profile/namespace/object identity and attachment/upload lease identity; guard -> object identity is indirect.
- Release evidence columns and DB constraints establish presence, not authenticated evidence provenance.
- Existing worker currently uses ordinary file read lease materialization and isolated extraction; it is not wired to durable parser holds.
- Upload ingress is not converted to atomic asynchronous admission/dispatch.

## Next implementation sequence (do not activate runtime)

1. Design relational binding for hold to persisted extraction job and canonical object guard, with stable identity snapshot (profile, namespace, object key, guard identity version, lease, attachment) and enforceable constraints. Avoid duplicated mutable identity fields where a composite constraint/FK can bind them.
2. Build hold state transition service: preparing -> active; recovery -> unresolved; and release only through a verifier-produced structured proof tied to host/boot/containment/job/hold generations. Arbitrary caller-supplied evidence strings must not authorize release.
3. Verify lock order and transaction ownership for job, lease, attachment, guard and hold; keep all external storage/parser I/O outside DB locks and connections.
4. Add PostgreSQL integration tests for identity mismatch, stale generation, duplicate transitions, guard cleanup/admission race, host/boot recovery ambiguity and release-proof validation.
5. Evaluate process-tree containment in a disposable local test environment; require verifiable empty containment before release. Fail closed if the platform cannot provide this. Do not presume hosted Render support.
6. Only then implement atomic async ingress, keeping existing route compatibility and response contract under tests.
7. Keep dispatch, parser worker, reconciler and cleanup consumers inactive until independent acceptance review.

## Safety

Draft PR only. No main merge, hosted migrations, deployments, hosted storage access, worker/dispatcher/reconciler activation, cleanup runtime, or production data changes.
