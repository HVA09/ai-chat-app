# Cleanup fencing audit: durable parser holds

Status: read-only source audit against the reconstruction branch. This document records verified implementation gaps; it does not activate processing or change cleanup behavior.

## Verified repository state

The branch is based on main after PostHog consent migration `0091_posthog_analytics_consent`, which declares `down_revision = "0090_durable_file_read_leases"`.

The migration history has two earlier branches that converge before the current head:

- upload cleanup intent branch: `0084_upload_cleanup_intents` -> `0085_storage_cleanup_outbox` -> `0086_storage_cleanup_lease_token` -> `0087_storage_profiles` -> `0088_transactional_file_delete` -> `0089_file_attachment_read_leases` -> `0090_durable_file_read_leases` -> `0091_posthog_analytics_consent`.
- The revision identifiers are not the same as several migration filenames (for example, file `0088_durable_file_read_leases.py` declares revision `0090_durable_file_read_leases`). New migrations must follow revision IDs, not filename numbering.

## Verified cleanup behavior

The current `_perform_storage_cleanup()` in `ai-backend/app/tasks.py` checks:

- user-prefix cleanup: `has_active_user_read_leases(user_id)`;
- individual file cleanup: `has_active_file_read_leases(file_attachment_id)`, but only when an attachment ID is present.

It then calls object-storage deletion and local filesystem deletion. There is no durable parser-hold lookup in either path.

The read-lease lookup and physical delete are separate operations. A read-lease check alone does not serialize cleanup against a new parser hold or prove that a parser descendant has stopped.

The outbox worker claims rows using a 15-minute lease and fences later status writes with `lease_token`. That token protects outbox bookkeeping from stale workers; it does not fence the external object deletion itself.

## Important existing assets and limitations

- `StorageCleanupOutbox` has no cascading FK to users or attachments, which preserves cleanup instructions after metadata deletion.
- `UploadCleanupIntent` is for failed uploads that never gained a committed attachment. It is not a parser execution hold.
- `FileAttachmentReadLease` intentionally has no attachment FK after revision `0090`, but it expires and is pruned. It cannot represent an indefinite uncertain-parser state.
- The storage profile identity is persisted on attachments/outbox rows. A durable parser hold must copy the immutable storage identity needed to identify the exact object after attachment metadata disappears.

## Required synchronization protocol before implementation

A durable hold and physical deletion need one shared, database-enforced resource serialization mechanism. A check-then-delete sequence is not sufficient.

The protocol must ensure:

1. Parser admission obtains the per-object serialization guard and commits an active durable hold before the source is materialized or exposed to a parser.
2. Cleanup obtains the same guard before authorizing physical deletion.
3. Cleanup and parser admission cannot both win for the same immutable object identity.
4. Cleanup cannot release the guard between its hold check and the actual destructive storage operation.
5. A crash or ambiguous storage result cannot be interpreted as successful deletion or safe parser termination.
6. Hold release is generation-fenced and requires trusted containment evidence or audited manual recovery.
7. Prefix cleanup checks all active holds for the user's immutable storage namespace, including holds whose user/attachment metadata was deleted.
8. If the database guard, hold store, or containment proof is unavailable, parser admission and destructive cleanup both fail closed.

A transaction-scoped PostgreSQL advisory lock held across the external delete is one possible serialization design, but it must be reviewed for connection-pool occupancy, lock-key construction/collision handling, transaction timeouts, and crash behavior before adoption. An explicit resource-guard table with state transitions is another candidate. Do not mix the two approaches without a single documented lock order.

## Why no model/migration was added in this step

Adding a table without first fixing the shared admission-versus-delete serialization contract would create a durable record that cleanup could still race past. That would look like progress while leaving the critical safety property false.

## Next implementation gates

- Select and review the shared per-object and prefix-level serialization protocol.
- Define canonical immutable resource identity across local and S3 storage profiles.
- Add the durable hold model and migration at the next revision after `0091_durable` chain head (verify the actual revision graph first).
- Integrate hold admission before parser source access.
- Integrate both cleanup paths with the same guard.
- Add PostgreSQL multi-session race tests, cascade-survival tests, hold-store outage tests, and stale-generation tests.
- Keep parser dispatch/runtime activation disabled until Linux process-tree containment is independently demonstrated on the actual target host class.

No hosted migration, worker activation, storage deletion, deployment, or merge was performed.
