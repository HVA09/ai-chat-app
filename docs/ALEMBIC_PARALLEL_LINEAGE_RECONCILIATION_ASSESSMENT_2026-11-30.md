# Alembic Parallel-Lineage Reconciliation Assessment

Date: 2026-11-30  
Status: read-only source assessment; proposed graph only  
Repository: `HVA09/ai-chat-app`

## Verified revision graph

The main branch contains:

```text
0089_file_attachment_read_leases
  -> 0090_durable_file_read_leases
     -> 0091_posthog_analytics_consent
```

PR #767 head `54c5ad9d019216ee0e793ca8dcd871c73f259018` contains:

```text
0089_file_attachment_read_leases
  -> 0090_durable_file_read_leases
     -> 0091_upload_processing_jobs
        -> 0092_storage_profile_guard
```

PR #811 head `f2e3d30c7ab1df350c971dd65f4df57172fe3579` contains:

```text
0089_file_attachment_read_leases
  -> 0090_durable_file_read_leases
     -> 0091_posthog_analytics_consent
        -> 0092_resource_guards
```

The file prefixes are not the revision IDs. For example, `0088_durable_file_read_leases.py` declares revision `0090_durable_file_read_leases`; all graph work must use declared `revision` and `down_revision` values.

## Verified migration bodies

### PR #767

- `0091_upload_processing_jobs` creates `upload_processing_jobs`, with a restrictive FK to `upload_leases.id`, stage/revision uniqueness, status and generation constraints, and dispatch indexes.
- `0092_storage_profile_guard` adds a PostgreSQL trigger/function preventing mutation of storage profile identity columns.

### Main / PR #811

- `0091_posthog_analytics_consent` adds user consent and consent-updated timestamp columns.
- `0092_resource_guards` creates `storage_resource_guards` and `durable_parser_holds`, with a restrictive FK from holds to guards and a restrictive FK from guards to storage profiles.

No direct dependency between the two 0092 revisions is declared. The inspected migration bodies do not create the same table or function names. The resource-guards migration requires the existing `storage_profiles` table, which is created earlier in the common 0087 lineage.

## Proposed merge revision

If PR #767's two revisions and PR #811's two revisions are both retained, the graph needs a merge revision with both heads as parents:

```python
revision = "0093_merge_upload_jobs_and_resource_guards"
down_revision = (
    "0092_storage_profile_guard",
    "0092_resource_guards",
)
```

This is a graph proposal only. It has not been created or tested. The exact revision identifier and migration file name must be checked against repository conventions and all references before implementation.

## Important limitations and risks

1. This source inspection does not prove the entire migration graph is free of hidden references, duplicate object names, or environment-specific assumptions.
2. The migration bodies were reviewed, but no Alembic graph command, SQL generation, PostgreSQL upgrade, downgrade, or clean-install test was executed.
3. PR #767's migration is based on its own 0091 jobs revision; PR #811's resource guard migration is based on the PostHog 0091 revision. A branch merge without a merge revision would leave parallel heads.
4. The merge revision should be a no-op graph join only; do not combine or rewrite the existing migration bodies unless a separate schema conflict is found.
5. Downgrade behavior needs an explicit policy. A merge revision downgrade does not itself remove either branch's schema; downgrade ordering across both parent branches must be reviewed carefully.
6. Before a migration is applied anywhere persistent, compare the live database's `alembic_version` state with the intended graph and rehearse on disposable PostgreSQL databases.

## Required validation before implementation or hosted use

- Enumerate every migration's declared `revision`, `down_revision`, `branch_labels`, and `depends_on` on the exact integration tree.
- Search all migration code and model metadata for references to both branch-specific schemas and constraints.
- Run `alembic heads` and `alembic history --verbose`; expected single head only after the merge revision is added.
- Generate offline SQL for the complete upgrade path and inspect it.
- Upgrade a fresh disposable PostgreSQL database from base to the merged head.
- Upgrade a disposable copy of the actual current schema/version baseline to the merged head.
- Verify PostgreSQL triggers, partial unique indexes, foreign keys, RLS, and transaction semantics.
- Test downgrade only if downgrade is an explicitly supported operational path; otherwise document forward-only recovery.
- Run the full backend migration and integration test suite.
- Do not run migrations against Render, Supabase, or any persistent environment as part of this audit.

## Current decision

The source-level evidence supports a conventional two-parent Alembic merge revision after both 0092 heads. It does not yet authorize creating or applying that revision. Continue on an isolated integration branch only after full graph/reference validation, and keep PR #767 unchanged.
