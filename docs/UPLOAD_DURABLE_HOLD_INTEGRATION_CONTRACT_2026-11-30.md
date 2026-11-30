# Upload Durable-Hold Integration Contract

Date: 2026-11-30  
Status: design specification only; not implemented or migration-tested  
Scope: PR #767 upload leases/jobs and PR #811 storage guards/parser holds  
Safety: no changes to either PR branch; no hosted migration, worker activation, or deployment

## 1. Decision and non-negotiable invariants

The two PRs contain reusable primitives, but their current schemas do not yet establish a complete, enforceable relationship between a parser job, its immutable source, the durable hold, and the OS process boundary.

The integration must preserve these invariants:

1. **No parser bytes before committed admission.** The upload route must not materialize or expose source bytes to a parser until the transaction that commits the attachment, finalized lease, extraction job, durable hold, and dispatch intent has committed.
2. **One canonical source identity.** The job, lease, attachment, hold, and object guard must resolve to the same storage profile, namespace, object key, attachment ID, and source/lease generation.
3. **No expiry-based release.** Lease expiry, job expiry, heartbeat loss, cancellation, worker process exit, or direct-child exit is not proof that the source is no longer in use.
4. **Cleanup and admission serialize.** All parser admissions and destructive cleanup operations lock the namespace guard before the object guard. The lock is held through the transaction that commits the new hold or deletion fence.
5. **Terminal job != terminal hold.** A job may be succeeded, failed, or cancelled while its durable hold remains unresolved.
6. **Fail closed.** Missing controller evidence, unknown host/boot identity, lost containment, or ambiguous provider outcome leaves the hold blocking cleanup.
7. **Only verified containment can release.** A release transition must be authorized by a trusted containment controller and be fenced to the exact hold/job/containment generation.
8. **No hidden runtime assumptions.** The design must work only on hosts that pass the required containment capability probe. Do not assume a managed host such as Render grants cgroup v2 delegation.

## 2. Current contract gaps confirmed by source review

### PR #767

- `UploadProcessingJob.lease_id` references `UploadLease.id`, but the job has no immutable attachment or object-guard binding.
- Job lifecycle helpers fence database writes, but cancellation does not kill the parser process tree.
- The worker uses the ordinary short-lived file-read lease; it does not acquire a durable parser hold.
- The upload route still performs synchronous extraction. The worker/dispatcher is not the production upload-ingress path.

### PR #811

- `DurableParserHold.processing_job_id` is nullable `String(128)`; it is not a foreign key, is not unique, and may refer to no persisted job.
- Hold admission creates `preparing`; there is no complete activation, recovery, or release service in the reviewed change.
- `released_verified` currently requires a non-null evidence code and timestamp only. The database does not establish who issued the evidence, whether it is authentic, or whether the process boundary was actually empty.
- Host, boot, containment kind, and containment ID are nullable and are not required by the current state constraints.
- The hold service intentionally does not release holds. This is safer than an unverified release, but leaves the lifecycle incomplete.

## 3. Recommended relational binding

The final migration design should make the following relationships enforceable rather than relying on free-form identifiers.

### 3.1 One extraction job, one source hold

For extraction-stage jobs:

- Make the hold's job reference mandatory.
- Add a foreign key from hold to `upload_processing_jobs.id` with `ON DELETE RESTRICT`.
- Add a unique constraint on the hold's job reference so one extraction job cannot accidentally acquire multiple independent source holds.
- Require the job stage to be `extract` for this relationship. Enforce this in a database trigger or a normalized subtype/association table; a simple FK cannot enforce a predicate on the referenced row.
- Do not require a parser hold for an `index` job unless that stage actually reads the original source object. If it consumes persisted extracted text, its source dependency should be represented as a database/result dependency, not a fictitious parser-source hold.

### 3.2 Bind the job to the immutable source

Recommended normalized binding:

- The job stores a required source attachment reference and required object-guard reference for extraction jobs.
- The job retains its required lease reference.
- Add a composite FK or a narrowly scoped database trigger to prove that the lease's finalized `attachment_id` is the job's source attachment and that the lease object key equals the attachment object key.
- Bind the job's source guard to the same storage profile, namespace, and object key as the attachment. The guard must be an `object` guard, not a namespace guard.
- The hold must reference the same object guard as its job. A composite FK from the hold's (job ID, guard ID) pair to a unique pair on the job is preferred.
- Preserve immutable source identity after the job is created. A source change creates a new stage revision/job and new hold; it must not mutate the old job's source identity.

The exact FK shape depends on the final migration graph and existing nullability. Do not add a partially correct FK and describe it as full source integrity. Where a cross-table predicate cannot be represented by a standard FK, use a narrowly scoped PostgreSQL constraint trigger and test it under concurrent transactions.

### 3.3 Keep deletion and account lifecycle safe

- Job -> lease and hold -> job references must be restrictive.
- Hold -> object guard and guard -> storage profile references remain restrictive.
- Account deletion may remove the user-owned attachment, but must not cascade-delete the lease, job, hold, or object guard while parser containment is unresolved.
- The durable records must retain enough immutable source identity to complete safe recovery even after the user and attachment rows are removed.
- If the attachment is removed, source cleanup remains blocked until the controller has verified containment termination and the cleanup fence has safely completed.

## 4. Hold lifecycle state machine

The state machine below is normative. Every transition is transactional, idempotent, and fenced by hold ID, hold generation, opaque hold token, job ID, and job generation.

| From | To | Authorized actor | Required proof / precondition |
|---|---|---|---|
| absent | preparing | upload ingress | Exact object guard locked; source identity validated; same transaction creates attachment, finalized lease, extraction job, hold, outbox row |
| preparing | active | admission finalizer | Ingress transaction committed; job and source tuple re-read and match; controller boundary reserved |
| preparing | unresolved | recovery controller | Admission outcome or process creation outcome ambiguous |
| active | unresolved | worker/controller | Worker failed, cancelled, lost heartbeat, crashed, or controller lost authoritative state |
| active/unresolved | released_verified | containment controller only | Exact per-job boundary proven empty; evidence persisted and authenticated; matching generation/token rechecked under lock |
| released_verified | terminal | no further transition | Immutable audit record; no reactivation or reuse |

Rules:

- `preparing`, `active`, and `unresolved` all block object and namespace cleanup.
- There is no automatic transition from `unresolved` based on elapsed time.
- A stale worker cannot activate, renew, or release a hold after its job generation/token has changed.
- A retry that starts a new parser process must either safely reuse a hold whose containment boundary is still exclusively owned and proven empty before restart, or create a new job revision and hold. It must never overlap two parser attempts against an ambiguously owned source.
- A successful extraction result and job completion are committed atomically, but the hold is released only after the process boundary is independently proven empty.
- If the controller cannot prove emptiness after a host reboot or controller restart, keep the hold unresolved. An operator recovery procedure may investigate, but cannot waive the invariant by merely marking the job terminal.

## 5. Containment and release evidence

### 5.1 Required containment identity

Before parser launch, reserve a per-job OS containment boundary and persist:

- host instance identity;
- host boot identity;
- containment implementation and version;
- containment ID;
- job ID and job generation;
- hold ID, hold generation, and hold token hash;
- creation timestamp and controller instance identity.

Candidate implementation: delegated cgroup v2 subtree or an equivalently strong per-job container boundary. Process groups alone, multiprocessing daemon flags, direct-child PID checks, and parent-death signals are not sufficient proofs against arbitrary descendants retaining inherited/open file descriptors.

### 5.2 Release proof requirements

A release evidence record should be append-only and include:

- unique evidence ID;
- exact hold/job IDs and generations;
- host instance and boot IDs;
- containment kind and containment ID;
- controller identity and software version;
- observed-empty result and timestamp;
- kernel/OS boundary observation needed to prove no remaining tasks;
- evidence digest and authenticated controller signature or equivalent trusted provenance;
- idempotency key and audit correlation ID.

The database should not accept a direct arbitrary update to `released_verified`. Use a restricted database role plus a stored procedure or trigger that validates the evidence row and performs the state transition under row locks. The API/worker DB role must not have permission to bypass this path.

Evidence must be tied to the same host boot and containment generation. A PID list or a timestamp without authoritative boundary identity is insufficient. If the host boot identity changes, old in-memory process observations cannot be reused as proof.

### 5.3 Recovery behavior

- Controller restart: reconcile persisted active/unresolved holds against the authoritative host boundary. If unavailable, leave unresolved.
- Worker crash: mark or discover the job as unresolved, but do not release the hold.
- Host reboot: require a new boot-scoped reconciliation. Only a trusted host controller can attest that the old boot's containment no longer exists and that no external process can retain the source; if that cannot be established, fail closed.
- Controller crash during release: the evidence insert and hold transition must be one transaction. A retry with the same evidence ID is idempotent; conflicting evidence is rejected.
- Duplicate outbox delivery: job claim generation/token fences duplicate workers. A duplicate delivery cannot create another active containment owner for the same job generation.
- Ambiguous storage delete: keep the cleanup guard in `deleting`; never reopen admission based only on timeout.

## 6. Atomic upload-ingress transaction

The route should use this sequence:

1. Validate user authorization, workspace/project access, quota, content limits, and upload policy.
2. Resolve the storage profile and canonical namespace/object identity before publication.
3. Create the receiving upload lease under the established User -> Lease lock order, then stream to a bounded staging location and validate content. No parser sees bytes.
4. Publish the object using an idempotent provider operation. Record the exact provider outcome; an ambiguous outcome creates a durable cleanup/reconciliation intent rather than assuming success or failure.
5. Reacquire the user lock and revalidate authorization, account status, quota, and source identity.
6. In one PostgreSQL transaction:
   - create the attachment metadata;
   - finalize the upload lease with the attachment ID;
   - lock/create namespace then object guard;
   - create the extraction job in `pending_dispatch`, bound to the finalized lease, attachment, and object guard;
   - create the durable hold in `preparing`, bound to the exact job and same object guard;
   - create the dispatch outbox intent;
   - commit all records together.
7. After commit, admission finalizer reserves and activates the per-job containment boundary. Only after the hold is active and source identity revalidated may the worker materialize bytes.
8. Return the attachment in a pending-processing state. Do not block the HTTP upload request on extraction or indexing.
9. Worker performs extraction outside a DB connection checkout, using the ordinary read lease as an additional short-lived guard.
10. Persist extracted text/result and mark the extraction job succeeded in one transaction, but leave the durable hold active until containment proof is recorded.
11. Containment controller verifies the entire boundary is empty and releases the exact hold through the restricted release procedure.
12. Dispatch the indexing stage only after the extraction result transaction commits. Indexing must use the persisted extraction result and a separate idempotency/fencing contract.

### Transaction failure handling

- Failure before object publication: abort the receiving lease using its fenced cleanup path.
- Provider outcome unknown: persist reconciliation intent; do not delete blindly or report a definitive failure.
- Failure after object publication but before DB commit: durable unfinalized-upload cleanup intent must be committed before physical deletion; cleanup uses the same guard protocol.
- DB commit succeeds but HTTP response is lost: client retry must resolve the same idempotency key/attachment, not publish a duplicate object or create duplicate jobs.
- DB commit fails: no job/hold/outbox row may be visible; object cleanup is separately durable and fenced.
- No parser may start based on uncommitted rows or a best-effort in-memory callback.

## 7. Lock order and cleanup serialization

Use one global lock order across ingress, parser admission, object cleanup, prefix cleanup, account deletion, and recovery:

1. User row, when the operation is user-scoped and requires it.
2. Upload lease row.
3. Namespace guard row.
4. Object guard row.
5. Processing job row.
6. Durable parser hold row.

Any code path that cannot obey this order must be redesigned or use a carefully documented alternative that cannot deadlock with these paths.

For cleanup:
- object deletion locks namespace then object, checks blocking holds, writes the deleting generation/token, and commits before provider I/O;
- prefix deletion locks namespace, checks every object hold and any in-progress object cleanup, writes the namespace deleting fence, and commits before provider I/O;
- cleanup completion re-locks and verifies exact generation/token before marking deleted;
- a failed or ambiguous provider operation leaves the guard deleting for reconciliation.

For admission:
- lock namespace then object;
- reject namespace/object states other than active;
- insert hold in the same transaction as job/attachment/lease/outbox;
- commit before source materialization.

## 8. PostgreSQL integration test matrix

All race tests must use PostgreSQL, independent sessions/connections, barriers, and explicit assertions about persisted state. SQLite is not a substitute for row-lock, partial-index, or transaction-isolation behavior.

| Test | Interleaving | Required assertion |
|---|---|---|
| Admission vs object cleanup | Both lock same namespace/object in competing sessions | Exactly one wins; if admission commits first cleanup is blocked; if cleanup fence commits first admission is rejected |
| Admission vs prefix cleanup | Competing namespace lock | No parser hold can be admitted after prefix deletion fence |
| Ingress atomicity | Inject failure at each insert/flush/commit stage | No partial attachment/job/hold/outbox visibility |
| Lease/attachment identity | Attempt mismatched attachment ID or object key | Composite FK/trigger rejects mismatch |
| Job/hold identity | Missing, wrong-stage, duplicate, or mismatched job/guard | Database rejects invalid relationship |
| Account deletion during parser | Delete user/attachment while boundary active | Durable lease/job/hold/guard survive; cleanup blocked |
| Cancellation with live descendant | Cancel job while descendant retains source FD | Job fence rejects result; hold remains blocking until boundary empty |
| Direct child exits, descendant lives | Child exits while descendant remains | Controller refuses release |
| Controller restart | Kill controller with active containment | Hold remains unresolved until authoritative reconciliation |
| Host reboot | Reconcile boot ID change | No stale pre-reboot evidence can release a new generation |
| Stale worker | Old generation attempts heartbeat/complete/release | Every stale transition rejected |
| Duplicate outbox | Deliver same dispatch intent concurrently | One valid claim/containment owner for current generation |
| Retry | Fail attempt with uncertain process state | Retry cannot overlap old process boundary |
| Evidence forgery | Worker role attempts direct released_verified update or arbitrary evidence | Permission/trigger rejects it |
| Release idempotency | Same evidence submitted twice; then conflicting evidence | Same evidence is idempotent; conflicting evidence rejected |
| Cleanup provider ambiguity | Provider timeout after request | Guard remains deleting; no new parser admission |
| Prefix cleanup with object deletion | Competing object and prefix cleanup | No overlapping destructive ownership; exact fences preserved |

## 9. Migration and rollout sequence

Do not create or apply migrations until the complete Alembic graph has been reconciled.

1. Inventory every revision file and every `down_revision` reference on main, PR #767, and PR #811.
2. Confirm the current main head and branch heads from the actual repository state; do not infer from stale docs.
3. Build a merge revision only if the graph proves two independent heads that need reconciliation. The previously discussed 0093 merge revision is a proposal, not an approved migration.
4. Add schema changes for mandatory job/hold/source binding and authenticated release evidence in a new revision after graph reconciliation.
5. Test upgrade from an empty PostgreSQL database.
6. Test upgrade from a representative database at the current main revision.
7. Test migration idempotency expectations, constraints, indexes, and failure rollback.
8. Define downgrade policy. If durable records exist, destructive downgrade may be unsafe and should be explicitly blocked or documented.
9. Run all relevant PostgreSQL model/service/race tests.
10. Only then wire the route and worker on a new integration branch. Keep PR #767 unchanged.
11. Deploy migrations and runtime separately, with explicit operational approval and rollback/recovery plan. This design authorizes neither.

## 10. Rollout gates

The route and worker remain disabled until every gate passes:

- [ ] Job/hold/source identity enforced by database constraints and transactional validation.
- [ ] Hold lifecycle implemented with no time-based release.
- [ ] Authenticated, append-only containment evidence and restricted release procedure implemented.
- [ ] Full process-tree containment POC passes descendant-FD, crash, reboot, and stale-controller cases.
- [ ] Host platform proves required containment capability; unsupported hosts fail closed.
- [ ] Upload route commits attachment + lease + job + hold + outbox atomically.
- [ ] Cleanup and admission race tests pass on PostgreSQL.
- [ ] Account deletion, retry, cancellation, duplicate delivery, and provider ambiguity tests pass.
- [ ] Alembic graph and upgrade tests pass.
- [ ] Readiness/observability distinguish pending, active, unresolved, and verified-released holds without exposing tokens or secrets.
- [ ] Operational recovery and retention runbooks are reviewed.
- [ ] CI and security scans pass on the integration branch.

## 11. Explicit non-goals for this design pass

- No changes to PR #767 or PR #811.
- No automatic merge.
- No hosted database migration.
- No worker, broker, scheduler, cleanup process, or dispatcher activation.
- No Render/Supabase/Upstash configuration changes.
- No assumption that the current hosting platform supports cgroup delegation.
- No claim that tests were run; this is a source-derived design specification only.

## 12. Acceptance decision

The integration should be implemented on a new branch only after the schema and process-containment contracts are accepted and migration ancestry is reconciled. PR #767 and PR #811 remain open and Draft. Component-level CI success is necessary but not sufficient for merge or production activation.


## 13. Alembic ancestry verification — repository evidence update (2026-11-30)

This section corrects a potential naming trap: migration filenames are not the Alembic revision IDs. The graph must be built from the Python `revision` and `down_revision` declarations, never from filename prefixes.

### 13.1 Main branch migration tail

At main commit `cb3cd2a985c8569661e9ba084ccdb4c6c5f5c833`, the migration files in the storage/upload tail declare this chain:

```text
0082_file_index_fingerprints
  -> 0083_upload_leases
  -> 0084_upload_cleanup_intents
  -> 0085_storage_cleanup_outbox
  -> 0086_storage_cleanup_lease_token
  -> 0087_storage_profiles
  -> 0088_transactional_file_delete
  -> 0089_file_attachment_read_leases
  -> 0090_durable_file_read_leases
  -> 0091_posthog_analytics_consent
```

The path/revision mismatch is confirmed:
- `0087_file_attachment_read_leases.py` declares revision `0089_file_attachment_read_leases`, down_revision `0088_transactional_file_delete`.
- `0088_durable_file_read_leases.py` declares revision `0090_durable_file_read_leases`, down_revision `0089_file_attachment_read_leases`.
- Main's `0091_posthog_analytics_consent.py` revises `0090_durable_file_read_leases`.

The main branch recursive tree at the cited commit contains the above files and reports no additional migration files after `0091_posthog_analytics_consent` in the migration directory.

### 13.2 PR branch ancestry

Exact declarations read from the current reviewed PR heads:

- PR #767 `0091_upload_processing_jobs.py`: revision `0091_upload_processing_jobs`, down_revision `0090_durable_file_read_leases`.
- PR #767 `0092_storage_profile_identity_guard.py`: revision `0092_storage_profile_guard`, down_revision `0091_upload_processing_jobs`.
- PR #811 `0092_hierarchical_storage_resource_guards.py`: revision `0092_resource_guards`, down_revision `0091_posthog_analytics_consent`.

Thus the combined graph has two post-0090 branches:
- Consent branch: `0090 -> 0091_posthog_analytics_consent -> 0092_resource_guards`.
- Upload-processing branch: `0090 -> 0091_upload_processing_jobs -> 0092_storage_profile_guard`.

The two 0091 revisions have distinct revision IDs; the two 0092 revisions also have distinct revision IDs. Their similar numeric prefixes are not themselves a collision.

### 13.3 Merge-revision conclusion

A merge revision whose `down_revision` tuple contains both `0092_storage_profile_guard` and `0092_resource_guards` is structurally consistent with the declarations inspected and would reconcile the two branch heads. The earlier proposed revision ID `0093_merge_upload_jobs_and_resource_guards` remains a candidate name only.

This is a source-level graph conclusion, not an Alembic runtime validation. Before authoring the merge migration, still required:
- inventory every revision declaration and reference in the combined target tree, including any branch-specific files not represented in main;
- confirm there are no duplicate `revision` IDs and that every `down_revision` resolves exactly once;
- execute Alembic graph commands (`heads`, `history`, and `branches`) in a clean checkout containing both PR branches;
- upgrade a clean PostgreSQL database and a representative database at main's current revision;
- inspect generated SQL and validate constraints/indexes/triggers;
- define downgrade behavior and test it where safe.

No merge revision has been created, no Alembic command has been run, and no database has been migrated in this audit.


### 13.4 PR base drift

A live GitHub compare was also performed between PR #767's base SHA `f4008f89ce74fb51fd4d1d2c1330ca484b597534` and current main `cb3cd2a985c8569661e9ba084ccdb4c6c5f5c833`.

- Current main is 50 commits ahead of PR #767's base, with no commits behind.
- Those intervening commits include storage/file-read-lease work and the PostHog opt-in consent migration `0091_posthog_analytics_consent`.
- PR #811 is based directly on current main SHA `cb3cd2a985c8569661e9ba084ccdb4c6c5f5c833`.
- GitHub currently reports both PRs as mergeable/clean, but this does not mean PR #767 has been rebased onto current main or that its migration graph has been validated in the combined target tree.

**Integration requirement:** before implementation or merge, rebase/update PR #767 onto the intended current main (or build a fresh integration branch from current main) and re-run the complete backend test, migration graph, migration-upgrade, and security checks. Do not assume the old PR base's CI evidence covers the 50 intervening main commits. This audit did not update the PR branch.
