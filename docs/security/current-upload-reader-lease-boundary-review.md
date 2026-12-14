# Current upload and reader-lease boundary review

**Reviewed base:** `main` at `b3cc8b5a00fe8911cc95b1714a0dc659768ad6ea`  
**Snapshot qualification:** This is a historical static source snapshot of that exact `main` commit, not a re-review of the newer PR base `ca6f33ff8ad4aeb54db576366055d2f9171858fc`. Treat route/reader details below as findings at the reviewed SHA only; re-check the source before relying on them as current-main behavior.  
**Review type:** static source review only; no runtime or CI claim.  
**Scope:** record the current upload/parser boundary without modifying protected file routes or tests.

## 1. Current upload path observed on main

The current `ai-backend/app/routers/files.py` upload route:

- imports `extract_text` directly from `app.services.file_text_extractor`;
- receives and stores the upload in the request path;
- locks the user row after storage I/O and retains that lock while extraction and finalization proceed;
- calls synchronous `extract_text(destination, sniffed)` at approximately line 515;
- constructs and flushes `FileAttachment` after extraction (approximately lines 578–595);
- commits the attachment before the later embedding/indexing I/O (approximately lines 599–610).

The route currently imports reader-lease helpers, but those are used for reading existing attachments, not as a durable parser-process containment contract for this upload extraction call. The current route does not import or invoke a durable parser-hold admission/verifier API.

This means the present upload parser remains request-path synchronous work. A coroutine/request timeout alone cannot establish that a synchronous parser or any subprocess it starts has stopped. The separate upload execution design document already records this boundary and the lack of a proven whole-operation hard stop.

## 2. What the existing reader lease actually protects

`ai-backend/app/services/file_read_leases.py` implements a distinct storage-reader protocol:

- `acquire_file_read_lease` locks the owner row, revalidates the attachment, rejects non-`available` attachments, and inserts a bounded lease;
- `leased_materialize_file` commits the lease before object-storage materialization and releases it when the context exits;
- `stream_file_with_lease` renews a stream lease while bytes are being delivered and closes the stream if renewal fails;
- if the heartbeat thread cannot stop promptly, the lease is intentionally left to expire rather than being released while renewal may still be in flight.

This is valuable protection against physical deletion racing an ordinary attachment reader. It is not equivalent to a parser hold: it does not establish process-tree membership, source-open ordering inside a containment boundary, or kernel-confirmed termination of descendants.

## 3. Cleanup coordination observed

The `delete_file` cleanup operation in `ai-backend/app/tasks.py` checks `has_active_file_read_leases(file_attachment_id)` and defers cleanup when an active reader exists. The attachment's `deletion_status` is constrained to `available` or `deletion_pending`; reader admission rejects anything other than `available`.

The upload route's user-row lock and the reader lease's owner/attachment lock ordering are relevant concurrency protections, but neither is a substitute for parser containment. The current cleanup guard is scoped to reader leases and must not be reinterpreted as evidence that a parser process tree has exited.

## 4. Required design separation

Keep these mechanisms separate in any future implementation:

| Mechanism | Protects | Does not prove |
|---|---|---|
| Upload ingress lease / fencing generation | Ownership of an in-flight upload request or worker claim | Parser descendants have stopped |
| Attachment reader lease | Prevents storage cleanup while a registered reader is active | Whole-process-tree containment |
| Durable parser hold | Retains source while parser execution may still access it | Safe release until trusted evidence is verified |
| cgroup-v2 containment proof | Kernel-observed placement and termination within a delegated subtree | Hosted-platform equivalence without platform-specific proof |
| Cleanup outbox lease | Fences competing cleanup workers | Permission to delete an unresolved parser source |

Do not overload `FileAttachmentReadLease` to represent parser containment. Its current expiry and renewal semantics are intentionally designed for readers and are not a release-grade parser verifier.

## 5. Protected scope and next implementation boundary

- Do not modify `ai-backend/app/routers/files.py` or `ai-backend/tests/test_files.py` under the existing security-remediation boundary.
- Do not wire a worker, dispatcher, scheduler, reconciler, or cleanup execution path as part of this review.
- The next implementation proposal should define a separate durable parser-hold model and verifier service, then prove the Linux containment contract independently before any parser worker can access source bytes.
- Preserve the existing reader-lease behavior and add regression coverage around it only in an independently scoped change with exact-head CI.

## 6. Review conclusion

The current code has a meaningful reader-lease and cleanup-deferral mechanism, but it does not yet establish the stronger invariant required for hostile or resource-intensive parser execution: **the source remains retained until an independent verifier proves that every parser descendant has ceased access**.

This is a static review conclusion, not a claim that a new parser worker or durable parser-hold lifecycle is implemented. No runtime, database, storage, or production configuration was changed.
