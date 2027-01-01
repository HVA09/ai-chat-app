# CHAT-012 — PostgreSQL Storage Resource Guard Implementation

Status: source audit and design only; no CHAT-012 runtime implementation is included in PR #868. Global lock proof remains the execution gate.

## Objective

Serialize upload admission, reader access, durable parser holds, and physical cleanup through durable PostgreSQL resource guards. A database lease token alone cannot stop an external storage delete already in flight; uncertain deletion must remain blocked until reconciliation proves the worker stopped or the storage provider supplies a conditional/version-scoped delete contract.

## Source-audit invariants

- Reader admission locks uploader/reader User rows in ascending ID order, then Workspace, then FileAttachment. It reads/creates the per-file reader fence while the FileAttachment row is locked.
- File deletion locks actor/uploader User rows in ascending ID order, then Workspace, then FileAttachment; deletion intent, outbox enqueue, and reader-fence advancement are committed together.
- Parser-hold operations currently follow User → UploadLease → DurableParserHold → FileAttachment.
- Upload captures the operation-scoped storage profile/binding before staging, but the current handler still creates the destination/staging path, releases the DB connection, consumes the complete request body into a temporary file, and replaces the destination before it locks User and persists UploadLease. Storage identity capture is not durable admission.
- Cleanup currently checks reader/upload/compensation state in separate sessions before provider deletion. A durable deleting barrier must be committed before external I/O, with no DB transaction held during that I/O.
- Required fail-closed behavior: an expired cleanup operation with uncertain provider I/O must be quarantined as unresolved, never automatically reclaimed. This behavior is not implemented on `main` or either active PR; a temporary candidate was withdrawn.
- Prefix cleanup must remain operable after the User row has been deleted.

## Lock-order design gate

Do not introduce guard locks until a single acyclic total order is proven against every caller and cascade. The order must cover User, Workspace, account-prefix guard, object guard, UploadLease, DurableParserHold, FileAttachment, reader-fence rows, and any additional rows acquired by account deletion, workspace retention, parser workers, or cleanup dispatch.

Guard acquisition must be deterministic: canonicalize resource keys, acquire multiple guards in lexical order, and create absent rows race-safely using INSERT ... ON CONFLICT DO NOTHING followed by SELECT FOR UPDATE in the same transaction. Do not assume SELECT FOR UPDATE locks a missing row.

Account-prefix cleanup must not depend on a live User row. The guard key must retain stable account identity and storage-profile scope independently of User-row existence.

## Confirmed lock edges (source audit at PR #832 HEAD 99d2d132)

- Reader admission: sorted User locks → Workspace lock when applicable → FileAttachment lock; reader-fence counter creation is serialized by the FileAttachment lock in the current acquire/advance call paths.
- Parser-hold lease validation: User → UploadLease; hold transitions then lock DurableParserHold; finalization additionally locks FileAttachment.
- Account/workspace retention: User → sorted Workspace locks → Assistant → AssistantVersion → link/file updates.
- File deletion: actor/uploader User locks → Workspace → FileAttachment; deletion intent/outbox enqueue and reader-fence advance share the transaction.
- Upload admission remains incomplete: User lock and UploadLease persistence occur only after the full request body is staged. Move admission before staging/byte acceptance, while releasing the DB connection during body streaming.
- Cleanup worker checks readers/uploads/compensation and later performs external deletion; the barrier must be serialized with admission and committed before I/O.

These edges are not yet a proof of one acyclic total order. The complete graph must still cover workspace/member/project mutation, parser source-open, upload compensation, reader release/renewal, cleanup claim/barrier/completion, and account-prefix cleanup after User deletion.

## Required integration sequence

1. Map all lock-taking callsites and cascades; prove a global acyclic order and document every edge.
2. Add guard model, migration, canonical key derivation, race-safe acquisition, and transaction helpers.
3. Move upload admission ahead of staging/streaming; persist durable admission before releasing the DB connection, while never holding a DB connection across request-body streaming.
4. Integrate reader admission and parser-hold create/activate/source-open/finalize with the same prefix/object guard protocol.
5. Integrate file and account cleanup: commit deleting barriers before external storage I/O; clear only after verified completion; quarantine uncertain worker termination.
6. Add independent PostgreSQL session tests for all race pairs, multi-worker contention, process interruption, stale workers, and deadlock/lock-order behavior.
7. Validate migrations and focused test suites on the PR head. Do not apply migrations to production.

## Validation snapshot — 2026-12-29

- PR #868 initial documentation-only HEAD: 90ebb03c69b4e3a573e43cf064e4cc8808c5c699.
- Exact-head CI run 52433496344: success.
- Exact-head CodeQL run 52433495752: success.
- These checks validate only the initial documentation commit; they do not validate runtime implementation or the audit comment added afterward.
- No runtime changes or tests are claimed. No production migration, deployment, secrets, customer data, or manually triggered paid CI.

## Withdrawn incremental implementation candidate — 2026-12-31

A bounded Workspace-only Reader Lease renewal change and its tests were briefly added to this branch, then fully reverted after re-reading the governing CHAT-012 execution gate. The current PR diff contains no runtime or test-file changes. Do not treat the withdrawn candidate as implemented or validated.

The source-level issue remains: Workspace-only renewal must serialize with membership revocation and revalidate the live reader ACL. Its implementation belongs in the cohesive protocol after the complete global lock/wait-for proof, not as a partial runtime patch.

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

## Additional source-audit matrix — 2026-12-29

The following paths were re-read on PR #832 HEAD `99d2d132478794d089f141c5a45a903150f5c902`. These are observed current edges, not a proven global lock order.

| Path | Observed lock / state sequence | Guard-design implication |
|---|---|---|
| `routers/files.py::upload_file` | Resolve scope and storage binding → stage full request body / replace local destination → User `FOR UPDATE` → insert/flush UploadLease(`receiving`) → commit/release DB connection → provider put | Durable admission is too late. Move User + resource admission and durable lease before staging/byte acceptance; release DB connection before streaming. |
| `routers/users.py::delete_account` | User lock → retention privatization → sorted Workspace locks → Assistant → AssistantVersion / link and file updates → enqueue per-profile prefix cleanup → delete User → commit | Prefix admission/deletion must serialize before User cascade; cleanup must use stable account identity after User row is gone. |
| `services/project_file_retention.py::privatize_project_attachments` | Workspace lock → discover affected files → Assistant → AssistantVersion / link and file updates | Workspace mutation paths must be reconciled with any proposed guard position. |
| `services/project_file_retention.py::privatize_account_workspace_attachments` | User lock → sorted owned/affected Workspace locks → Assistant → AssistantVersion / link and file updates | Existing User → Workspace → Assistant ordering is an established edge. |
| `services/file_read_leases.py::acquire_file_read_lease` | Sorted uploader/reader User locks → Workspace (shared files) → FileAttachment `FOR UPDATE` → reader-fence counter `FOR UPDATE`/create → insert reader lease | Reader admission must use the same guard barrier as delete/cleanup; preserve the attachment-row serialization of fence creation. |
| Reader release / unresolved / attested termination | Conditional UPDATE of FileAttachmentReadLease in a new session; no User/Workspace/Attachment row lock | These are monotonic close/recovery transitions, but their races with barrier evaluation must be proven safe. Heartbeat expiry is not termination evidence. |
| Reader renewal | Current `main` behavior has separate paths: identity-free/private and authenticated private/workspace-only branches can conditionally UPDATE the lease without the full User → Workspace → FileAttachment lock sequence; project-scoped renewal locks Workspace and revalidates ACL. A bounded renewal candidate was withdrawn from PR #868 on 2026-12-31. | Workspace-only membership revocation vs heartbeat remains an unresolved race/lock-order proof obligation. The complete implementation must be part of the shared guard protocol after the global graph is proven; no candidate test from the withdrawn patch counts as current coverage. |
| `services/durable_parser_holds.py` | Candidate lookup → User lock → UploadLease `FOR UPDATE` → DurableParserHold `FOR UPDATE`; finalization then FileAttachment `FOR UPDATE` | Any guard must be acquired before UploadLease consistently; source-open currently invokes the opener while the lease/hold transaction is still active. |
| Upload provider compensation | Mark UploadLease cleanup_pending → create/update UploadCleanupIntent → commit → provider delete or durable cleanup enqueue → mark cleaned after verified completion | Compensation is a first-class writer/deleter path; it must not bypass prefix/object guards or invert their order. |
| Cleanup outbox worker | Claim StorageCleanupOutbox with `SKIP LOCKED` → commit running lease → inspect reader/upload/compensation state in separate sessions → external delete → lock outbox row → optionally delete FileAttachment and update UploadLease/UploadCleanupIntent → commit | Guard barrier must be committed before external I/O; completion lock order (outbox, attachment, lease, intent) must be reconciled with all producer paths. A DB token cannot fence an external delete already in flight. |

### Explicitly unresolved lock edges

- Complete all UploadLease state-mutator callsites, including worker claim/finalize/cleanup-pending/cleaned transitions and any account-deletion cascade effects.
- Trace every WorkspaceMember/project mutation and any path that locks Assistant/AssistantVersion or FileAttachment in a different order.
- Resolve whether parser source-open can be split into a short guarded authorization/open boundary without holding a DB transaction across blocking provider I/O.
- Define how reader renewals serialize with a deleting guard while preserving fail-closed fence semantics; release/unresolved transitions may remain monotonic if proven.
- Reconcile StorageCleanupOutbox claim/completion with guard acquisition and all UploadCleanupIntent transitions.
- Confirm object-key canonicalization and provider conditional/version-scoped delete support before designing any safe guard reopening.

**No total order is approved by this matrix.** It records the remaining proof obligations. Do not add partial guard locks, migrations, or runtime wiring until the graph is complete and acyclic. No runtime changes or tests are claimed by this documentation update.

## UploadLease mutator and direct-delete callsite audit — 2026-12-29

Reviewed the full UploadLease service and request-compensation paths on PR #832 HEAD `99d2d132478794d089f141c5a45a903150f5c902`.

| Helper | State transition / behavior | Application callsite status |
|---|---|---|
| `create_upload_lease` | INSERT + flush receiving; caller must hold User row lock | Called by request upload admission, currently after staging |
| `queue_upload_lease` | CAS receiving → queued | Definition + tests only; no current app caller found |
| `claim_upload_lease` | CAS queued → processing; increments generation; caller contract requires owner User lock | Definition + tests only; no current app caller found |
| `heartbeat_upload_lease` | CAS processing heartbeat/expiry; caller contract requires coordination with account deletion | Definition + tests only; no current app caller found |
| `mark_upload_lease_cleanup_pending` | CAS receiving/queued/processing → cleanup_pending | Called by request upload compensation |
| `finalize_upload_lease` | CAS processing → committed | Definition + tests only; no current app caller found |
| `complete_ingress_upload_lease` | CAS receiving → committed | Called by request upload finalization |
| `mark_upload_lease_cleaned` | CAS cleanup_pending → cleaned | Called by request compensation and cleanup worker completion |

### Direct object deletion bypass that guard integration must cover

On provider `put_file()` failure, request compensation:
1. transitions UploadLease to cleanup_pending;
2. creates/locks UploadCleanupIntent (User → FileAttachment → UploadCleanupIntent when User exists);
3. commits the durable intent;
4. calls `delete_stored_file()` directly outside a DB transaction;
5. records attempt result and may enqueue the outbox.

The later unfinalized-upload compensation path follows the same durable-intent-then-direct-delete shape. Therefore, guarding only `_run_storage_cleanup_outbox_batch()` is insufficient: both direct request-compensation delete sites must acquire and commit the same object deletion barrier before provider I/O. Ownerless intent enqueue after User deletion must use stable prefix/object guard identity and cannot rely on a live User row.

### Lock-order additions

- Outbox completion: StorageCleanupOutbox row → optional FileAttachment delete → UploadCleanupIntent query/update → UploadLease CAS update.
- Intent enqueue with live User: User → FileAttachment → UploadCleanupIntent.
- Intent enqueue after User deletion: no User lock; FileAttachment → UploadCleanupIntent.
- `record_upload_cleanup_attempt()` is a conditional UPDATE restricted to pending intents; it does not itself lock User or FileAttachment.
- Queue/claim/heartbeat/finalize helpers currently have no application callsites found (definition + tests only). Do not design around them as active production flows without a new callsite audit; retain service-contract tests if they remain public helpers.

This audit narrows the live call graph and identifies a direct-delete bypass that any complete guard integration must close. It still does **not** prove a global acyclic order. No runtime changes or tests are claimed.

## Workspace membership / assistant snapshot / account-deletion audit — 2026-12-29

Reviewed workspace membership, RBAC, project-member, assistant-share, assistant-version restore/delete, account-deletion, and retention paths on PR #832 HEAD `99d2d132478794d089f141c5a45a903150f5c902`.

### Confirmed existing lock sequences

- Workspace membership role changes/removal, invitation revocation, RBAC role changes, assistant workspace-share changes, and project-member mutations serialize through `lock_workspaces_for_update()`, then re-read authorization/membership after acquiring the Workspace lock.
- Project import takes User → Workspace before creating the project.
- Account deletion takes User → workspace locks through account-retention, then Assistant → AssistantVersion → links/files before enqueuing account-prefix cleanup and deleting User.
- Assistant snapshot restore: sorted shared Workspace locks → Assistant `FOR UPDATE` → AssistantVersion `FOR UPDATE` → AssistantFileLink replacement.
- Retention privatization: Workspace → sorted Assistant → sorted AssistantVersion → AssistantFileLink → FileAttachment update.
- Assistant deletion uses the same workspace → assistant context before cascade deletion.
- Workspace membership/RBAC paths generally lock Workspace without locking User; do not introduce a Workspace → User edge.
- Upload cleanup intent enqueue currently locks User (when present) → FileAttachment → UploadCleanupIntent. Ownerless enqueue after User deletion remains supported.

### Deadlock hazards for proposed guards

1. Prefix guard position is unresolved. Account deletion currently follows User → Workspace before it enqueues account-prefix cleanup. If upload takes User → prefix guard → Workspace while account deletion takes User → Workspace → prefix guard, the paths can deadlock. Account deletion and upload admission must acquire/commit the prefix barrier at a compatible point before entering conflicting Workspace chains, or use another formally proven acyclic protocol.
2. Object guard must precede every FileAttachment lock/update and every direct external delete: request compensation, file deletion, retention privatization, and outbox completion. Guarding only the cleanup worker is insufficient.
3. Existing Workspace → Assistant → AssistantVersion order is explicit in source comments. Do not place guards after Assistant in one path and before Assistant in another if both paths later touch object/file state.
4. Workspace membership/RBAC mutations need no storage guard unless their authorization state participates in reader admission; they must continue serializing on Workspace and must not acquire User after Workspace.
5. The final wait-for graph must include User, prefix/object guards, Workspace, Assistant, AssistantVersion, AssistantFileLink, FileAttachment, UploadLease, DurableParserHold, reader leases/fences, UploadCleanupIntent, StorageCleanupOutbox, and account-deletion cascades.

**No complete global acyclic order is proven.** No runtime code, migration, or guard tests were added in this audit.

## Project preview object lifecycle audit — 2026-12-29

A repository-wide search found a second object family: `previews/{project_id}/{artifact_id}/{path}`.

Observed lifecycle on PR #832 HEAD `99d2d132478794d089f141c5a45a903150f5c902`:

- `publish_preview_artifact()` extracts validated files and calls `put_bytes()` for external writes before `register_preview_artifact()` persists metadata.
- `register_preview_artifact()` locks active superseded `ProjectPreviewArtifact` rows, marks them superseded, enqueues per-object cleanup, and commits.
- `expire_preview_artifacts()` locks expired artifact rows and enqueues cleanup.
- `delete_preview_artifact()` enqueues every manifest object, deletes the metadata row, and commits.
- Project deletion holds Workspace, locks its `ProjectPreviewArtifact` rows, enqueues cleanup for all manifest objects, privatizes uploaded files (Workspace → Assistant → AssistantVersion → links/files), then deletes the project and commits.
- Preview object deletions use the common StorageCleanupOutbox worker, but preview publication is a direct external write path and has no UploadLease equivalent.

### Required scope decision

If CHAT-012 covers canonical object keys across storage profiles, it must include `previews/{project_id}/...` and the publish/supersede/expire/delete lifecycle, or explicitly document why this object family is outside the guard threat model. A user-prefix-only implementation would leave preview publish-vs-cleanup races unguarded. The Workspace → ProjectPreviewArtifact lock order must be reconciled with object-guard acquisition.

No runtime changes, migrations, or tests are claimed by this audit.

## Withdrawn serialization candidate — superseded

The earlier candidate that placed Workspace locks before object guards is withdrawn because it conflicts with the stated requirement to acquire all resource guards before domain-row locks. It is retained here only as audit history and MUST NOT be implemented.

The only candidate to investigate is the corrected sequence in **“Correction to the candidate ordering”** below: non-locking preflight → User locks → prefix guards → complete sorted object-guard set → Workspace/domain locks → full revalidation, with bounded rollback/retry if the preflight resource-key set changed.

That corrected sequence remains unproven. No runtime schema, service, migration, or callsite wiring may begin until every producer, reader, compensation, retention, preview, parser, and cleanup path has been checked and the global lock graph is demonstrated acyclic with independent PostgreSQL sessions.

## Agent archive and preview read lifecycle audit — 2026-12-29

### Agent-created project archive

`ai-backend/app/services/tools/registry.py::_create_project_archive` is another user-prefix write path:
- Writes a ZIP locally under the user's upload directory and targets `users/{user_id}/{stored_filename}`.
- Completes quota reads and releases the DB connection, then calls `put_file()` directly without creating an UploadLease or shared prefix/object admission.
- Rechecks project ACL after the external upload; on revocation it directly deletes the object.
- If later attachment/link/project-file persistence fails, exception compensation directly calls `delete_stored_file()` again.
- FileAttachment and ConversationFileLink are persisted only after the object write.

Both compensation deletes need a durable cleanup intent and the same deletion barrier. The archive write needs durable admission before external I/O, while retaining quota checks, ACL revalidation, and the no-DB-connection-during-provider-I/O property.

### Preview artifact read

`projects.py::serve_preview_artifact` reads active `ProjectPreviewArtifact` metadata then calls `read_preview_file()` → `get_bytes()` without a durable preview-reader lease/object guard. A concurrent supersede/expiry/delete can enqueue and execute object cleanup during an in-flight preview read. The route also holds its request DB session across external object read. The guard protocol needs a durable preview read admission before releasing the DB connection, storage read outside the transaction, and release only after response materialization; add independent PostgreSQL tests for preview-read-vs-delete/expiry and read-vs-deleting barrier.

### Required inventory update

CHAT-012 scope now includes normal attachment upload/reader, parser hold/source-open, request compensation, cleanup worker/outbox, project preview publish/read/supersede/expire/delete, and agent-created archive write/compensation. Re-run repository-wide searches for `put_file`, `put_bytes`, `get_bytes`, `open_file`, and `delete_file` after implementation to prove no unguarded callsite remains.

No runtime code, migrations, or tests were changed/claimed in this audit.
## Complete production storage API callsite inventory — 2026-12-29

Repository-wide search on PR #832 HEAD `99d2d132478794d089f141c5a45a903150f5c902` confirmed:
- `put_file`: regular attachment ingress in `routers/files.py` and agent archive creation in `services/tools/registry.py`; startup/smoke scripts are non-request operational checks.
- `put_bytes` / `get_bytes`: project preview publication and serving only, apart from storage service definitions/tests.
- `open_file`: attachment download route and `materialize_file` used by reader-lease paths; startup/smoke scripts also call it.
- `delete_file`: cleanup worker plus direct compensation paths in `routers/files.py` and `services/tools/registry.py`; smoke scripts are separate.
- `delete_user_objects`: account-prefix cleanup worker in `tasks.py`; bulk prefix deletion is one external operation after current lease/intent checks and must acquire/commit a durable prefix `deleting` barrier before provider I/O.

The production inventory is therefore normal uploads, agent archives, preview writes/reads, attachment downloads/materialization, per-object compensation/outbox deletion, and account-prefix bulk deletion. Smoke scripts are not request paths, but should remain explicit operational exceptions. Re-run the inventory after integration and prove every production callsite is behind the appropriate prefix/object/read admission.

No runtime changes or tests were made by this inventory pass.
## Correction to the candidate ordering — 2026-12-29

The earlier candidate listed Workspace locks before object guards, but also said every required guard must be acquired before any domain-row lock. Those two statements conflict because Workspace itself is a domain row. **That candidate ordering is internally inconsistent and must not be implemented as written.**

A more coherent *proof candidate* to investigate is:
1. Non-locking preflight reads discover the complete resource-key set and relevant owner/workspace IDs. Treat this snapshot as advisory only.
2. In one transaction, lock User rows in ascending ID order.
3. Acquire all applicable account-prefix guards in canonical order.
4. Acquire the complete set of object guards in canonical `(storage_profile_id, canonical_object_key_digest)` order.
5. Only then lock Workspace and all other domain rows (Project, ProjectPreviewArtifact, Assistant, AssistantVersion, UploadLease, DurableParserHold, FileAttachment, reader lease/fence, cleanup intent/outbox), following a single explicitly proven order.
6. Revalidate authorization, object manifests, storage profile provenance, and the complete resource-key set under the domain locks. If the preflight set changed, roll back and retry from step 1 with a bounded retry policy; never acquire newly discovered guards incrementally after domain locks.

This is still **unproven**. It must be checked against every callsite, especially project deletion/preview expiry (object keys discovered from manifests), retention (keys discovered from AssistantVersion links), account-prefix cleanup (prefix barrier blocks new admissions before enumerating existing objects), parser source-open, and outbox completion.

Important sub-protocol constraints:
- Prefix guard can serve as the admission barrier for bulk account deletion; it must prevent new prefix writes while admitted operations drain. Do not hold a DB transaction open during external I/O.
- A worker may claim outbox rows with `SKIP LOCKED` in a short transaction, commit/release those locks, then acquire guards in canonical order in a new transaction. Completion must reacquire guards before outbox/attachment/intent/lease rows.
- For preview reads and attachment readers, acquire the relevant object guard and persist a durable read admission before releasing the DB connection; perform storage I/O outside the transaction and release admission after materialization/stream completion.
- Multi-key operations must acquire the entire known guard set in one canonical order; no incremental lock expansion after domain locks.
- Revalidate the preflight key set and authorization after domain locks, otherwise stale preflight may omit a newly linked object.

Until this corrected proof candidate is validated with independent PostgreSQL sessions and all lock edges, there is no approved global lock order and no runtime guard implementation should begin.

## Main-branch cleanup-worker baseline correction — 2026-12-29

A fresh source read of `ai-backend/app/tasks.py` at the current PR #868 base commit `bf419fc0339a7f7c51e1d2ae0673db0d6ecf3a8b` found that `_run_storage_cleanup_outbox_batch()` still selects both due `pending` rows and `running` rows whose `locked_at` is at least 15 minutes old, then replaces the lease token and dispatches `_perform_storage_cleanup()` again. This can overlap an external delete already executing in the prior worker; the new DB token only fences later DB writes, not provider I/O.

**Important status correction (2026-12-31):** the stale-worker quarantine candidate previously present on PR #832 was removed from that branch to comply with the CHAT-012 execution gate. It is not present on `main` or either active PR. Do not represent the mitigation as implemented or deployed.

Acceptance implications for CHAT-012:
- Treat stale-running reclaim on main as an active baseline risk to close, not a solved invariant.
- The cohesive guard implementation must prevent duplicate external deletion even if a worker outlives its DB lease; absent provider-enforced conditional/version-scoped delete, stale workers must be quarantined and the resource remain blocked pending reconciliation.
- Add an independent-PostgreSQL plus controllable-storage test where worker A is paused inside external delete beyond the lease threshold, worker B attempts recovery, and assert B cannot issue a second delete. Also assert late A completion/failure cannot reopen or overwrite a newer/deleting guard.
- Keep PR #832 separate and Draft until its own acceptance and CHAT-012 reconciliation gates are met. No production mitigation is claimed by this documentation update.


## Additional lock-edge audit — reader transitions, parser source-open, and cleanup barrier (2026-12-29)

Source paths were re-read at PR #832 HEAD `99d2d132478794d089f141c5a45a903150f5c902`. This is source-level evidence, not runtime validation.

### Reader lifecycle has distinct lock classes

- `acquire_file_read_lease()` takes sorted User row locks, then discovers/locks Workspace where applicable, then FileAttachment `FOR UPDATE`, and creates/advances the reader fence under the attachment serialization invariant.
- `renew_file_read_lease()` is not one uniform lock path: identity-free private/system renewals use conditional UPDATE predicates; private authenticated renewals can conditionally UPDATE the lease without User/Attachment row locks; shared-project renewals lock Workspace and revalidate ACL before the conditional UPDATE.
- `release_file_read_lease()` and `mark_file_read_lease_unresolved()` use conditional UPDATEs in their own sessions without User/Workspace/Attachment locks.
- Consequence: a global guard protocol cannot assume all reader state transitions take the same User → Workspace → Attachment chain. Define how renew/release/unresolved serialize with an object deleting barrier and fence generation, including the race where a renewal starts before the barrier and commits after its decision. A lease expiry alone is not proof that the reader process stopped.

### Parser source-open currently spans the lease/hold transaction

`open_parser_source_with_hold()` calls `authorize_parser_source_access()`, then invokes the supplied `source_opener()` while the same SQLAlchemy transaction and its User → UploadLease → DurableParserHold row locks remain active. This is an explicit lock-across-I/O boundary, unlike the cleanup worker's short claim transaction. It conflicts with the intended invariant that no DB transaction remains open during potentially blocking storage I/O and may hold lifecycle locks for an unbounded provider-open duration.

Before implementation, specify a two-phase protocol: persist an object-guarded, durable source-open/read admission while authorization and hold identity are locked; commit and release DB resources; open/materialize the source externally; then finalize or release the admission with monotonic evidence. The protocol must prevent hold finalization/deletion from invalidating a source-open already admitted, and must fail closed if process termination cannot be attested. Do not simply move `source_opener()` after commit without a durable admission.

### Cleanup worker barrier is currently a check-then-delete sequence

At PR #832 HEAD, `_run_storage_cleanup_outbox_batch()` claims outbox rows with `SKIP LOCKED` and commits the running lease before invoking cleanup. `_perform_storage_cleanup()` separately checks active reader leases, admitted UploadLease rows, and pending UploadCleanupIntent rows, closes that DB session, and then performs provider deletion. The independent checks are not themselves a durable object/prefix deleting barrier; an admission may race after the checks unless all producers and readers serialize through a committed guard transition.

The cleanup completion/retry path later updates StorageCleanupOutbox by row ID and lease token; attachment/lease/intent finalization must be included in a documented lock order relative to guard acquisition. The database lease token protects DB completion writes only; it cannot stop an already-running provider delete. Do not add stale-worker quarantine as a standalone partial worker change; include it in the cohesive shared guard implementation after the global proof.

### Updated proof obligations

1. Define exact serialization points for reader admission, each renewal class, release, unresolved marking, parser source-open, upload/hold transitions, outbox claim, deletion barrier, external delete, and completion.
2. Show that every producer/read admission either commits before the deleting barrier and is drained, or observes deleting/blocked and refuses; no check-then-act gap may remain.
3. Show that source-open and reader materialization hold durable admission but no DB connection across external I/O.
4. Show completion and compensation reacquire the full canonical guard set before touching domain rows, with no reverse edge to User/Workspace/UploadLease/hold/attachment/outbox locks.
5. Test each interleaving with independent PostgreSQL sessions and controllable storage operations, including renew-vs-delete, release-vs-barrier, parser-open-vs-finalize/delete, and worker-check-vs-new-admission.

The corrected global lock order remains unproven. No runtime guard schema, migration, or partial callsite wiring is approved by this audit.


## Reader lease serialization refinement — 2026-12-29

Source reviewed: PR #832 HEAD `99d2d132478794d089f141c5a45a903150f5c902`, `ai-backend/app/services/file_read_leases.py`.

### Existing fail-closed reader invariants

- `acquire_file_read_lease()` locks uploader/reader User rows in sorted order, locks Workspace when applicable, then locks FileAttachment. It validates `deletion_status == available`, checks current authorization, and persists a lease at the current fence generation before the caller releases its DB connection for storage I/O.
- `current_file_read_fence_generation()` creates/reads the fence counter while the attachment row is locked. `delete_file()` takes the same attachment lock before advancing the fence and committing deletion intent. This serializes the known acquire/advance paths; retain that invariant.
- `renew_file_read_lease()` requires an active, unexpired lease, the exact caller fencing token, a matching current fence generation, and an available attachment. Shared-project renewal additionally locks Workspace and revalidates ACL. Private/system and workspace-only renewal branches use conditional lease UPDATEs without taking User/Attachment locks; the UPDATE row-locks the lease tuple, but there is no common object-guard serialization point.
- `release_file_read_lease()` is a conditional active/unresolved → released transition with the matching fencing token. `mark_file_read_lease_unresolved()` is active → unresolved. These transitions are monotonic and do not reopen admissions.
- `_has_unresolved_reader_leases()` converts expired active rows to unresolved and then blocks on both active and unresolved. Expiry is not proof of termination and is not a cleanup permit.
- `stream_file_with_lease()` closes the body when renewal fails and releases only after the heartbeat worker stops and body close succeeds; uncertain close becomes unresolved. `leased_materialize_file()` persists admission and releases the DB connection before materialization; it releases only after successful materialization/consumer exit, otherwise unresolved.

### Required concurrency proof

1. Reader acquire vs delete/fence advance: preserve the FileAttachment row serialization and prove the lease either commits before deletion (and remains a blocker) or observes deletion-pending and refuses.
2. Renewal vs fence advance: use independent PostgreSQL sessions to force both commit orders. A renewal that wins before fence advance must remain visible as active/unresolved and block cleanup; a renewal after the committed fence advance must fail its current-generation/availability predicates. Confirm no stale UPDATE can extend a lease and then be treated as released/absent.
3. Release/unresolved vs barrier: prove only monotonic transitions occur. A late release may cause a conservative defer but must not create a new read admission; unresolved must continue blocking until verified termination/reconciliation.
4. Expiry vs renewal: verify PostgreSQL row-update serialization ensures either the renewed active lease survives or expiry changes it to unresolved; neither order may make it eligible for destructive cleanup.
5. Stream/materialization close failure and process interruption: assert the lease remains unresolved and the deletion barrier cannot clear merely because its heartbeat expired.

### Guard integration constraint

The future object barrier must be the serialization point shared by admission and deletion. It must not weaken the current active/unresolved blocker semantics. If renewal is not made to acquire the object guard, the alternative must explicitly prove row-lock/fence ordering and post-barrier renewal rejection at the database isolation level in use. A check performed in a separate session before provider deletion is insufficient. No timeout-based auto-release or automatic guard reopening is allowed.

These findings refine the source-level proof only. They are not PostgreSQL concurrency test results, do not establish a complete acyclic lock order, and do not authorize a migration or runtime wiring.


## Operational storage smoke boundary — 2026-12-30

A repository-wide search of the current `main` storage callsites found two non-tenant operational smoke paths in addition to the application paths already covered above:

- `ai-backend/scripts/storage_smoke.py` writes, reads, and deletes a unique `smoke/ai-chat-app-storage-smoke-{uuid}.txt` object.
- `ai-backend/scripts/start.sh` can optionally perform the same upload/read/delete round-trip under `smoke/render-startup-{uuid}.txt` when `STORAGE_SMOKE_ON_START=true`.

These are operational probes, not user attachment or preview objects. The CHAT-012 resource-guard implementation must explicitly classify them rather than silently treating every storage API call as a tenant object. Acceptable treatment is a narrowly scoped, documented maintenance namespace/credential policy for the `smoke/` prefix, with unique object keys, bounded lifetime, and cleanup-failure visibility. Do not grant a broad bypass to the storage adapter, and do not allow callers to select arbitrary prefixes as “smoke”. Include the operational smoke scripts in the final repository-wide storage-callsite inventory and tests for namespace isolation/cleanup behavior.

The application tenant paths remain subject to the shared durable admission/deleting barrier: attachment uploads and reads, preview publish/read/compensation, tool-generated project archives, and cleanup workers. This operational exception does not resolve any of the outstanding global lock-order or external-I/O barrier proof obligations.


## Upload ingress and cleanup-worker re-entry — 2026-12-30

### Direct upload admission is still after local byte staging

A fresh read of `ai-backend/app/routers/files.py::upload_file` on `main` confirms the request currently:

1. validates the initial identity/quota/scope and captures the storage binding;
2. creates the local staging destination and releases the DB connection;
3. reads the request body in chunks into a `.upload-*` temporary file, then moves it to the per-user local destination;
4. only after the complete body is staged, acquires `lock_user_for_update`, revalidates the active user, creates `UploadLease`, and commits before remote `put_file`.

Therefore, account deletion can win the User-row lock while the upload body is being staged. The later admission lock should reject the upload before remote provider write, and the route removes the destination on that rejection, but the upload has already consumed request bandwidth, local disk, and staging work without a durable ingress lease. This is a confirmed ordering fact, not evidence that a remote object can be written after account deletion. The required fix remains: acquire and commit a durable ingress admission before reading request bytes, with no DB connection held during streaming; make staging identity and crash cleanup durable and scoped to the same lease. Revalidate the User and relevant workspace/domain state before provider I/O and finalization.

### Cleanup outbox stale-running reclaim does not fence provider I/O

`ai-backend/app/tasks.py::_run_storage_cleanup_outbox_batch` selects `running` rows whose `locked_at` is older than 15 minutes, replaces their `lease_token`, commits, and invokes `_perform_storage_cleanup` outside the claim transaction. Completion/failure updates are fenced by the token, but the token is not presented to the object-storage provider and cannot cancel or serialize an earlier worker already executing `delete_file` / `delete_user_objects`.

This is a confirmed control-flow limitation. It does not prove that every provider performs a non-idempotent delete or that data corruption has occurred; it proves that database ownership fencing alone cannot establish exclusive external-I/O ownership after stale reclaim. A late old worker and a new worker can overlap provider operations. Before CHAT-012 implementation is considered safe, choose and prove a provider-I/O barrier strategy (for example, durable deleting guard plus no stale reclaim until the previous worker is proven stopped, or provider-side conditional/versioned operations with equivalent fencing). A timeout or new database token alone is not termination evidence. Add a deterministic two-worker test that pauses the first worker inside provider I/O, advances beyond the reclaim threshold, starts a second worker, and asserts the second cannot enter provider I/O until the first is conclusively stopped or the provider contract safely fences it.

These findings add to, rather than replace, the existing global lock-order, preview reader, parser source-open, direct compensation-delete, and account-prefix barrier proof obligations. No runtime code or migration is changed by this documentation update.

## PostgreSQL race-test harness audit — 2026-12-30

A repository-wide test-harness check confirms that the existing backend CI already provides PostgreSQL 16 as a disposable service (.github/workflows/ci.yml, backend job). No new external database, production connection, or paid workflow dispatch is required to add CHAT-012 race tests.

Existing patterns that can be reused:

- ai-backend/tests/test_file_read_leases.py::test_account_delete_waits_for_inflight_reader_lease_acquisition_on_postgres creates independent SQLAlchemy sessions with sessionmaker, uses two threads and synchronization Events, and skips when the dialect is not PostgreSQL. It verifies that account deletion waits behind the actual User-row lock held by reader admission.
- The same test module uses committed setup/verification sessions rather than relying on the default fixture's outer SAVEPOINT, which would be invisible to other connections.
- ai-backend/tests/test_storage_profiles.py::test_concurrent_profile_creation_converges_to_one_postgres_row includes an explicit safety guard limiting concurrent writes to the disposable local localhost:5432/ai_backend_test database.
- The CI backend job starts PostgreSQL 16 and runs the backend pytest suite after migration/schema checks.

### Required extension, not yet implemented

Use this established independent-session pattern for the CHAT-012 race matrix. Each test must coordinate the exact transaction boundary with Events/barriers and a controllable provider fake, then assert both database state and whether provider I/O was entered. At minimum:

1. upload admission vs account-prefix deleting barrier, including a paused request-body stream;
2. reader renewal vs object deleting barrier, for private and shared-project branches;
3. reader release/unresolved vs barrier evaluation, preserving fail-closed unresolved semantics;
4. parser source-open vs hold finalization and object deletion, with provider open paused outside any DB transaction in the proposed design;
5. worker 1 paused inside provider delete vs stale lease age and worker 2 claim, proving no overlapping provider I/O;
6. preview publish/read vs supersede/expire/delete;
7. archive write and compensation delete vs account-prefix deletion;
8. deadlock/lock-order stress across account deletion, workspace retention, and object cleanup.

A test that only observes a SQLAlchemy pre-execution event or a changed database lease token is insufficient to prove provider-I/O exclusion. Where lock contention is claimed, observe PostgreSQL's actual blocking state or prove the blocked transaction cannot pass its synchronization gate. The tests must run against the CI PostgreSQL service and must not connect to remote or production databases.

This audit confirms that the test infrastructure is available; it does not claim that any of the above CHAT-012 race tests, guard implementation, migration, or runtime wiring already exists.

## Workspace/domain lock-chain re-audit — 2026-12-30

A focused re-read of the workspace, project, assistant, RBAC, and preview callsites at the current PR #868 base (`bf419fc0339a7f7c51e1d2ae0673db0d6ecf3a8b`) adds the following concrete edges to the global-order proof. This is a source audit only; it does not establish deadlock freedom.

| Callsite | Observed lock sequence after preflight reads | CHAT-012 implication |
|---|---|---|
| `routers/projects.py::_lock_and_reauthorize_project_manager` | Workspace `FOR UPDATE` → re-read project and membership → later project/member mutations | Any resource guard for affected project objects must be acquired before Workspace, or the entire path needs a proven alternative that does not expand the guard set after Workspace. |
| `routers/projects.py::delete_project` | Workspace `FOR UPDATE` → ProjectPreviewArtifact rows `FOR UPDATE` → enqueue cleanup intents → commit | Discover the complete preview object-key set before locks; acquire all preview object guards before Workspace, then revalidate artifact manifest/status under Workspace and artifact locks. |
| `routers/projects.py::delete_preview_artifact` | Workspace `FOR UPDATE` → ProjectPreviewArtifact `FOR UPDATE` → enqueue cleanup and delete registry row | Same preflight/guard/revalidation requirement as project deletion. |
| `services/project_preview_artifact_registry.py::register_preview_artifact` | ProjectPreviewArtifact superseded rows `FOR UPDATE` → update active artifact rows → enqueue cleanup → commit | Publication currently performs provider writes before registry registration. The publish admission and superseded-object cleanup need one protocol covering both new and old artifact keys; registry-only locking is too late to protect provider I/O. |
| `routers/assistant_workspace_shares.py::share_assistant_with_workspace` | Workspace `FOR UPDATE` → revalidate membership → Assistant `FOR UPDATE` | Keep Workspace → Assistant ordering after all relevant guards; owner User identity is currently preflight-read but not row-locked by this path. |
| `routers/assistants.py::_lock_assistant_version_context` | Discover shared workspaces → sorted Workspace locks → Assistant `FOR UPDATE` | Snapshot creation/update/retention paths must be included when deriving object keys from AssistantFileLink and AssistantVersion data. |
| `services/image_rag.py::_revalidate_project_reader` | Workspace `FOR UPDATE` → FileAttachment `FOR UPDATE` → revalidate Project/User ACL → persist chunk output | Object read admission and any relevant object guard must precede Workspace; this path must not acquire a new guard after FileAttachment. |
| `routers/workspace_rbac.py` role update/delete/assignment | Workspace `FOR UPDATE` → RBAC role / permission / membership rows | These are Workspace-first mutations that can change effective project-reader authorization; their relationship to User/prefix admission must be explicit, not assumed. |
| `routers/workspace_members.py` role change/removal/invitation revocation | Workspace `FOR UPDATE` → WorkspaceMember / invitation / project-grant rows | Treat membership and permission changes as authorization mutations in the same Workspace serialization domain. |
| `routers/workspace_members.py::accept_workspace_invitation` | User `FOR UPDATE` → Workspace `FOR UPDATE` → membership/project-grant changes | Confirms the existing User → Workspace edge and must share the same pre-Workspace guard acquisition rule as upload/account paths. |

### Consequences for the proof candidate

1. The existing domain order has at least two stable subchains: User → Workspace → (Project/PreviewArtifact or Assistant or membership/RBAC rows), and Workspace → FileAttachment in project-reader revalidation. The global order must preserve those edges and enumerate any FK-induced row/key-share locks as well.
2. Workspace-only mutation paths are real and cannot be retrofitted with a User lock casually: adding User acquisition after Workspace would invert the User → Workspace edge used by account deletion and invitation acceptance. Either their authorization/ownership checks are made safe without acquiring User after Workspace, or their lock entry point is redesigned and race-tested.
3. Preview object keys are derived from mutable manifests. Preflight guard discovery must be treated as advisory, and the manifest must be revalidated after acquiring the full guard set. If the key set changed, rollback and retry from the beginning; do not lock additional object guards while holding Workspace/Project/Artifact rows.
4. Assistant snapshot file IDs and historical version links are also mutable discovery inputs. The same all-guards-first/revalidate-or-retry rule applies before Assistant/AssistantVersion/AssistantFileLink locks.
5. No path in this audit proves that the proposed total order is acyclic across every mutation and cleanup completion path. The next proof step is to enumerate all lock acquisitions (including implicit FK locks and bulk UPDATE/DELETE effects), then encode opposing interleavings as independent-session PostgreSQL tests before runtime guard schema or migration work.

The source reads above do not show that a production deadlock has occurred. They identify ordering constraints and unresolved integration requirements; no runtime behavior or production data was changed.


## PostgreSQL FK and cascade lock inventory — 2026-12-30

A further model-level audit identifies implicit referential-integrity work that must be included in the CHAT-012 lock graph. These are schema facts and required proof edges, not claims that PostgreSQL currently deadlocks.

### Attachment parent and dependent rows

- `FileAttachment.user_id` references `users.id` with `ON DELETE CASCADE`; its `workspace_id` and `project_id` reference their parent rows with `ON DELETE SET NULL`.
- `FileChunk.file_id`, `AssistantFileLink.file_id`, and `ConversationFileLink.file_id` reference `file_attachments.id` with `ON DELETE CASCADE`. ORM relationships also declare delete-orphan/passive-delete behavior for chunks and assistant links.
- `UploadLease.attachment_id` references `file_attachments.id` with `ON DELETE SET NULL`; the durable lease/hold models must therefore be considered when deleting attachment rows.
- These FK actions can acquire row/key-share locks or perform child-table modifications during parent insert/update/delete. A design that reasons only about explicit `FOR UPDATE` statements is incomplete. Enumerate the exact PostgreSQL lock modes and child-table operations for the actual statements, including cascades and `SET NULL`, in the disposable PostgreSQL race suite.

### User and workspace cascades

- User-owned resources include workspaces, assistants, API keys, sessions, OAuth state/connections, notifications, saved prompts, conversations, scheduled tasks, and other records with user FKs using `ON DELETE CASCADE`; some audit/usage references use `SET NULL`.
- Workspace deletion cascades through projects, memberships, invitations, RBAC, shared assistant/conversation records, scheduled tasks/runs, and conversations. Project deletion cascades through project files, members, memories, and preview artifact registry rows.
- Account deletion is consequently a multi-table referential-integrity operation, not merely a User-row delete. Its explicit User → Workspace retention chain must be reconciled with implicit FK actions and with concurrent child-row creation paths. Do not assume an FK's internal lock acquisition is interchangeable with an application-level guard.

### Concrete proof obligations

1. Build a schema-derived FK graph from SQLAlchemy metadata and migrations, grouping each parent delete/update by CASCADE, SET NULL, and RESTRICT actions. Cross-check model metadata against the migrated PostgreSQL schema.
2. For every CHAT-012 guarded object class, identify which FK parent/child mutations can create, detach, or remove its metadata while a guard is being acquired or deleted.
3. Add independent-session PostgreSQL tests for attachment delete vs reader/lease child-row creation, project/workspace cascade vs preview cleanup and attachment retention, and account deletion vs concurrent child-row admission. Assert both database outcomes and provider fake entry; do not infer external-I/O safety from FK blocking alone.
4. Preserve a single documented lock order that includes guard rows, User, Workspace, Project/PreviewArtifact, Assistant/AssistantVersion, FileAttachment, lease/hold rows, and all implicit FK effects. If the exact lock order cannot be proven for a cascade statement, redesign the operation into explicit, bounded steps with durable intent rather than relying on an opaque cascade as the serialization protocol.

This inventory is intentionally conservative: FK declarations identify referential actions but do not, by themselves, specify every runtime lock acquisition or prove an actual deadlock. The next implementation gate remains a schema-derived lock matrix plus reproducible PostgreSQL interleavings. No runtime code, migration, or production data was changed by this audit.

## Lease, outbox, preview metadata FK-survival audit — 2026-12-30

A focused re-read of the storage lifecycle models adds three concrete constraints to the schema-derived guard design:

- `UploadLease` stores `account_user_id` as a non-FK identity specifically so ownership survives account deletion, while its optional `user_id` FK uses `ON DELETE SET NULL`; `attachment_id` also uses `ON DELETE SET NULL`; and `storage_profile_id` uses `ON DELETE RESTRICT`. See `app/models/upload_lease.py`.
- `StorageCleanupOutbox` deliberately has no FK for its `user_id` or `file_attachment_id` fields so committed cleanup survives deletion of the account or attachment. Its `storage_profile_id` FK is `ON DELETE RESTRICT`. See `app/models/storage_cleanup_outbox.py`.
- `ProjectPreviewArtifact.project_id` uses `ON DELETE CASCADE`, while `storage_profile_id` uses `ON DELETE RESTRICT`. The artifact manifest and key namespace are therefore coupled to project-row lifetime, but storage-profile deletion is explicitly blocked while registry rows reference it. See `app/models/project_preview_artifact.py`.

### Guard design consequences

1. Account-prefix and object guard rows must not depend on a live User or FileAttachment FK if they are required to survive account/attachment deletion. Use stable, non-FK identity columns and explicit lifecycle cleanup only after the barrier is conclusively complete.
2. The outbox is already designed to outlive the rows whose storage it cleans. Do not add cascading FKs from outbox intents to User/FileAttachment, and preserve its existing retention semantics during guard integration.
3. UploadLease and ProjectPreviewArtifact can block StorageProfile deletion through RESTRICT. The implementation must define whether guard rows also pin the storage profile and how completed/unresolved leases and cleanup intents release that pin; otherwise profile retirement can either be blocked forever or race required cleanup.
4. Project deletion cascades preview registry rows, but that cascade does not delete provider objects. The durable object guard/cleanup intent must therefore survive registry-row removal and must not rely on reading the artifact row after project deletion.
5. These model declarations are not a substitute for checking the deployed migration schema. The remaining schema gate is to cross-check the FK names/actions and indexes against the complete migration chain and disposable PostgreSQL catalog, then test the parent-delete and concurrent-child-insert interleavings.

This is a model-source finding only. No guard schema, migration, runtime code, or production data was changed.

## Migration-chain FK cross-check — 2026-12-30

The relevant model declarations were cross-checked against the migration files present at the PR #868 base. This narrows the schema proof obligations and corrects an important distinction between model metadata and migration ownership:

- `0083_upload_leases` creates `upload_leases.user_id → users.id ON DELETE SET NULL` and `attachment_id → file_attachments.id ON DELETE SET NULL`, with indexes on both FK columns, status/expiry, and user/created time. `0096_upload_admission_barrier` later adds non-FK `account_user_id`, adds `storage_profile_id → storage_profiles.id ON DELETE RESTRICT`, indexes both, backfills account identity, and recovers selected legacy cleanup linkage.
- `0084_upload_cleanup_intents` creates `upload_cleanup_intents.user_id → users.id ON DELETE SET NULL` and `lease_id → upload_leases.id ON DELETE SET NULL`. This means deleting a User or UploadLease detaches the FK but does not delete the durable cleanup intent. `0095_storage_binding_provenance` adds its storage-profile FK with `ON DELETE RESTRICT`.
- The outbox is introduced as revision `0085_storage_cleanup_outbox` (the repository filename is `0083_storage_cleanup_outbox.py`) with intentionally no User FK. Revision `0088_transactional_file_delete` owns the later `storage_profile_id` FK/index; revision `0095_storage_binding_provenance` explicitly says not to add them twice. Revision `0095` expands allowed outbox status to include `unresolved` and quarantines legacy rows with unknown profile provenance.
- `0075_project_preview_artifacts` creates `project_id → workspace_projects.id ON DELETE CASCADE`. Revision `0094_preview_storage_provenance` adds `storage_profile_id → storage_profiles.id ON DELETE RESTRICT`.
- The cleanup outbox's `file_attachment_id` is deliberately a plain integer rather than an FK, as confirmed by its model and revision `0086_transactional_file_delete`; it can preserve cleanup work after attachment deletion.

### Newly explicit integrity and lifecycle requirements

1. The durable cleanup intent has two detachable FKs (User and UploadLease), so guard completion must be keyed by immutable lease/object identity and generation, not by the continued presence of either parent row.
2. The `0096` backfill derives `account_user_id` from the canonical `users/{id}/...` key only when the explicit identity is absent. Guard-key canonicalization must match that existing namespace contract and reject malformed or ambiguous keys rather than guessing.
3. Outbox and upload-cleanup rows can pin StorageProfile through RESTRICT. Guard finalization and unresolved/quarantine semantics must preserve the exact profile identity until the external cleanup is conclusively reconciled.
4. Preview project cascade deletes registry metadata but leaves provider-object cleanup to durable intents. The cleanup record and object guard must survive that cascade independently.
5. Migration source confirms declared FK actions and indexes, but it does not reveal the actual lock mode/order for every PostgreSQL referential-integrity trigger or concurrent insert/delete interleaving. The next test gate must inspect `pg_constraint`, `pg_indexes`, and actual blocking behavior in the disposable CI PostgreSQL database, including parent delete racing child insert.

This cross-check is source-level migration evidence only. It is not a claim that the disposable PostgreSQL catalog has been inspected or that concurrency behavior has been proven. No runtime implementation or migration was changed.

## Cleanup outbox provenance constraint detail — 2026-12-30

A targeted migration search confirms that revision `0088_transactional_file_delete` (stored in `0086_transactional_file_delete.py`) adds `storage_cleanup_outbox.file_attachment_id` as a nullable integer with its own index, not a foreign key, and adds `storage_profile_id → storage_profiles.id ON DELETE RESTRICT` with an index. This is deliberate: cleanup work can outlive the attachment row, while the storage backend identity remains pinned.

The outbox's three identifiers therefore have intentionally different semantics:
- `user_id`: durable account-prefix identity, no FK;
- `file_attachment_id`: optional diagnostic/association value, no FK;
- `storage_profile_id`: enforced FK with RESTRICT, preserving the backend needed for cleanup.

Do not normalize these into uniform FK relationships in the guard implementation. In particular, an attachment deletion must not erase or block its outbox intent, while profile retirement must remain blocked until cleanup is reconciled. This is a migration-source finding; the PostgreSQL catalog and runtime lock behavior remain to be tested.

## Reader renewal race-test audit — 2026-12-30

The current `main` source and `ai-backend/tests/test_file_read_leases.py` were re-read at source commit `bf419fc0339a7f7c51e1d2ae0673db0d6ecf3a8b` (file blobs: `file_read_leases.py` `6fd859f87f8d4ef9e4594f40514001edab4d7493`; tests blob re-read from the same `main` ref).

### Existing coverage observed

- `test_storage_cleanup_cannot_race_a_new_project_reader_lease` starts from an attachment already marked `deletion_pending`, pauses physical cleanup after its active-reader check, and asserts a new lease acquisition is rejected. It tests admission after the barrier, not an already-existing lease heartbeat racing the barrier.
- `test_project_reader_heartbeat_serializes_with_concurrent_grant_revocation` covers Workspace/project ACL serialization for project-scoped renewal. It does not establish serialization with the file deletion transition.
- `test_account_delete_waits_for_inflight_reader_lease_acquisition_on_postgres` covers User-row lock ordering for admission vs account deletion.
- `test_reader_lease_fencing_epoch_is_shared_and_delete_advances_it` checks generation advancement and that a stale generation cannot renew. It is not a two-session race test against the deletion transaction.

### Renewal paths requiring separate proof

`renew_file_read_lease()` has materially different branches:

1. Identity-free/private-system renewal performs a conditional UPDATE of the lease with an EXISTS predicate requiring an available, non-project attachment.
2. Authenticated private and workspace-only renewal can conditionally UPDATE the lease without taking the attachment row lock.
3. Project-scoped renewal locks Workspace and revalidates ACL, then conditionally UPDATEs the lease; this is not the same lock sequence as file deletion's User → Workspace → FileAttachment path.

The current conditional predicates are useful fail-closed checks, but source inspection alone does not prove the commit ordering or provider-I/O exclusion in every interleaving. In particular, do not infer that a successful lease UPDATE means a subsequent delete is safe, or that a heartbeat which began before deletion necessarily commits before the deletion barrier.

### Required independent-PostgreSQL tests

Add deterministic two-session tests with independent connections and Events (not SQLite and not a single-session fixture transaction):

- **Private/system renewal vs file deletion:** pause the renewal at a controlled SQL boundary, commit `deletion_pending` plus fence advancement in the deletion session, then resume renewal. Assert renewal returns false or cannot extend the lease after the committed barrier; assert cleanup does not enter provider delete while any pre-barrier active/unresolved reader remains.
- **Renewal wins before deletion:** allow the renewal to commit first, then start deletion. Assert deletion observes the live lease and defers physical provider deletion until a valid close/release transition; lease expiry alone must not count as close evidence.
- **Authenticated private/workspace-only renewal:** repeat the barrier race for each branch that currently updates the lease without taking FileAttachment `FOR UPDATE`; verify the same serialization outcome.
- **Project renewal vs file deletion:** coordinate Workspace locking, ACL revalidation, and deletion in two sessions; assert no stale heartbeat can renew a lease after deletion commits and that the lock graph remains acyclic.
- **Release/unresolved vs deleting barrier:** race both terminal-state updates against deletion and assert a reader record is considered drained only when its valid close evidence is committed; an unresolved transition must continue to block destructive cleanup.

Each test must inspect the committed lease/fence/attachment/outbox state from a third verification session and record whether the fake storage provider's delete entry point was reached. SQL statement observation alone is insufficient unless paired with committed-state and provider-entry assertions.

### Acceptance boundary

This is a source-audit/test-plan update only. No runtime implementation, migration, or test execution is claimed by this documentation change. The guard implementation still must make every renewal/admission serialize against the durable deleting barrier, and must keep provider I/O outside database transactions.


## Withdrawn stale-cleanup quarantine test candidate — 2026-12-31

A stale-worker quarantine test candidate was briefly present on PR #832, then removed on 2026-12-31 together with its runtime change to comply with the governing CHAT-012 execution gate. The tests below are historical only and are not present on the current branch or `main`.

### Existing tests found in `ai-backend/tests/test_storage_cleanup_outbox.py`

- `test_postgres_independent_workers_quarantine_expired_cleanup_lease`: uses independent PostgreSQL sessions; while worker A is still inside the mocked provider-I/O callback, it ages A's persisted `locked_at` from a second connection and invokes the worker batch again. The second invocation returns zero, provider callback count remains one, and a third verification session observes `unresolved`, cleared lease metadata, and no completion timestamp.
- `test_postgres_independent_workers_quarantine_before_stale_failure`: repeats the interleaving, then raises a late provider error from worker A. The row remains `unresolved`; the late failure cannot make it pending/retryable or replace the quarantine reason.
- `test_postgres_recovers_after_storage_cleanup_succeeds_but_completion_commit_fails`: proves a later retry after an uncertain completion commit is quarantined rather than issuing a second provider call.

### Exact coverage boundary

These tests were present only in a temporary, unmerged PR #832 candidate and were removed on 2026-12-31. They are not current regression coverage and cannot be cited as passing or available tests. Their historical design also did not prove provider-enforced conditional/version-scoped delete or the future shared object/prefix guard protocol.

Therefore:
1. Do not count or reuse these withdrawn tests as current acceptance evidence.
2. Recreate the required independent-PostgreSQL interleavings only as part of the cohesive CHAT-012 implementation after the global proof.
3. Do not claim provider-side cancellation, exactly-once external deletion, or runtime guard correctness from DB lease-token fencing or historical mocked-provider tests.
4. This PR remains a source/design audit only. No runtime code, migration, or test-file changes are included.


## Parser source-open transaction and concurrency-test boundary — 2026-12-30

A direct re-read of PR #832 HEAD `99d2d132478794d089f141c5a45a903150f5c902` narrows the parser source-open finding to the exact implementation and test boundary:

- `authorize_parser_source_access()` first resolves the hold, locks the current UploadLease through `_lock_current_lease()`, then locks the DurableParserHold row with `FOR UPDATE`. It validates active state, retained source, lease generation, owner, object-key digest, claim-token digest, hold generation, and parser invocation identity.
- `open_parser_source_with_hold()` calls that authorization helper and then invokes the supplied `source_opener()` before the same SQLAlchemy transaction ends. It explicitly rejects a missing/inactive transaction and closes the opened handle if the transaction identity changes or becomes inactive.
- Consequently, the current implementation deliberately holds User/UploadLease/DurableParserHold row locks across external source-open I/O. This avoids an authorization-to-open gap in the current path, but it also keeps a database transaction and row locks open during potentially slow I/O. It is not the desired final resource-guard protocol.
- The current concurrency test module `ai-backend/tests/test_durable_parser_hold_concurrency.py` contains four tests: activation vs account deletion; finalization vs attachment deletion-pending; activation vs unresolved transition; and finalization vs unresolved transition. It contains no `open_parser_source_with_hold`, `source_opener`, or source-open-vs-delete interleaving test.
- These tests use a PostgreSQL race harness with independent sessions and controlled lock waits. Their existing coverage must be retained; the missing source-open race must be added rather than inferred from the four existing tests.

### Required source-open protocol proof

1. Define a durable parser-source reader admission tied to the exact hold identity, upload-lease generation, object digest, storage-profile identity, and canonical object guard.
2. Commit that admission before invoking the external source opener, then release the database connection for the entire external open/read operation.
3. Make deletion-barrier acquisition serialize with source-open admission. Once the deleting barrier commits, no new source-open admission may succeed.
4. Keep the source admission active until the actual source handle is confirmed closed. If open, read, process termination, or close outcome is uncertain, transition monotonically to unresolved and keep cleanup blocked; heartbeat expiry alone is not termination evidence.
5. Add deterministic independent-PostgreSQL-session tests for: source admission wins before delete; deleting barrier wins before source admission; source opener blocks while deletion attempts to proceed; source-open failure before handle creation; close failure; parser process/worker interruption; and stale generation attempting late close or completion.
6. In each interleaving, verify committed hold/lease/guard/outbox state from a third session and assert whether the fake provider's delete entry point was reached. Do not treat row-lock acquisition or a successful source-open return as proof of safe deletion.

### Acceptance boundary

This is a source and test-inventory audit only. No runtime code, migration, parser wiring, test execution, or production change is claimed. The existing lock-held source-open behavior remains in PR #832 and must not be described as already replaced by durable source admission. PR #832 and PR #868 remain Open/Draft/Unmerged until the unified protocol, implementation, focused PostgreSQL tests, and exact-head checks are complete.


## FK cascade and referential-integrity lock-order audit — 2026-12-30

A targeted source audit of the current `main` ORM models was performed for the parent/child relationships that can delete, detach, or retain storage-related metadata. This extends the earlier migration-source inventory; it does not claim that PostgreSQL's actual lock graph has been observed.

### Confirmed ORM/FK relationships relevant to storage

- `users` → `file_attachments.user_id`: `ON DELETE CASCADE`. The `User` relationship uses `passive_deletes=True`, so account deletion can delegate child-row removal to PostgreSQL rather than loading every attachment into the ORM session.
- `users` → `workspaces.owner_id`: `ON DELETE CASCADE`; `workspaces` → `workspace_projects.workspace_id`: `ON DELETE CASCADE`. The Workspace model also marks project membership and project relationships with `passive_deletes=True`.
- `workspace_projects` → `project_files.project_id`, `project_members.project_id`, `project_memories.project_id`, and `project_preview_artifacts.project_id`: each declares `ON DELETE CASCADE`.
- `file_attachments` → chunk/link children use ORM delete-orphan relationships with `passive_deletes=True`; the exact FK actions for each child must be reconciled against their model and migration definitions before implementation.
- `file_attachments.workspace_id` and `project_id`: `ON DELETE SET NULL`, not cascade. A workspace/project deletion can therefore mutate attachment rows without deleting the stored object.
- `upload_leases.user_id` and `attachment_id`: `ON DELETE SET NULL`; the lease row survives and retains its independent `account_user_id` identity and storage-profile reference.
- `file_attachments.storage_profile_id`, `upload_leases.storage_profile_id`, `storage_cleanup_outbox.storage_profile_id`, and `project_preview_artifacts.storage_profile_id`: `ON DELETE RESTRICT`. These references pin the storage profile while dependent records remain.
- `storage_cleanup_outbox.user_id` and `file_attachment_id` intentionally have no FK. Durable cleanup intent can therefore outlive account and attachment metadata deletion.

### Lock-order implications

1. A User or Workspace delete can invoke multiple FK actions (CASCADE and SET NULL) on storage-adjacent rows. The guard protocol must cover the resulting object/prefix set before parent deletion is allowed to commit; relying only on explicit application-level child delete statements is insufficient.
2. A Project delete cascades preview-artifact metadata, while provider objects require independent durable cleanup intent and object/prefix guard state. Metadata cascade must never silently bypass the storage deletion barrier.
3. A Workspace delete can SET NULL attachment workspace references while deleting project metadata and cascading preview rows. The protocol must define how all affected object guards are discovered and acquired before the domain delete, without later acquiring a guard while holding a Workspace or child-row lock.
4. A concurrent child insert/update referencing a parent can interact with PostgreSQL referential-integrity triggers and row locks. The global lock-order proof must include these implicit FK checks and actions, including insert-vs-parent-delete, SET NULL-vs-guard admission, and cascaded child deletion—not just locks explicitly requested by application SQL.
5. RESTRICT references intentionally keep StorageProfile rows from being removed while attachments, leases, outbox intents, or preview metadata still refer to them. Guard cleanup must preserve the exact profile identity until external I/O is conclusively reconciled.

### Required PostgreSQL catalog and interleaving proof

Run only against the disposable PostgreSQL 16 CI service, not production:

- Inspect `pg_constraint` (including `confdeltype`, deferrability, and referenced/referencing relations) and `pg_indexes` for every storage-related FK path.
- Use two independent sessions to race: (a) account deletion vs new attachment/lease insert; (b) workspace deletion vs project/attachment/preview creation; (c) project deletion vs preview publish/read admission; (d) attachment deletion vs chunk/link insert and reader renewal; (e) StorageProfile retirement vs outbox/lease/preview reference creation.
- Capture `pg_blocking_pids()`, `pg_locks`, transaction outcomes, and committed rows from a third verification session. Assert whether the fake provider delete entry point was reached and that every surviving object has a durable guard/cleanup intent.
- Include deadlock and serialization-retry assertions. A successful test must prove a single acyclic order across explicit locks and FK-trigger locks; do not infer lock compatibility from the ORM declarations.
- Ensure guard-key preflight is stable against concurrent child creation. If the key set changes, abort/retry before taking Workspace/domain/child locks; never discover a new guard key after acquiring those locks.

### Evidence boundary

This is an ORM source-audit and test-plan addition only. No PostgreSQL catalog query, concurrency test, runtime guard implementation, migration, or production change was executed or claimed. The FK actions above are declarations in current source; their exact runtime lock behavior remains unproven. PR #868 and PR #832 remain Open/Draft/Unmerged until the complete shared protocol, runtime implementation, deterministic PostgreSQL tests, and exact-head checks are satisfied.


### Additional confirmed multi-path FK detail

The model declarations show two independent parent paths into `workspace_projects`: `workspace_id → workspaces.id ON DELETE CASCADE` and `owner_id → users.id ON DELETE CASCADE`. A user deletion can therefore reach a project both through owned workspaces and directly through project ownership. A project deletion also applies `SET NULL` to `file_attachments.project_id`, while workspace deletion applies `SET NULL` to `file_attachments.workspace_id`; neither action itself proves that the object is safe to delete or that a cleanup intent exists. Account deletion separately cascades `file_attachments.user_id`, while `upload_leases.user_id` is set null and `storage_cleanup_outbox` deliberately survives without a user/attachment FK. These overlapping paths must be represented explicitly in the FK-trigger lock graph and tested with concurrent child insertions, not reduced to a single conceptual parent chain.


### Child-row cascade and retained reader-fence evidence — 2026-12-30

The model declarations add these concrete child-row edges to the FK graph:

- `conversation_file_links.conversation_id → conversations.id ON DELETE CASCADE` and `file_id → file_attachments.id ON DELETE CASCADE`; a link can be removed through either parent.
- `file_chunks.file_id → file_attachments.id ON DELETE CASCADE`.
- `assistant_file_links.assistant_id → assistants.id ON DELETE CASCADE` and `file_id → file_attachments.id ON DELETE CASCADE`.
- `project_files.project_id`, `project_members.project_id`, and `project_preview_artifacts.project_id` each cascade from `workspace_projects.id`; `project_memories.project_id` also cascades from project and `created_by_user_id` cascades from `users.id`. `project_members.user_id` independently cascades from users.
- `file_attachment_read_leases` and `file_read_lease_fence_counters` intentionally have no FK to attachments or users. Their rows are retained as safety evidence across metadata/account deletion; the guard protocol must not assume database cascades clean them up.

These declarations imply multi-parent delete paths for conversation links, assistant-file links, project memories, and project members. A child insert racing either parent deletion must be included in the lock-order proof. For reader leases and fence counters, retained rows need explicit reconciliation/retention policy and must be included in deletion admission checks by stable identity, rather than relying on FK cascades. This is a source-level model inventory only: no PostgreSQL catalog inspection or runtime interleaving is claimed.


## Preview read versus cleanup admission — 2026-12-30

### Source-audit evidence

- `serve_preview_artifact()` in `ai-backend/app/routers/projects.py` selects an active, unexpired `ProjectPreviewArtifact` and calls `read_preview_file()` using its `storage_profile_id`. This read path does not acquire a durable preview-reader lease, a canonical object guard, or a Workspace lock before external storage I/O.
- Project deletion takes the Workspace lock, locks the project's preview-artifact rows, enqueues cleanup, deletes the project, and commits before dispatching storage cleanup. The read path above does not participate in that Workspace-lock protocol.
- Therefore the source establishes a missing shared admission/fencing protocol between preview reads and cleanup. It does not, by itself, prove that a physical delete/read race has been reproduced; no runtime race result is claimed here.

### Required protocol and deterministic PostgreSQL tests

1. Preview read admission must acquire the canonical prefix/object guard and persist a generation-bound reader lease before opening external storage. The admission transaction must commit before provider I/O; no database connection may remain checked out while bytes stream.
2. Cleanup must acquire the same guard, commit a durable deleting barrier, and refuse new preview-reader admissions before external delete. Existing readers must retain the object until their actual close is confirmed; uncertain read/close outcomes remain unresolved and block deletion.
3. Test with independent PostgreSQL sessions: pause a preview reader after admission and race project delete, artifact expiry, and supersession; assert deletion cannot enter provider I/O while a valid reader remains. Then test reader close versus barrier commit, admission versus barrier commit, worker crash/uncertain close, and stale-generation completion. Capture lock waits, final guard/lease/outbox state from a third session, and whether the provider delete entrypoint was invoked.
4. Include workspace deletion and project deletion paths, because their cascades and cleanup intents differ. Confirm that artifact metadata changes and object cleanup intent commit atomically.

### Scope boundary

This is a source-audit finding and test requirement only. It does not add a runtime lease, guard model, migration, or production change. The global lock-order candidate remains unproven until this path and all other producer/read/delete paths are reconciled in one acyclic protocol.


## Assistant-file link writers versus snapshot/retention locks — 2026-12-30

### Confirmed source-audit findings

- `restore_assistant_version()` calls `_lock_assistant_version_context()`, which discovers shared workspaces, locks them in ascending ID order, then locks the Assistant row. It subsequently locks the selected AssistantVersion and replaces AssistantFileLink rows.
- `_privatize_attachment_ids()` follows the documented Workspace (held by caller) → Assistant → AssistantVersion → AssistantFileLink order. It locks candidate Assistant rows, re-scans snapshots after the Assistant locks, locks candidate snapshots in ascending ID order, then deletes matching AssistantFileLink rows and updates FileAttachment scope.
- `attach_assistant_file()` and `detach_assistant_file()` currently do not call `_lock_assistant_version_context()` and do not explicitly lock the Assistant row before inserting/deleting AssistantFileLink. Consequently, those link writers are not serialized by the same Assistant lock used by snapshot restore and retention.
- `attach_assistant_file()` checks the current link count before insert without a shared Assistant-row serialization point. Concurrent requests attaching different files can both observe a count below `MAX_KNOWLEDGE_FILES` and may exceed the intended limit. The composite primary key on (assistant_id, file_id) prevents duplicate pairs, but does not enforce the maximum link count.
- The AssistantFileLink foreign keys cascade from both Assistant and FileAttachment. A concurrent parent delete and link insert therefore adds implicit FK lock edges that must be covered by the global graph; application-level SELECT/DELETE ordering alone is insufficient.

### Required focused tests and implementation boundary

1. Race restore against attach and detach using independent PostgreSQL sessions. Assert the committed snapshot and live links agree with the serialization order, and that no link referencing an out-of-scope/deleted file survives.
2. Race two attach requests for distinct personal files when the assistant is one below `MAX_KNOWLEDGE_FILES`. Assert the configured maximum cannot be exceeded.
3. Race Assistant deletion and FileAttachment deletion against link insertion. Capture `pg_blocking_pids()`, `pg_locks`, SQL outcomes, and final link state from a third session.
4. Reconcile whether all link writers must use the existing Workspace → Assistant lock helper, and prove that the caller's earlier Assistant/FileAttachment reads are safely revalidated after acquiring the serialization locks. Do not add Assistant → Workspace ordering on any path.
5. Include retention's bulk link deletion and snapshot JSON cleanup in the same tests; preserve the existing Assistant → AssistantVersion → AssistantFileLink ordering.

This is a newly confirmed source-audit finding and test requirement only. No runtime code, migration, database concurrency test, or production change is claimed. The exact FK-trigger lock interactions and final safe helper placement remain unproven until deterministic PostgreSQL tests run on the implementation.


## Assistant share-set discovery versus workspace lock acquisition — 2026-12-31

A focused re-read of `assistants.py::_lock_assistant_version_context()` and `assistant_workspace_shares.py` identifies a further lock-set completeness race.

### Confirmed source behavior

- `_lock_assistant_version_context()` reads the assistant's current `AssistantWorkspaceShare.workspace_id` values, orders that snapshot, locks those Workspace rows, and then locks the Assistant row.
- `share_assistant_with_workspace()` and `unshare_assistant_from_workspace()` lock the target Workspace first and then lock the Assistant via `_lock_owned_assistant()`. Share creation inserts the `AssistantWorkspaceShare` row and commits while holding those locks.
- The snapshot helper does not re-read the share set after it acquires the Assistant row. The initially discovered workspace set can therefore become stale while the helper is acquiring its locks.

### Concrete interleaving to prove

1. Transaction A reads the current shared-workspace set for Assistant X (for example, only Workspace A), but has not yet acquired Workspace locks.
2. Transaction B acquires Workspace B, then Assistant X, inserts a share for Workspace B, and commits.
3. Transaction A acquires its previously discovered Workspace A set, then obtains the Assistant X lock after B commits.
4. Transaction A proceeds without having acquired Workspace B, even though Workspace B is now part of the assistant's live share set.

This sequence is a source-derived race candidate, not a claim that a production incident or deadlock has occurred. It means the helper's pre-lock share-set discovery is not, by itself, proof that all relevant Workspace rows are locked when Assistant is finally locked.

### Required safe protocol and tests

- After acquiring the Assistant lock, re-read the complete ordered share set and compare it with the exact Workspace IDs locked by the transaction.
- If the set differs, do not acquire the newly discovered Workspace while holding Assistant (that would invert Workspace → Assistant ordering). Abort/rollback and retry from a fresh transaction with the complete ordered Workspace set.
- Bound retries and fail closed if the share set does not stabilize; do not proceed with a partial workspace lock set.
- Add deterministic independent-session PostgreSQL tests for share creation and unshare racing snapshot create/update/restore/delete and retention privatization. Pause A between discovery and lock acquisition, commit B's share mutation, then assert A detects the changed set and retries without taking Workspace B after Assistant.
- Capture `pg_blocking_pids()`, `pg_locks`, the final share set and snapshot/link state from a third session. Include the reverse ordering where A acquires its Workspace set first and B must wait on Workspace/Assistant.

### Acceptance boundary

This is a source-audit finding and protocol requirement only. No runtime code, migration, or concurrency test was changed or executed. It strengthens the global CHAT-012 lock-set proof; it does not authorize a standalone helper patch before the full acyclic order is proven.


## Upload compensation versus account deletion — lock-order inversion candidate — 2027-01-01

Source re-read against `main` SHA `5f39daa248275c3cad19778c3c7f47f8447a652e`. This is a new concrete wait-for edge within the existing UploadLease/account-deletion proof obligation; it is not a reproduced PostgreSQL deadlock.

### Source-derived paths

**Request compensation (both callsites in `app/routers/files.py`):**

1. On provider `put_file()` failure, the handler calls `mark_upload_lease_cleanup_pending()`, implemented as a conditional UPDATE of `UploadLease`. It then calls `enqueue_upload_cleanup_intent()` in the same transaction, without an intervening commit.
2. The later `cleanup_unfinalized_upload()` helper first rolls back its previous transaction, then performs the same UploadLease state UPDATE and invokes `enqueue_upload_cleanup_intent()` without committing between those operations.
3. When the User row still exists, `enqueue_upload_cleanup_intent()` executes `SELECT User.id FOR UPDATE` before locking FileAttachment and UploadCleanupIntent.

The resulting explicit order in both compensation paths is **UploadLease → User**.

**Self-service and administrative account deletion:**

1. `users.delete_account()` and `admin.delete_user()` acquire the User row lock first.
2. Both paths enqueue account cleanup and then delete the User within the same transaction.
3. `UploadLease.user_id` references `users.id` with `ON DELETE SET NULL`. The User model has no ORM UploadLease relationship; the database referential action is therefore an implicit child-row update during parent deletion.
4. `enqueue_account_storage_cleanup()` reads matching UploadLease rows but does not acquire `FOR UPDATE` locks on them before the User delete.

The resulting deletion order is **User → UploadLease** through the FK action.

### Candidate wait-for cycle

- Compensation holds the UploadLease row lock and waits for the User row lock.
- Account deletion holds the User row lock and its FK `SET NULL` action waits to update the same UploadLease row.

This is a **New — source-level lock-order inversion**. It extends the existing UploadLease mutator and account-deletion FK analysis; do not create a duplicate finding for each compensation callsite or for the self-service/admin deletion variants.

### Evidence boundary

- The source establishes the opposing lock orders and the FK action.
- It does **not** establish that PostgreSQL has selected a deadlock victim in a real execution.
- Classification: **New source-level inversion; PostgreSQL reproduction remains Test Gap**.
- No runtime defect, production incident, or provider-side impact is claimed.

### Required independent PostgreSQL test

Use two independent SQLAlchemy sessions against disposable PostgreSQL:

1. Create one User and one UploadLease with `user_id` set to that User.
2. Session A updates the lease into `cleanup_pending` and deliberately retains its transaction/row lock.
3. Session B locks the User row, then executes the account-delete statement so the FK `ON DELETE SET NULL` action waits on Session A's lease row.
4. Session A then executes the same User `SELECT FOR UPDATE` used by `enqueue_upload_cleanup_intent()`, creating the opposing wait.
5. Capture `pg_blocking_pids()`, `pg_locks`, transaction outcomes, and PostgreSQL SQLSTATE `40P01`. Assert that PostgreSQL detects a deadlock and that one transaction rolls back; do not assume which session is chosen as victim.
6. From a third session, verify the committed User/UploadLease state and that no partial cleanup intent or false `cleaned` state was committed. Keep provider I/O mocked or absent.

Run the same lock-pair proof against the shared deletion helper semantics used by both self-service and administrative deletion; route-level tests may separately verify both routes call that helper before deleting the User. SQLite and mocked lock calls are not acceptable evidence.

### Protocol consequence

Do not patch only one compensation callsite or move a single lock without reviewing all UploadLease transitions, ownerless cleanup after User deletion, FK-trigger effects, and the global CHAT-012 order. Any eventual correction must preserve durable cleanup intent, account-prefix admission, and fail-closed behavior when the User row no longer exists. No runtime code, migration, worker, or provider behavior was changed by this audit update.


### Follow-on lifecycle edge review — cleanup intent finalization — 2027-01-01

A further caller audit found a second relevant lock edge that must be included in the same UploadLease/account-deletion proof. It is not yet a separate deadlock finding because the order in which PostgreSQL executes the two child-table FK actions must be observed, not inferred.

**Immediate compensation success/failure finalization:**

- After exact-object provider I/O, `files.py` calls `record_upload_cleanup_attempt()`, which conditionally UPDATEs the `UploadCleanupIntent` row.
- On successful delete, it then calls `mark_upload_lease_cleaned()`, which UPDATEs the matching `UploadLease` row in the same transaction, followed by commit.
- This creates an explicit **UploadCleanupIntent → UploadLease** edge.
- `UploadCleanupIntent.user_id` also has `ON DELETE SET NULL` to `users.id`, while `UploadLease.user_id` has its own `ON DELETE SET NULL` FK. Account deletion therefore has implicit FK update edges from User to both child tables.
- `enqueue_account_storage_cleanup()` reads UploadLease and UploadCleanupIntent without `FOR UPDATE`; it does not establish an explicit child-row lock order before the parent delete.
- The source alone does not prove which child-table FK action PostgreSQL reaches first, so do not declare a second cycle from this edge without an independent PostgreSQL observation.

**Expanded proof matrix:**

1. Reproduce the already identified compensation **UploadLease → User** versus deletion **User → UploadLease** cycle using independent PostgreSQL sessions and the real FK action. Capture SQLSTATE `40P01`.
2. Exercise cleanup finalization **UploadCleanupIntent → UploadLease** concurrently with account deletion. Capture actual blocking PIDs and lock rows, and determine the FK child-action order. If the delete holds UploadLease while waiting for UploadCleanupIntent, assert whether PostgreSQL detects a second deadlock; if it waits on the intent first, verify the finalizer can complete without a cycle.
3. Verify both account-deletion entry points (self-service and admin) retain the same User-first serialization and transaction rollback behavior.
4. Verify post-deadlock committed state from a third session: User deletion either commits atomically with both FK detachments and cleanup outbox intent, or rolls back; cleanup intent and lease generations/status must not be partially advanced.
5. Keep provider I/O absent or mocked; test the DB transition only. Do not use SQLite or mocked row locks as evidence.

**Classification update:** the original UploadLease → User inversion remains **New — source-level inversion; PostgreSQL reproduction Test Gap**. The UploadCleanupIntent → UploadLease edge is **Extended lock-graph coverage / FK-order Test Gap**, not a separate confirmed deadlock finding. This review changes no application code or migration and does not authorize a partial lock-order fix.


### Existing test coverage inventory — 2027-01-01

The current-main test files were re-read to avoid treating nearby tests as proof of this race:

- `tests/test_upload_leases.py` covers compare-and-swap transitions and a simulated detached `user_id`, but does not use independent PostgreSQL sessions for upload-compensation versus account deletion.
- `tests/test_upload_cleanup_intents.py` covers idempotent enqueue, attachment ownership checks, monotonic attempts, terminal completion, and SAVEPOINT behavior; it does not cover the FK/delete interleavings.
- `tests/test_profile.py` covers successful self-service deletion and operation ordering with mocks; it does not exercise the FK lock wait against a live upload lease.
- `tests/test_file_read_leases.py` already contains reusable PostgreSQL concurrency patterns: independent SQLAlchemy sessions, worker threads/events, backend PID capture, polling `pg_blocking_pids()`, and final-state assertions. This is the best existing harness to adapt for the upload proof.
- `tests/test_storage_cleanup_outbox.py` also demonstrates independent sessions, but its stale-worker reclaim tests do not establish the UploadLease/User or UploadCleanupIntent/UploadLease lock order.

Therefore this is not a duplicate of an existing test. It is a **Test Gap**. No test was added or executed during this source audit. The intended new PostgreSQL coverage should live alongside the upload lifecycle tests or in a dedicated narrowly scoped test module, and must run against a disposable PostgreSQL database with no provider calls.

The Reader Lease source interleaving matrix added below is also a test requirement; existing independent-session tests for acquisition/deletion do not cover heartbeat, release, unresolved, or cleanup-check races.


### UploadLease production-call graph — implementation boundary — 2027-01-01

A default-branch code-search of all state-transition helpers found:

- Production request path calls: `create_upload_lease()`, `complete_ingress_upload_lease()`, `mark_upload_lease_cleanup_pending()`, and `mark_upload_lease_cleaned()`, all from `app/routers/files.py`.
- `queue_upload_lease()`, `claim_upload_lease()`, `heartbeat_upload_lease()`, and `finalize_upload_lease()` appear only as definitions in `app/services/upload_leases.py` and references in `tests/test_upload_leases.py`; no production caller was found on the audited `main` tree.
- Consequently, the audited main branch currently exercises direct request ingress and compensation, not a wired background upload/parser worker lifecycle through queued/processing transitions. This aligns with the already recorded absence of the parser worker/hold modules; do not create a duplicate finding.
- The helper docstrings require callers of claim/heartbeat to acquire/revalidate the User lock first, but that contract is documentation rather than enforcement inside those helper functions. Any future worker integration must make User-first serialization explicit and prove it across the full operation before external I/O.
- Classification: **Confirmed implementation boundary / extension of the existing upload/parser worker gap**, not a new lock inversion. No production worker or state transition was activated or added.


### FK migration provenance and ORM boundary — 2027-01-01

The migration definitions were checked directly on current `main`:

- `0083_upload_leases.py` creates `upload_leases.user_id → users.id ON DELETE SET NULL`.
- `0084_upload_cleanup_intents.py` creates `upload_cleanup_intents.user_id → users.id ON DELETE SET NULL` and `upload_cleanup_intents.lease_id → upload_leases.id ON DELETE SET NULL`.
- `User` has no ORM relationship mapped to either `UploadLease` or `UploadCleanupIntent`. The child-row detachment for these two references is therefore performed by PostgreSQL referential actions during parent deletion, rather than an explicitly ordered SQLAlchemy relationship cascade.
- Migration creation order is not evidence of runtime FK-trigger execution order. Do not infer whether PostgreSQL processes the UploadLease or UploadCleanupIntent child action first from migration filenames or table creation order.

The test must exercise the real route transaction or the same production deletion helper and actual FK constraints. A raw `DELETE users` test is useful as a minimal FK mechanism probe, but it does not replace route-level verification of the User lock, workspace retention steps, account cleanup outbox, rollback, and dispatch-after-commit behavior. Exercise both `users.delete_account()` and `admin.delete_user()` in route-level coverage; both are User-first, but the self-service route verifies password first while the admin route re-reads the target User after waiting for its lock.

For the two-session inversion test, keep Session A's lease update uncommitted, start the real deletion transaction in Session B, and wait until PostgreSQL reports Session B blocked by Session A before making Session A request the User lock. This proves the intended interleaving rather than relying on sleeps. A third session must verify atomic final state after the deadlock victim rolls back. Record backend PIDs and query `pg_blocking_pids()`/ `pg_locks`; do not hard-code the victim. For finalization, separately hold/update the UploadCleanupIntent and then UploadLease in the real production order while account deletion reaches its FK actions. Observe, rather than assume, which FK edge is reached first.

No PostgreSQL concurrency test was added or run by this documentation update. This remains source-level proof plus an explicit Test Gap; no second deadlock finding is created.


### Reader Lease heartbeat/close versus file deletion — detailed source interleaving — 2027-01-01

The current-main source was re-read at the reader lifecycle boundary:

- `delete_file()` locks actor/uploader User rows in ascending order, then Workspace where applicable, then the FileAttachment row. In the same transaction it enqueues durable cleanup, sets `deletion_status = deletion_pending`, advances the per-file `FileReadLeaseFenceCounter`, and commits.
- `acquire_file_read_lease()` takes User → Workspace (for shared project scope) → FileAttachment locks and rejects non-available attachments. This serializes initial admission with the delete path.
- `renew_file_read_lease()` does not use the same complete lock path. The identity-free branch conditionally updates the lease using an EXISTS predicate for an available non-project FileAttachment and current fence. The identity-bearing private/workspace-only branch can also update the lease without locking User or FileAttachment; the project branch locks Workspace but not the FileAttachment row or User rows before its conditional lease UPDATE.
- `release_file_read_lease()` and `mark_file_read_lease_unresolved()` conditionally UPDATE the lease row and commit independently; they do not acquire the User/Workspace/FileAttachment deletion lock path.
- Delete advances the fence counter and changes attachment state, but does not itself lock/update each reader lease row. The heartbeat's conditional predicate and delete's fence/state transition therefore need real PostgreSQL interleaving proof; source inspection alone cannot establish whether every interleaving is safely ordered under MVCC and row locks.
- The cleanup worker separately reads active/unresolved reader leases before provider deletion. Its read/check is not yet a durable admission barrier that prevents a concurrent renewal or unresolved transition from changing the lease set after inspection.

**Classification:** Extended the existing Reader Lease renewal/release versus delete **Test Gap**. This is not a newly reproduced reader/delete race and must not be recorded as a separate runtime defect.

**Required PostgreSQL matrix:** (1) private identity-free heartbeat versus delete; (2) private identity-bearing heartbeat versus delete; (3) workspace-only heartbeat versus delete; (4) project heartbeat with Workspace lock versus project/file delete; (5) release and unresolved transitions versus delete and cleanup-worker reader check. Use independent sessions, explicit barriers/events rather than sleeps, capture backend PIDs and `pg_blocking_pids()`/`pg_locks`, assert the final fence generation, attachment status, lease status/expiry and cleanup decision from a third session. Include both orders (heartbeat first and delete first), and test whether a cleanup worker can pass its reader check while a heartbeat commits. Provider I/O must be mocked or absent.

No PostgreSQL test was added or run in this source-audit update. Do not patch heartbeat locks in isolation: reconcile the entire reader/upload/parser/cleanup global lock order first. No runtime or migration is authorized by this finding.


### Parser-hold branch audit — PR #832 boundary — 2027-01-01

The existing parser-hold foundation was inspected at PR #832 HEAD `e82b21199b0f923e2cf4d6bc503f5cb07dfcbe0c` (not current `main`):

- `_lock_current_lease()` and `_lock_lease_for_hold_identity()` acquire User first, then UploadLease `FOR UPDATE`; activation and source authorization then lock DurableParserHold. Finalization additionally locks FileAttachment after the hold.
- `open_parser_source_with_hold()` calls `authorize_parser_source_access()` and invokes the supplied `source_opener()` while the same SQLAlchemy transaction remains active. It closes the returned handle and rejects if the transaction ended during the call.
- This serializes the source-open authorization boundary against transitions that need the same User/UploadLease/Hold locks, but it also retains database row locks and an open transaction across the source-open operation. It is not evidence of a completed global lock proof, and its blocking duration/provider behavior has not been established by this audit.
- `release_durable_parser_hold()` is deliberately disabled; unresolved transition retains the source. The model/service documentation says this foundation is disconnected from upload/runtime workers.
- PR #832 remains a separate existing Draft foundation, not a runtime-enabled implementation. Its audited HEAD `e82b21199b0f923e2cf4d6bc503f5cb07dfcbe0c` has CI run `52889217268` and CodeQL run `52889217252` both successful on that exact SHA; this validates that branch's checks only, not parser safety or CHAT-012.

**Classification:** Extended the existing Parser source-open/termination and implementation-boundary proof obligation. No new independent finding is created. Required follow-up is to test source-open versus hold unresolved/finalization/owner deletion with independent PostgreSQL sessions and a controlled blocking opener, capture lock waits and transaction duration, and verify the source handle is closed on every rejected/failed path. Provider I/O must remain mocked. Do not wire workers or enable release/runtime based on these tests alone.


### Cleanup outbox, prefix pagination, Preview lifecycle, and archive admission — source audit — 2027-01-01

#### Cleanup worker and prefix deletion

Current-main source confirms:

- Outbox claims are short transactions using `FOR UPDATE SKIP LOCKED`, set `running` + lease token, and commit before provider I/O.
- Provider I/O occurs outside the claim transaction. Success/failure metadata is later written only when the same row remains `running` with the same lease token.
- Stale `running` rows are reclaimed after 15 minutes. This fences stale DB completion but does not stop an already-started external delete; existing PostgreSQL test deliberately causes two invocations and asserts `calls["count"] == 2`.
- Prefix cleanup checks reader leases, upload leases, and pending upload-compensation intents using a separate DB session, closes it, then calls `delete_user_objects()`. These are observations, not a durable prefix admission barrier; new admission or state transitions can race after the check.
- `delete_user_objects()` uses the SDK paginator over `list_objects_v2`, and deletes each page in chunks of at most 1000. It raises on per-response `Errors`.
- Existing large-prefix test returns a single paginator page containing 1001 keys and proves chunking `[1000, 1]`; it does **not** prove a multi-page traversal, continuation-token progression, or a failure on a later page after earlier pages have already been deleted.

**Classification:** Extended the existing cleanup-worker stale-reclaim / prefix-cleanup Test Gap. The duplicate external invocation is already represented by the existing stale-worker finding; do not create a duplicate. Multi-page prefix coverage is a Test Gap, not a proven implementation defect.

Required tests: multi-page paginator with at least three pages, empty intermediate page, >1000 keys on a later page, repeated keys if provider may return them, and injected failure on a later page; verify exact requested prefix and idempotent retry behavior. Separately, independent PostgreSQL sessions must demonstrate that prefix cleanup cannot pass its final admission barrier while a new upload/reader/compensation admission is accepted. No live provider calls.

#### Preview artifact lifecycle

Current-main source confirms:

- Build reads project files, releases the DB connection before the external builder, rechecks project access after build, captures the exact storage profile, releases the connection, then publishes objects externally.
- The publication path writes each object before registry metadata exists. On known publish/registry failure it queues exact-key cleanup compensation; if compensation enqueue itself fails, it logs the failure and cannot claim durable cleanup.
- `register_preview_artifact()` locks existing active artifact rows but does not first lock/revalidate the Workspace/Project through the same lock path used by project deletion.
- Project deletion locks Workspace, rechecks authorization, locks preview artifact rows, and enqueues cleanup before deleting the project.
- `serve_preview_artifact()` reads active metadata and then fetches the object without a durable preview-reader lease/object guard. It performs provider read while its request DB session remains checked out.
- Expiry/deletion enqueue cleanup and update artifact metadata, but no durable reader admission protocol is visible in the read route.
- FK/cascade on ProjectPreviewArtifact cannot alone prevent orphaned object writes or prove ordering between publish, registration, read, and deletion.

**Classification:** Extended the existing Preview lifecycle Test Gap. No reproduced race or new independent finding. Required independent-session PostgreSQL tests: publish/object write vs project delete/archive, register vs project delete, reader admission vs artifact delete/expiry, cleanup vs in-flight read, and compensation enqueue failure. Use a controllable fake provider and assert metadata + object state from a third session. Include the order where object write completes but project deletion wins before registry insert; prove no orphan survives or that it is durably quarantined for cleanup.

#### Agent-created project archive

Current-main source confirms:

- `_create_project_archive()` writes the archive locally, checks quotas, releases the DB connection, and uploads directly to the user object prefix without UploadLease or durable prefix/object admission.
- After provider upload it rechecks project edit ACL, then creates FileAttachment and ConversationFileLink and writes project files in one DB transaction.
- If ACL is revoked, it attempts `delete_stored_file()` directly and suppresses deletion errors. If later persistence fails, it rolls back and again attempts direct deletion while suppressing errors.
- Thus the archive path has no durable cleanup intent if compensation fails, and the prefix cleanup check cannot see an upload lease for this archive. This extends the previously recorded archive admission/compensation obligation; do not split it into a duplicate finding.

**Classification:** Extended existing Upload admission/compensation and archive lifecycle proof gap. Required tests: account/project deletion and prefix cleanup vs archive upload; ACL revocation after provider write; DB failure after provider write; failed compensation must leave a durable exact-profile cleanup intent or a fail-closed unresolved state. Provider calls must be mocked. Do not patch archive in isolation before global lock order is proven.

No PostgreSQL test was added or run in this update. Source was inspected only. No runtime/migration/worker/provider/production changes.


### Assistant workspace-share discovery and partial global lock graph — 2027-01-01

#### Assistant share-set discovery

Current-main source confirms:

- _lock_assistant_version_context() reads the current AssistantWorkspaceShare.workspace_id set without row locks, locks the discovered Workspace rows in ascending order, then locks the Assistant row.
- Share creation and unshare both lock the target Workspace first, revalidate membership, then lock the Assistant row before inserting/deleting the share row. Project deletion also locks Workspace before assistant retention work.
- The snapshot writer therefore has a discovery-to-lock interval in which a new share can be committed after the workspace set was read but before the Assistant lock is obtained. The writer can then proceed with an incomplete workspace lock set.
- Existing PostgreSQL tests cover snapshot creation versus retention when the relevant share/assistant lock context is already established, and restore versus retention. The inspected test set does not establish the concurrent new share insertion interleaving with snapshot writer/retention.
- This source sequence alone does not prove a deadlock or data corruption. The share mutation's Workspace → Assistant ordering and the writer's discovered Workspace(s) → Assistant ordering must be tested under the precise race, including the effect of a workspace deletion already holding that newly shared Workspace.

**Classification:** Extended the previously recorded Assistant workspace share-set discovery race / Test Gap. Do not create a duplicate finding and do not claim a reproduced defect.

Required PostgreSQL interleavings: (1) writer discovers empty set, share creator acquires Workspace and Assistant then commits, writer acquires Assistant with stale empty set; (2) writer discovers existing set while concurrent share/unshare occurs on a second workspace; (3) workspace deletion races with share insertion and snapshot writer. Capture workspace and assistant backend lock waits and verify the committed share set, snapshot version, and retention scrub from a third session. A candidate repair must be selected only after the full graph is proven; possible approaches include a stable Assistant-row serialization point before share-set discovery or a schema-level share-set generation protocol, but either can change lock ordering and is not approved for implementation here.

#### Partial lock graph extracted from source (not a proven global order)

Observed transaction-held edges:
- Account deletion: User → Workspace(s) → Assistant(s) → AssistantVersion(s) → AssistantFileLink(s); account deletion also reaches UploadLease and UploadCleanupIntent through FK referential actions during User deletion.
- Project deletion: Workspace → ProjectPreviewArtifact → Assistant(s) → AssistantVersion(s) → AssistantFileLink(s) → FileAttachment bulk update; exact implicit FK/cascade edges remain to be included.
- Assistant snapshot/restore: discovered Workspace(s) → Assistant → AssistantVersion → AssistantFileLink.
- Assistant share/unshare: Workspace → Assistant → AssistantWorkspaceShare.
- Upload compensation: UploadLease → User → FileAttachment → UploadCleanupIntent (source-level inversion against account deletion's User → UploadLease FK action).
- Cleanup worker: outbox claim row (short transaction) → commit → external provider I/O → conditional outbox finalize; stale reclaim may overlap old provider I/O.
- Preview publish/read/cleanup: external object write before registry insert; Workspace → ProjectPreviewArtifact for project deletion; preview read currently has no durable reader admission.
- File deletion: ordered User(s) → Workspace → FileAttachment, then durable outbox intent and reader fence; Reader Lease heartbeat/close transitions do not all share this order.

This is a **partial observed graph**, not a global acyclic lock proof. It deliberately omits unresolved implicit FK lock acquisition order, trigger execution order, bulk DML locks, provider-operation fencing, and races involving newly discovered resource sets. No lock order should be treated as approved from this table alone.

No Runtime, migration, tests, provider calls, or production changes were made in this source-audit update.


### ORM foreign-key cascade edges relevant to the global lock proof — 2027-01-01

Current-main model declarations confirm these database-side referential actions:

| Parent / referenced row | Child FK | Action |
|---|---|---|
| User | Assistant.user_id | CASCADE |
| Assistant | AssistantVersion.assistant_id | CASCADE |
| Assistant | AssistantFileLink.assistant_id | CASCADE |
| FileAttachment | AssistantFileLink.file_id | CASCADE |
| Assistant | AssistantWorkspaceShare.assistant_id | CASCADE |
| Workspace | AssistantWorkspaceShare.workspace_id | CASCADE |
| User | AssistantWorkspaceShare.shared_by_user_id | CASCADE |
| User | FileAttachment.user_id | CASCADE |
| Workspace | FileAttachment.workspace_id | SET NULL |
| Project | FileAttachment.project_id | SET NULL |
| Workspace | Project.workspace_id | CASCADE |
| User | Project.owner_id | CASCADE |
| Assistant | Project.assistant_id | SET NULL |
| Project | ProjectPreviewArtifact.project_id | CASCADE |
| FileAttachment | ConversationFileLink.file_id | CASCADE |
| Conversation | ConversationFileLink.conversation_id | CASCADE |
| FileAttachment | FileChunk.file_id | CASCADE |
| StorageProfile | FileAttachment.storage_profile_id / ProjectPreviewArtifact.storage_profile_id | RESTRICT |

These FK actions are not ordinary application-level lock calls. Parent delete/update can cause PostgreSQL referential-integrity triggers to visit and modify child rows, while concurrent child inserts/updates can acquire key-share or row locks on parent/child records. A transaction's apparent ORM lock order therefore does not enumerate the complete wait-for graph.

Particularly important overlapping child sets:
- Assistant deletion and FileAttachment deletion can both cascade into AssistantFileLink.
- User deletion cascades into Assistant, FileAttachment, Project, and AssistantWorkspaceShare; those parent rows in turn cascade into AssistantVersion, AssistantFileLink, ConversationFileLink, FileChunk, ProjectPreviewArtifact, and other rows.
- Workspace deletion cascades into Project and AssistantWorkspaceShare, while FileAttachment.workspace_id is SET NULL; project deletion separately privatizes attachments and removes AssistantFileLink references through bulk DML.
- Project deletion cascades ProjectPreviewArtifact while the route first locks and enqueues cleanup for artifact rows; FK cascade is a second path that must be tested against explicit artifact cleanup.
- StorageProfile RESTRICT can make deletion fail if any attachment or preview artifact still references it; cleanup must not delete the profile before all such references are gone.

**Classification:** This is an expansion of the existing FK/cascade/bulk-DML Test Gap, not a reproduced deadlock. ORM declarations establish intended FK actions, but actual deployed migration constraints and PostgreSQL trigger/lock behavior must be verified on a disposable database built from the exact migrations.

Required matrix: concurrent User deletion vs assistant/file/project/workspace cascades; Assistant deletion vs FileAttachment deletion where both target AssistantFileLink; Workspace deletion vs project deletion/share/unshare; Project deletion vs preview artifact registration/expiry; bulk retention DELETE/UPDATE vs FK cascades; StorageProfile delete vs attachment/preview references. Observe PostgreSQL locks/wait chains and SQLSTATE 40P01 without assuming which transaction is selected as victim. Verify all-or-nothing final state from a third independent session.

No test was added or run. No migration or runtime changes were made.


### Cleanup finalization lock edges and workspace membership bulk DML — 2027-01-01

#### Storage cleanup worker finalization

The current-main storage cleanup batch success transaction performs the following operations after provider I/O:

1. SELECT FOR UPDATE the StorageCleanupOutbox row, conditional on status='running' and the exact lease token.
2. Load and ORM-delete FileAttachment when file_attachment_id is present (including its FK cascades).
3. Read pending UploadCleanupIntent rows matching object key and storage profile (the SELECT itself is not FOR UPDATE).
4. Bulk UPDATE the linked UploadLease rows to cleaned.
5. ORM-update each UploadCleanupIntent to completed.
6. Update the outbox row to completed and commit.

Observed transaction-held order therefore includes StorageCleanupOutbox → FileAttachment/cascade children → UploadLease → UploadCleanupIntent on the matching delete-file path.

The immediate compensation success path in files.py instead calls record_upload_cleanup_attempt() (conditional UPDATE of UploadCleanupIntent) and then mark_upload_lease_cleaned() (conditional UPDATE of UploadLease), giving UploadCleanupIntent → UploadLease. This is a reverse pair of source-level row-lock edges if both paths can act concurrently on the same intent/lease generation. The outbox worker's intent discovery is not locking, so it may observe a committed pending version while another transaction holds an uncommitted intent update, then wait on the Lease while the first transaction waits on the Lease/Intent in reverse order. Whether the two paths can reach the same object/intent concurrently under valid lifecycle transitions is not established; the immediate-success path does not itself enqueue an outbox row, while failed immediate deletion does enqueue one. Do not claim a reproduced deadlock or assume this overlap is reachable.

**Classification:** Extended existing UploadLease/UploadCleanupIntent lock-graph Test Gap; candidate reverse lock edge identified, no SQLSTATE 40P01 reproduced.

Required disposable-PostgreSQL proof:
- Build a valid state with one UploadLease, one pending UploadCleanupIntent referencing its exact generation, and a matching delete_file outbox row only if a valid application path can create that combination.
- Session A: hold the UploadCleanupIntent conditional UPDATE from record_upload_cleanup_attempt(succeeded=True) before mark_upload_lease_cleaned().
- Session B: perform worker success finalization: lock outbox row, read pending intent, update lease, then flush intent completion.
- Use barriers, not sleeps; capture backend PIDs, pg_blocking_pids(), pg_locks, SQLSTATE 40P01 and final intent/lease/outbox state from a third session.
- First establish whether the matching rows and both operations can coexist through real application state transitions. If they cannot, record the non-reachability proof and keep the graph edge annotated as mutually exclusive.
- Repeat with account deletion's FK SET NULL on UploadLease and UploadCleanupIntent; include actual self-service/admin route transactions.
- Provider I/O must be absent or mocked.

#### Workspace member removal bulk DML

remove_workspace_member() acquires Workspace FOR UPDATE, revalidates the manager and membership, then _revoke_workspace_project_memberships() bulk-deletes matching ProjectMember rows before deleting WorkspaceMember. ProjectMember has CASCADE FKs to both WorkspaceProject and User. Project deletion takes Workspace before deleting Project, and account deletion takes User before Workspace inventory/retention and then deletes User. These bulk/FK paths add Workspace → ProjectMember and parent-delete → ProjectMember edges to the graph. No reverse cycle is established from this source sequence alone. Add the following PostgreSQL interleavings to the FK/bulk-DML matrix: workspace member removal vs project deletion; workspace member removal vs account deletion; project deletion vs account deletion, with exact child-row final state and lock-wait capture.

No runtime or migration changes, PostgreSQL tests, provider calls, or production operations were made.


### Migration FK verification and adjacent RLS/Stage workflow findings — 2027-01-01

#### Actual migration constraints versus ORM declarations

The migration source was checked against the current-main ORM models for the upload-cleanup path:

- `0083_upload_leases` creates `upload_leases.user_id → users.id ON DELETE SET NULL` and `attachment_id → file_attachments.id ON DELETE SET NULL`.
- `0084_upload_cleanup_intents` creates `upload_cleanup_intents.user_id → users.id ON DELETE SET NULL` and `lease_id → upload_leases.id ON DELETE SET NULL`.
- `0095_storage_binding_provenance` adds `upload_cleanup_intents.storage_profile_id → storage_profiles.id ON DELETE RESTRICT`.
- `0096_upload_admission_barrier` adds non-FK `account_user_id` and `storage_profile_id → storage_profiles.id ON DELETE RESTRICT` to `upload_leases`, backfills ownership/provenance conservatively, and preserves pending cleanup barriers.
- `0085_storage_cleanup_outbox` deliberately creates no FK from its user/attachment identifiers, so committed cleanup instructions survive parent deletion. Later `0088_transactional_file_delete` adds the StorageProfile RESTRICT reference and attachment identifier.

These migration edges agree with the inspected ORM declarations for the listed columns. The self-service and administrative account-delete routes both lock User before workspace retention and the final User delete. The FK SET NULL actions then update UploadLease and UploadCleanupIntent rows as part of referential integrity. This confirms the previously identified reverse lock-order candidate at the schema level; it does not prove a deadlock. The exact trigger/row-lock interleaving still requires independent PostgreSQL sessions and SQLSTATE 40P01 observation.

**Classification:** Extended evidence for the existing UploadLease/account-deletion lock-order finding; no duplicate finding and no reproduced deadlock.

#### New source-level RLS migration gap: StorageCleanupOutbox

The `0081_harden_all_public_tables` migration enables RLS on its explicit 46-table list, but that list predates the later creation of `storage_cleanup_outbox` in migration `0085_storage_cleanup_outbox`. The outbox creation migration does not enable RLS, the ORM model does not enable it, and source search found no later migration enabling RLS for this table. By contrast, the later `upload_leases` and `upload_cleanup_intents` migrations explicitly enable RLS.

The repository's Stage migration workflow checks that RLS is enabled on every public table, so this table would be included in its `rls_off` check if execution reaches that step. Whether any deployed Data API role can actually read or mutate the table is not established here; role grants and deployed catalog state were not inspected. Treat this as a source-level hardening gap, not a confirmed data exposure.

**Classification:** New — migration/RLS coverage gap. No production DB inspection or change was performed.

Required validation/fix: add an additive migration enabling RLS on `storage_cleanup_outbox` (default-deny; no policies unless separately approved), then verify on a disposable PostgreSQL/Supabase-compatible database that all public application tables have `relrowsecurity=true` and that anon/authenticated/service roles have only intended grants. Do not alter production.

#### New Stage migration verifier drift

The current `.github/workflows/stage-db-migrations.yml` runs `python -m alembic upgrade head`, but its verification step hardcodes `expected_head = "0081_harden_all_public_tables"`. The current migration chain contains later revisions through `0096_upload_admission_barrier` (which revises `0095_storage_binding_provenance`), so the hardcoded version check is stale relative to the repository migration head. The same workflow also checks all public tables for RLS, which would expose the outbox omission above if the version check were corrected or bypassed.

**Classification:** New — Stage migration workflow verification drift. This is a deterministic source inconsistency; the workflow was not run in this audit and no Stage database was touched.

Required validation/fix: derive expected Alembic head(s) from the checked-out migration graph rather than pinning an ancestor revision; verify the database's `alembic_version` against those heads after upgrade; run the workflow only against an explicitly disposable/authorized Stage database. Add a regression test for head drift and the all-public-table RLS assertion.

No migration, runtime, workflow, production, or database changes were made. No PostgreSQL concurrency tests were added or run. These adjacent findings do not change CHAT-012's Global Lock Proof Pending status.


#### RLS inventory expansion after reviewing the complete post-0081 migration sequence

A broader inventory of post-baseline table-creation migrations shows the source-level RLS gap is not limited to `storage_cleanup_outbox`:

| Migration | Table created | RLS in creation migration | Later enablement found |
|---|---|---|---|
| `0083_upload_leases` | `upload_leases` | Enabled | Not needed |
| `0084_upload_cleanup_intents` | `upload_cleanup_intents` | Enabled | Not needed |
| `0085_storage_cleanup_outbox` | `storage_cleanup_outbox` | Not enabled | None found |
| `0087_storage_profiles` | `storage_profiles` | Not enabled | None found |
| `0089_file_attachment_read_leases` | `file_attachment_read_leases` | Not enabled | None found |
| `0093_reader_lease_fencing` | `file_read_lease_fence_counters` | Not enabled | None found |

The `0081_harden_all_public_tables` list predates these later tables. The later migrations that create upload leases/intents explicitly preserve the default-deny RLS posture, while the outbox, storage-profile registry, durable reader-lease table and fence-counter table do not. The migration/model source therefore supports one broader **RLS coverage gap** across these four internal tables, not four separate findings. No later RLS enablement was found in source search.

The contents include internal storage backend identity/paths, cleanup object keys/fallback paths, user/file identifiers, reader lifecycle metadata and fencing generations. These are operationally sensitive. However, no role grants, Supabase Data API exposure configuration, or deployed catalog state were inspected; actual unauthorized read/write access is **not established**.

**Classification:** Extended the New migration/RLS coverage finding from one table to four tables. No duplicate finding; no confirmed data exposure.

Required remediation remains additive and default-deny: enable RLS on all four tables, do not add Data API policies without a separate authorization design, and verify grants/roles plus `pg_class.relrowsecurity` on a disposable database. The Stage workflow's all-public-table RLS assertion should be retained after its expected-head drift is fixed.


### Account/project/workspace deletion route lock-order continuation — 2027-01-01

Inspected the actual current-main delete routes and retention helpers, not just ORM metadata:

- Self-service `DELETE /users/me` and administrative `DELETE /admin/users/{user_id}` both acquire the target `User FOR UPDATE`, then call `privatize_account_workspace_attachments()`. That helper inventories owned workspaces/projects, locks all discovered Workspace rows in ascending ID order, then discovers matching FileAttachments and enters `_privatize_attachment_ids()`.
- `_privatize_attachment_ids()` discovers candidate Assistant/AssistantVersion references, locks Assistant rows in ascending ID order, re-scans snapshots after Assistant locks, locks matching AssistantVersion rows in ascending ID order, then bulk-deletes matching AssistantFileLink rows and bulk-updates FileAttachment scope columns. The effective intended application order is therefore User → Workspace(s) → Assistant(s) → AssistantVersion(s) → AssistantFileLink bulk DML → FileAttachment bulk DML, followed by the account-delete FK/cascade actions at flush/commit.
- Project deletion acquires Workspace FOR UPDATE and revalidates membership; locks matching ProjectPreviewArtifact rows; enqueues preview cleanup in the same transaction; performs Conversation.project_id bulk UPDATE; calls project attachment privatization (re-acquiring the same Workspace row in the same transaction); then deletes WorkspaceProject, invoking configured FK cascades/SET NULL actions.
- Workspace member removal acquires Workspace FOR UPDATE, revalidates manager/target membership, then bulk-deletes ProjectMember grants before deleting WorkspaceMember. ProjectMember has CASCADE FKs to WorkspaceProject and User. This confirms the previously recorded Workspace → ProjectMember edge; no reverse cycle was established from these route sequences.
- Project file and project memory deletion routes were also inspected; they delete their own rows after project authorization but do not acquire explicit Workspace row locks in the delete handlers. Their exact FK/cascade interactions remain part of the broader project-delete/bulk-DML PostgreSQL matrix, not a separate defect on source inspection alone.

**Classification:** Extended existing FK/cascade/bulk-DML and Workspace ProjectMember Test Gap records. This is route-level ordering evidence, not a new deadlock finding. No SQLSTATE 40P01 or inconsistent final state was reproduced.

Required independent-session tests remain:
1. account deletion (self-service and admin) vs upload finalization/cleanup and vs project deletion in a workspace the target owns or has a project in;
2. project deletion vs project-member removal and preview artifact registration/expiry;
3. workspace member removal vs account deletion and project deletion;
4. account deletion vs AssistantFileLink attach/detach and AssistantVersion restore/snapshot writers;
5. capture backend PIDs, `pg_blocking_pids()`, `pg_locks`, wait graph, SQLSTATE and third-session final state.

The route-level source review does not close CHAT-012 Global Lock Proof. No code, migration, runtime, database, provider, or production change was made.


#### Upload compensation → account deletion inversion: reachable application path traced

A further trace through the actual direct-ingress upload route strengthens the previously recorded source-level inversion:

1. Upload admission calls `lock_user_for_update(User)`, creates the UploadLease, then commits/releases the connection before provider I/O.
2. If provider `put_file` fails, the route calls `mark_upload_lease_cleanup_pending()` first. That conditional UPDATE takes the UploadLease row lock.
3. In the same transaction, it then calls `enqueue_upload_cleanup_intent()`, which executes `SELECT User.id ... FOR UPDATE` before checking FileAttachment and locking/creating the UploadCleanupIntent.
4. In parallel, self-service/admin account deletion locks the same User row first. Its final User delete invokes the actual `upload_leases.user_id ON DELETE SET NULL` referential action, which must update the UploadLease row.

This establishes a reachable source-level cycle for the same account and lease: compensation can hold UploadLease and wait for User, while account deletion holds User and reaches the FK update that waits for UploadLease. The same order appears in `cleanup_unfinalized_upload()` after its explicit `db.rollback()`. This is materially stronger than a hypothetical edge pair: both sides are reachable through real route paths after the admission transaction has committed.

**Classification:** Extended the existing New source-level lock-order inversion finding with concrete route reachability. Still **not a reproduced database deadlock**; no SQLSTATE `40P01` has been observed.

Required proof: PostgreSQL integration test with two independent sessions and barriers:
- Session A executes the real failure-compensation transition through UploadLease cleanup-pending and pauses before `enqueue_upload_cleanup_intent` locks User.
- Session B executes the real self-service or admin account-delete route, acquires User, and proceeds to User deletion/FK SET NULL.
- Resume A; capture backend PIDs, `pg_blocking_pids()`, `pg_locks`, SQLSTATE and third-session final state.
- Repeat using `cleanup_unfinalized_upload()` path, and verify transaction rollback/compensation behavior if deadlock victim selection differs.
Provider call must be mocked; no real object-store operation. Do not fix only one route: establish a single global lock order for all compensation and account deletion paths before changing code.


#### Existing test coverage boundary for the reachable inversion

Existing PostgreSQL coverage provides reusable patterns but does not close this finding:
- `test_account_delete_holds_user_lock_until_audit_commit_on_postgres` proves account deletion retains the User lock through its transaction.
- `test_account_delete_waits_for_inflight_reader_lease_acquisition_on_postgres` proves Reader Lease acquisition serializes against account deletion.
- `test_successful_upload_compensation_outbox_releases_lease_and_intent` seeds a user-detached UploadLease + pending intent + outbox row and verifies successful worker finalization, but it is not a two-session lock-order test.
- `test_upload_lock_failure_attempts_cleanup_without_masking_original_error` mocks the User-lock failure/compensation path and does not observe PostgreSQL lock waits.

Therefore the UploadLease → User / User → UploadLease inversion is not a duplicate of these tests. The required regression must use two independent PostgreSQL sessions and the real route/helper path, with deterministic barriers and a third-session final-state check. No existing test was modified or rerun in this documentation-only continuation.
