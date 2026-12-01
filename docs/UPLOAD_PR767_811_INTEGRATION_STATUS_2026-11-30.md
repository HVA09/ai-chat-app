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

## Important remaining blockers — do not merge

1. The upload route still performs synchronous extraction; no atomic ingress transaction yet creates attachment + finalized lease + extraction job + durable parser hold + dispatch intent before parser bytes are exposed.
2. PR #767's worker still relies on a short-lived read lease, not a durable parser hold.
3. PR #811's hold lifecycle is incomplete: acquisition exists, but activation/recovery/verified-release APIs and authenticated containment proof are not implemented.
4. `processing_job_id` on the durable hold remains an optional free-form string; it is not constrained to the exact persisted job, lease, attachment, profile, namespace, object identity, and generation.
5. The parser supervisor verifies a direct child, not the full descendant process tree. Parent-death signal and multiprocessing daemon mode do not establish a durable containment boundary.
6. The combined PR branch has not yet had CI, PostgreSQL migration-upgrade tests, or route-level race tests run on this integration head.

## Next required gates

- Run the full CI suite on this integration branch and resolve failures without weakening assertions.
- Run Alembic `heads`, `history`, and `branches` in a clean checkout of this branch.
- Upgrade both a clean PostgreSQL database and a representative database at the current main revision.
- Add PostgreSQL concurrency tests for ingress-vs-object/prefix cleanup, hold survival after ordinary read-lease release, cancellation/account deletion with descendants retaining file descriptors, and verified-only hold release.
- Implement route-level atomic asynchronous ingress and bind hold identity to the exact job/lease/attachment/storage identity.
- Prove process-tree containment using a disposable Linux cgroup-v2 or equivalent boundary; fail closed when the hosting environment cannot provide it.
- Only after all gates pass should this branch be considered for a ready-for-review PR to main.

No Alembic runtime command or database migration was run as part of this source-level integration.


## CI validation addendum — 2026-12-01

- PR #813 head `f89ae5f8ee23d7a12a64fa7c36599391aa6fea3b` was validated by workflow run `46490487391`.
- Backend, frontend, SDK tests, preview-builder, production-compose, Playwright E2E, and CodeQL all completed successfully.
- Backend validation included dependency audit, compileall, Alembic upgrade to head, ORM/PostgreSQL metadata consistency, downgrade to the shared ancestor `0090_durable_file_read_leases` and re-upgrade to head, and backend tests.
- A previous attempt exposed a migration revision identifier longer than PostgreSQL's `alembic_version.version_num` limit; it was shortened to `0093_merge_upload_heads`. A subsequent CI run exposed ambiguous `alembic downgrade -1` at a two-parent merge revision; CI now explicitly downgrades to the shared ancestor and upgrades to head.
- This CI evidence is specific to the tested commit and CI environment. It does not close route-level async-ingress, durable-hold lifecycle, process-tree containment, cleanup race, or source identity binding gates.
- PR #813 remains Draft and is not accepted for merge. No hosted migration, deployment, worker activation, or cleanup runtime was enabled.
