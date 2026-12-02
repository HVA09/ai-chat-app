# PR #767 + PR #811 integration status — 2026-11-30

## Scope and safety

This is an isolated integration candidate for `HVA09/ai-chat-app`. It does not change main, does not modify the source branches of PR #767 or PR #811, and does not authorize hosted migrations, deployment, worker activation, or production cleanup execution.

Excluded from this work: Lumen/education and ERP.

## Integration branch

- Branch: `integration/upload-durable-hold-20261130`
- Current source main: `cb3cd2a985c8569661e9ba084ccdb4c6c5f5c833`
- PR #767 head: `54c5ad9d019216ee0e793ca8dcd871c73f259018`
- PR #767 GitHub-generated synthetic merge: `c25c3aa1a0549e36164340d9f28647b0287653d6`
- PR #811 head: `f2e3d30c7ab1df350c971dd65f4df57172fe3579`
- PR #811 GitHub-generated synthetic merge on top of #767 integration: `e0955bc99590384afe591892d6f050af910e1792`
- The branch now contains both synthetic merge results and a graph-only Alembic merge revision.

A temporary draft PR #812 was opened from PR #811's head to the isolated integration branch so GitHub could calculate the merge result. GitHub reported the combination mergeable; its synthetic merge commit was applied to the integration branch. PR #812 was then closed unmerged because its merge result is now the branch head. Neither original PR was changed.

## Alembic graph result

The combined migration tree contains 97 Python migration files. Source-level inspection of each file's `revision` and `down_revision` declarations found these upload/storage heads:

```text
0090_durable_file_read_leases
  ├─ 0091_posthog_analytics_consent
  │    └─ 0092_resource_guards
  └─ 0091_upload_processing_jobs
       └─ 0092_storage_profile_guard

0093_merge_upload_heads
  parents:
    - 0092_storage_profile_guard
    - 0092_resource_guards
```

The migration filenames do not always match their declared revision IDs. For example, `0087_file_attachment_read_leases.py` declares `0089_file_attachment_read_leases`, and `0088_durable_file_read_leases.py` declares `0090_durable_file_read_leases`.

Added on this isolated branch:
- `ai-backend/migrations/versions/0093_merge_upload_heads.py`
- Revision ID: `0093_merge_upload_heads`
- Parent revisions: `0092_storage_profile_guard`, `0092_resource_guards`
- It is a graph-only merge revision; it performs no schema operations.

The static declaration scan found no duplicate revision IDs and no unresolved parent references in the inspected 97-file tree. This is not an Alembic runtime validation.

## Remaining blockers — do not merge

1. The upload route still performs synchronous extraction; atomic asynchronous ingress has not yet committed the attachment, finalized lease, extraction job, durable hold, and dispatch intent before parser materialization.
2. The worker is not integrated with durable parser-hold acquisition for the complete parser lifetime. Keep it inactive.
3. Hold activation, recovery, and verified-release lifecycle APIs remain incomplete. Release must depend on trusted containment evidence, not caller-supplied strings.
4. The hold now has a nullable foreign-key relationship to `upload_processing_jobs.id`; the service also requires an existing job, a valid processing claim (generation and owner token), extract stage, committed lease, and matching attachment/user/storage identity. This supersedes the earlier statement that `processing_job_id` is merely a free-form string. However, a complete relational binding across job, lease, attachment, profile, namespace/object identity, and fencing generation is not yet established by database constraints.
5. Full descendant process-tree containment is not proven. Direct-child exit, parent-death signal, daemon mode, timeout, PID disappearance, or expired heartbeat are not sufficient proof.
6. PostgreSQL concurrency/race acceptance for ingress versus object/prefix cleanup and verified-only hold release remains outstanding.

## Required gates

- Complete the hold state machine and trusted verified-release contract.
- Implement atomic asynchronous ingress without exposing parser bytes before durable admission is committed.
- Bind the exact job/lease/attachment/storage identity and fencing generation; add PostgreSQL constraint and independent-session race tests.
- Prove process-tree containment in a disposable Linux cgroup-v2 or equivalent environment; fail closed if unavailable.
- Keep worker, broker, dispatcher, scheduler, reconciler, and cleanup runtime inactive until independently reviewed.
- Require all CI workflows on the exact candidate HEAD and an independent review before changing the PR from Draft.

No hosted migration, deployment, worker activation, or production cleanup runtime is authorized.

## CI validation addendum — 2026-12-01

- Earlier CI validation at commit `f89ae5f8ee23d7a12a64fa7c36599391aa6fea3b` passed backend, frontend, SDK, preview-builder, production-compose, Playwright E2E, and CodeQL.
- A subsequent validation on the current PR #813 HEAD `e0377508b5affe75ae0cc2a098394ec49cd708c1` completed successfully: CI run `46623089507`, Playwright E2E run `46623090984`, and CodeQL run `46623089868` all concluded `success`.
- Backend validation on the current HEAD included dependency audit, compileall, Alembic upgrade/schema checks, migration downgrade/re-upgrade checks, and backend tests.
- These successful workflows do not close the route-level async-ingress, durable-hold lifecycle, process-tree containment, or remaining relational-identity gates.
- PR #813 remains Draft and is not accepted for merge.

## Correction addendum — current source review

The earlier blocker wording about a nullable/free-form job identifier was stale. The current source adds a nullable FK from `durable_parser_holds.processing_job_id` to `upload_processing_jobs.id`, and the service validates the persisted job claim and matching committed lease/attachment/storage identity before acquiring guards. This is a meaningful improvement, but it does not prove the complete database-enforced identity graph or the missing lifecycle/containment guarantees. This correction supersedes the outdated wording above and in earlier status notes.
