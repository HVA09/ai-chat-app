# Storage Binding and Provenance Contract

**Status:** Owner-approved design; implementation and validation in progress  
**Scope:** G2-B only, on `fix/g2b-project-attachment-reader-acl-20261223`  
**Decision date:** 2026-12-27

## 1. Purpose

Prevent object operations from silently targeting whichever storage backend happens to be configured at execution time. Every persisted object and every durable cleanup instruction must identify the exact backend configuration that owns the object. Missing or ambiguous provenance is unresolved, never inferred from current settings.

## 2. Existing foundation

The application already has `storage_profiles` and `StorageProfile`. Reuse this table as the immutable storage-binding registry rather than introducing a duplicate table. The current profile digest covers provider, bucket/endpoint/region or local root, but its credential reference is currently a constant environment-variable label. That is not sufficient to distinguish credential rotations.

A storage binding is therefore the existing `StorageProfile` row extended with an explicit, non-secret credential-version reference. The profile ID is a deterministic digest of the complete immutable identity, including this version reference. Do not store access keys, secret keys, tokens, or credential material in the database.

## 3. Binding identity

Required identity fields:

- provider: `local` or `s3`;
- S3 bucket, normalized endpoint, and region, or the exact local root path;
- non-secret credential version reference for S3 (for example, an operator-managed opaque version label; never the credential itself);
- creation timestamp.

A missing S3 credential-version reference must fail closed for new S3 writes. Credential rotation creates a new binding ID; existing objects remain associated with the old binding. The application must not rewrite historical provenance during rotation.

## 4. Operation contract

1. Resolve and persist the binding before the first external storage read/write.
2. Pass the captured binding ID explicitly through the complete operation, including upload, preview publication, registration, rollback/compensation, and cleanup enqueue.
3. Never resolve a second "current" binding after external I/O to label an object that was already written.
4. Before destructive cleanup, compare the queued binding ID with the exact backend binding the worker can safely address. A mismatch defers the operation; it must not call the storage delete API.
5. A null/unknown binding is `unresolved`; it is not a wildcard and must not be interpreted as the active binding.
6. Keep database transactions short. Do not hold DB locks during object-store I/O. Revalidate mutable authorization and source state after provider I/O before committing derived records.

## 5. Account-prefix cleanup

Account deletion must enqueue a cleanup instruction with the captured binding ID. The worker may delete the account prefix only when the binding is present and exactly matches the backend configuration it is authorized to operate against. Historical outbox rows with no binding are migrated to an explicit `unresolved` state and excluded from automatic retries. They require a documented reconciliation process with verified inventory; no current-root fallback is permitted.

The outbox state machine therefore includes `unresolved` in addition to `pending`, `running`, `completed`, and `failed`. Only `pending` and expired `running` rows are claimable by workers.

## 6. Preview publication

Capture the binding before the first artifact object is written. Carry the same ID in the publication result and persist it in `project_preview_artifacts.storage_profile_id`. Cleanup intents for every manifest object inherit that ID. If publication partially fails, compensation uses the captured binding; if that binding is no longer addressable, leave the cleanup unresolved rather than targeting another backend.

## 7. Migration and compatibility

- Add a nullable, non-secret credential-version reference to `storage_profiles`.
- Extend the storage cleanup outbox state constraint to include `unresolved`.
- Move legacy `delete_user_prefix` cleanup rows with null provenance to `unresolved`; do not backfill them from current configuration.
- Existing file and preview rows with null provenance remain unresolved for cleanup and are not auto-assigned.
- Downgrade must refuse while rows depend on the new unresolved state or credential-version provenance would be lost.
- No production migration is authorized by this document.

## 8. Required tests and release gates

- Stable binding identity for unchanged configuration; different ID for credential-version rotation.
- Missing S3 credential-version reference rejects new writes before storage I/O.
- Account-prefix cleanup with matching binding reaches storage; mismatch and null binding never call storage.
- Legacy cleanup rows remain unresolved and are never claimed.
- Preview publication captures the binding before first write and registration persists the captured ID even if the active configuration changes afterward.
- Partial preview publication compensation uses only the captured binding.
- Deterministic independent-session PostgreSQL tests for competing account cleanup, profile rotation, and preview registration/cleanup races.
- Run compile, Ruff, focused pytest, Alembic graph/upgrade/downgrade checks, and PostgreSQL race tests on the exact final commit.
- No merge until all required evidence and GitHub branch protections pass.

## 9. Explicit exclusions

No production migration, deployment, release activation, secret provisioning, credential rotation, customer-data access, paid CI runner, or changes to PR #832 / TPM-HSM-KMS scope.
