# Upload containment and durable-hold rebuild plan

Status: design checkpoint only; no runtime activation.

Base: `b3cc8b5a00fe8911cc95b1714a0dc659768ad6ea`
Branch: `integration/upload-hold-rebuild-clean-20261203`
Tracking issue: #768

## Scope and non-negotiable constraints

- Rebuild from current `main`; do not transplant the diverged PR #818/#813/#811/#767 histories wholesale.
- Do not modify `ai-backend/app/routers/files.py` or `ai-backend/tests/test_files.py`.
- Do not change current upload request behavior, production configuration, secrets, permissions, hosted databases/storage, or deployment.
- Do not add or activate a worker, broker consumer, dispatcher, scheduler, reconciler, or cleanup runtime.
- A database lease expiry, child-process exit, caller-supplied release label, or timestamp is not proof that source readers have stopped.
- Keep source objects and durable holds when termination or containment evidence is uncertain.

## Current-main facts inspected

- `UploadLease` persists ingress/worker ownership metadata, generation, token hash, expiry, and optional attachment identity.
- `upload_leases.py` provides compare-and-swap queue/claim/heartbeat/finalize operations. Claim only takes queued work; expired processing work is deliberately not reclaimable because timeout does not prove the previous worker stopped.
- `mark_upload_lease_cleanup_pending` documents that the caller must prove the worker stopped; the helper itself does not fence an external process or delete an object.
- `FileAttachmentReadLease` and `file_read_leases.py` protect ordinary readers from physical cleanup, but do not establish process-tree containment for an isolated parser.
- The current `main` tree does not contain the old PR-only `upload_processing_worker.py`, `durable_parser_holds.py`, `file_extraction_supervisor.py`, or `storage_resource_guard.py` paths. Rebuild must therefore be designed against current-main abstractions, not assume those modules already exist.
- The existing upload lease and cleanup-outbox records are durable bookkeeping, not proof that a parser process tree has stopped.

## Required architecture before implementation

1. Define a hold record with immutable identity binding: hold ID, upload lease ID, lease generation, attachment/object identity, host identity, boot identity, containment-group identity, parser invocation identity, and verifier evidence digest.
2. Acquire and commit the hold in the same transaction that establishes the finalized attachment and queue ownership, before any parser/helper can materialize or read source bytes.
3. Ensure every parser and helper descendant is placed in the delegated containment subtree before source access. If placement cannot be confirmed, fail closed before opening the source.
4. A trusted verifier must independently confirm the exact containment group is empty after kill/reap, using kernel-observed state. Direct-child exit alone is insufficient.
5. Release must be an atomic, generation-bound transition authorized only by verifier evidence matching the exact hold, job claim, host boot, and containment identity. Caller labels/timestamps cannot authorize release.
6. Any controller crash, host reboot, cgroup permission/delegation loss, identity mismatch, stale token, or inconclusive verifier result leaves the hold unresolved and source retained.
7. Recovery may reconcile metadata only after proving the old containment domain cannot continue reading. No timeout-only reclaim or cleanup.
8. Keep all worker integration inactive until an isolated Linux PoC, independent review, migration review, and exact-head CI are complete.

## Required test matrix

- Placement-before-open: parser and every descendant are inside the cgroup before source bytes are opened.
- Descendant kill: nested helpers are killed; kernel reports `populated 0` only after all descendants exit.
- Supervisor crash and abrupt parent death.
- Parser hangs, ignores graceful termination, and spawns grandchildren.
- cgroup delegation revoked / permission denied / controller unavailable.
- host reboot and boot-ID change.
- verifier unavailable, stale, forged, or bound to another hold/job/generation.
- stale lease token and stale generation cannot heartbeat, finalize, or release.
- concurrent cleanup/read and independent database-session races.
- transaction crash windows around hold commit, queue commit, parser start, verifier result, and release.
- all inconclusive paths retain source and hold; no destructive cleanup is authorized.

## Acceptance gates

- A disposable Linux host with delegated cgroup v2 passes the PoC using raw evidence; a generic `cgroup2fs` mount or root prompt is not enough.
- Independent reviewer signs off on verifier trust boundary and process-tree lifecycle.
- Migration graph and rollback behavior are reviewed; no hosted migration is run during this work.
- Backend, Playwright, and CodeQL checks pass on the exact candidate SHA.
- Protected file paths remain byte-for-byte unchanged.
- Runtime activation remains a separate, explicitly reviewed decision after all gates pass.

## Current disposition

Design only. No parser worker, scheduler, dispatcher, reconciler, cleanup consumer, hosted migration, deployment, or production configuration is enabled by this plan.
