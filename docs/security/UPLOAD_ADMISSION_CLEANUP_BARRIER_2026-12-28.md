# Upload Admission and Account Cleanup Barrier

Date: 2026-12-28  
Scope: AI Chat App G2-B follow-up  
Status: implementation on the existing G2-B branch; unvalidated; not a production rollout instruction.

## Purpose

Prevent account-prefix storage cleanup from racing with a request upload whose provider write is still in flight. Reuse the existing `UploadLease` and `UploadCleanupIntent` records; do not create a parallel upload-operation model.

## Admission and lock protocol

1. The request stages and validates bytes locally. No provider object has been written yet.
2. Immediately before provider I/O, the request acquires the same User-row lock used by account deletion.
3. While holding that lock, it inserts an `UploadLease` in `receiving`, with:
   - immutable object key,
   - non-FK `account_user_id` retained after user deletion,
   - exact `storage_profile_id` provenance,
   - generation and owner-token hash.
4. The lease transaction is committed and the DB connection released before provider I/O begins.
5. The upload later reacquires the User-row lock and finalizes the attachment and lease to `committed` in the same transaction.

This yields two serialized outcomes: either upload admission commits first and account cleanup sees the active lease, or account deletion commits first and the upload cannot create an admission lease or write a provider object.

## State transitions

| State | Meaning | Prefix cleanup |
|---|---|---|
| `receiving` | Provider write admitted/in progress | Block |
| `queued` / `processing` | Existing durable upload worker states | Block |
| `cleanup_pending` | Object may exist; compensation is not proven complete | Block |
| `committed` | Attachment owns the immutable object key | No upload barrier; normal account cleanup owns it |
| `cleaned` | Exact unfinalized object delete succeeded | No upload barrier |

Lease expiry is not a completion signal and does not release the barrier.

## Compensation and recovery

- A failed provider write or failed finalization moves the matching lease to `cleanup_pending` and records an `UploadCleanupIntent` with lease ID, generation, object key, and storage profile.
- The request attempts immediate deletion using the captured StorageBinding.
- If immediate deletion fails, a Storage Cleanup Outbox row is persisted with the captured binding's relative fallback path and exact storage profile. The existing outbox worker retries with its existing bounded backoff and claim-token state fencing.
- Only successful physical deletion transitions the matching lease to `cleaned` and the corresponding upload cleanup intent to `completed`.
- Unknown/mismatched storage provenance remains blocked/unresolved. Prefix cleanup must not infer a backend from current configuration.

## Account deletion

Account deletion retains the User-row serialization lock, gathers storage profiles from both committed attachments and upload admissions, and enqueues per-profile prefix cleanup. The cleanup worker checks active reader leases and upload leases by the retained `account_user_id` before deleting the prefix.

Migration `0096_upload_admission_barrier` backfills account identity from the user FK and, for legacy user-prefixed keys, from the immutable `users/{id}/...` object-key prefix. It does not infer missing storage-profile provenance. Downgrade refuses to discard ownership/barrier evidence.

## Operational boundary

- The existing `STORAGE_CLEANUP_OUTBOX_ENABLED=true` setting controls periodic polling. Immediate dispatch remains best-effort; durable rows remain pending if no worker is available.
- Enabling the periodic worker in production is an operator rollout decision and is not performed by this code change.
- Do not apply migration 0096 to production, deploy, or enable the worker until exact-head compile/Ruff/pytest, Alembic upgrade and guarded downgrade on disposable PostgreSQL, and independent-session provider-barrier races pass.
- Required race tests: admission wins then deletion waits; deletion wins before admission and provider I/O is rejected; prefix cleanup is attempted while a lease is `receiving`; failed compensation remains blocked until outbox deletion succeeds.
