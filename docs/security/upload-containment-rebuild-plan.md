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

1. **Use a pre-attachment hold.** Its immutable pre-parser identity is rooted in the authoritative `UploadLease`: hold ID/generation, upload lease ID/generation, owner/tenant identity, object-key digest, the hash of the live worker claim token, exactly one parser invocation ID, and host/boot/containment identity plus a unique nonce. `attachment_id` is nullable and absent before parser completion; it is not part of the pre-parser identity.
2. **Establish the parser claim and hold atomically before source access.** In one database transaction, lock/revalidate the actual owner and `UploadLease` under the repository's established account-deletion lock order. Require `status=processing`, the exact lease generation, matching owner and object-key digest, and the hash of the live worker token. The current `UploadLease` processing claim is authoritative for exactly one parser invocation in this initial design; do not invent a separate job table or accept caller-supplied job IDs/generations/token hashes as proof. Create the `preparing` hold bound to that validated claim in the same transaction. The lease claim and hold must commit or roll back together. No parser/helper may materialize or open source bytes before this commit.
3. **Activate only after fresh revalidation and placement proof.** In a separate admission transaction, lock/re-read the persisted lease and hold, verify the same live lease generation/token hash and every immutable hold identity, and transition the hold to `active` with compare-and-swap semantics. The parser may proceed only after that transaction commits and trusted containment placement has been independently verified. If any step is interrupted or cannot be proven, retain the hold as `unresolved`; do not open the source or attempt release.
4. **Bind the attachment exactly once at finalization.** The current upload route creates `FileAttachment` after extraction and before later embedding/indexing I/O. After extraction succeeds, one transaction must lock/revalidate the same lease and hold, verify lease generation/token hash and parser invocation identity, create the attachment, bind its new ID to the hold exactly once, and finalize the lease to `committed` with that same attachment ID. All writes commit or roll back together. A failed or stale finalization leaves the source retained and the hold unresolved; it must not create a committed attachment or authorize cleanup. After binding, the attachment ID is immutable.
5. Ensure every parser and helper descendant is placed in the delegated containment subtree before source access. If placement cannot be confirmed, fail closed before opening the source.
6. A trusted verifier must independently confirm the exact containment group is empty after kill/reap, using kernel-observed state. Direct-child exit alone is insufficient.
7. Release must be an atomic, generation-bound transition authorized only by verifier evidence matching the exact hold, authoritative lease claim, parser invocation, host/boot, and containment identity. Caller labels/timestamps cannot authorize release.
8. Any controller crash, host reboot, cgroup permission/delegation loss, identity mismatch, stale token, or inconclusive verifier result leaves the hold unresolved and source retained.
9. Recovery may reconcile metadata only after proving the old containment domain cannot continue reading. No timeout-only reclaim or cleanup.
10. Keep all worker integration inactive until an isolated Linux PoC, independent review, migration review, and exact-head CI are complete.

The exact transaction boundaries and lock order must be checked against the repository's actual database model and isolation level before implementation. This is a design contract, not a claim that the current worker or schema implements it. Any future fan-out or independent retry semantics require a separately persisted claim model and a new reviewed design.

## Required test matrix

- Atomic claim/hold admission: actual processing lease claim and pre-attachment hold commit together; injected failure rolls both back.
- Ordering: hold admission and verified containment precede source open; an early source-open attempt is denied.
- Attachment finalization: attachment is created after extraction, bound once to the hold, and committed with the same lease; transaction failure rolls all writes back.
- Identity and generation: stale lease token/generation, wrong owner/object digest, wrong parser invocation, or second attachment binding is rejected.
- Placement-before-open: parser and every descendant are inside the cgroup before source bytes are opened.
- Descendant kill: nested helpers are killed; kernel reports `populated 0` only after all descendants exit.
- Supervisor crash and abrupt parent death.
- Parser hangs, ignores graceful termination, and spawns grandchildren.
- cgroup delegation revoked / permission denied / controller unavailable.
- host reboot and boot-ID change.
- verifier unavailable, stale, forged, or bound to another hold/job/generation.
- concurrent cleanup/read and independent database-session races.
- transaction crash windows around hold commit, cgroup creation, parser start, attachment finalization, verifier result, and release.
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
