# CHAT-012 — PostgreSQL Storage Resource Guard Implementation

Status: execution plan; implementation pending.

## Objective

Serialize upload admission, reader access, durable parser holds, and physical cleanup through durable PostgreSQL resource guards. A database lease token alone cannot stop an external storage delete already in flight; uncertain deletion must remain blocked until reconciliation proves the worker stopped or the storage provider supplies a conditional/version-scoped delete contract.

## Source-audit invariants

- Reader admission locks uploader/reader User rows in ascending ID order, then Workspace, then FileAttachment. It reads/creates the per-file reader fence while the FileAttachment row is locked.
- File deletion locks actor/uploader User rows in ascending ID order, then Workspace, then FileAttachment; deletion intent, outbox enqueue, and reader-fence advancement are committed together.
- Parser-hold operations currently follow User → UploadLease → DurableParserHold → FileAttachment.
- Upload currently creates a local staging path and streams request bytes before the later User lock and UploadLease creation. Admission must move before staging and byte acceptance.
- Cleanup currently checks reader/upload/compensation state in separate sessions before provider deletion. A durable deleting barrier must be committed before external I/O, with no DB transaction held during that I/O.
- Expired cleanup workers are quarantined as unresolved; do not automatically reclaim an external delete that may still be running.
- Prefix cleanup must remain operable after the User row has been deleted.

## Lock-order design gate

Do not introduce guard locks until a single acyclic total order is proven against every caller and cascade. The order must cover User, Workspace, account-prefix guard, object guard, UploadLease, DurableParserHold, FileAttachment, reader-fence rows, and any additional rows acquired by account deletion, workspace retention, parser workers, or cleanup dispatch.

Guard acquisition must be deterministic: canonicalize resource keys, acquire multiple guards in lexical order, and create absent rows race-safely using INSERT ... ON CONFLICT DO NOTHING followed by SELECT FOR UPDATE in the same transaction. Do not assume SELECT FOR UPDATE locks a missing row.

Account-prefix cleanup must not depend on a live User row. The guard key must retain stable account identity and storage-profile scope independently of User-row existence.

## Required integration sequence

1. Map all lock-taking callsites and cascades; prove a global acyclic order and document every edge.
2. Add guard model, migration, canonical key derivation, race-safe acquisition, and transaction helpers.
3. Move upload admission ahead of staging/streaming; persist durable admission before releasing the DB connection, while never holding a DB connection across request-body streaming.
4. Integrate reader admission and parser-hold create/activate/source-open/finalize with the same prefix/object guard protocol.
5. Integrate file and account cleanup: commit deleting barriers before external storage I/O; clear only after verified completion; quarantine uncertain worker termination.
6. Add independent PostgreSQL session tests for all race pairs, multi-worker contention, process interruption, stale workers, and deadlock/lock-order behavior.
7. Validate migrations and focused test suites on the PR head. Do not apply migrations to production.

## Non-goals and safety

- No production migration execution, deployment, secrets, or customer-data access.
- No automatic reopening of deleting/blocked guards after timeout.
- No assumption that a DB fencing token can fence external provider operations.
- Do not merge until the complete protocol and focused PostgreSQL tests pass.
- Keep the existing PR #832 Open/Draft/Unmerged until the new implementation is complete and reconciled.

## Current unresolved work

- Prove the total lock order across User/Workspace/guards/UploadLease/DurableParserHold/FileAttachment/fence rows and account deletion cascades.
- Trace every upload and cleanup entry point, including compensation and account deletion paths.
- Confirm provider capabilities for conditional or generation-scoped delete before defining any automatic recovery path.