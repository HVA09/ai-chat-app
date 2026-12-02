# Parser containment decision — runtime activation remains blocked

Status: engineering decision; no runtime or deployment change.

## Evidence reviewed

The existing isolated parser implementation (from the inactive upload-processing proposal) uses:

- Python multiprocessing with the `spawn` start method;
- Linux `PR_SET_PDEATHSIG(SIGKILL)` in the direct parser child;
- a parent-PID check to close the setup race;
- bounded join/terminate/kill and direct-child exit-code verification;
- `daemon=True` on the Python multiprocessing child.

These are useful safeguards, but they do not prove process-tree containment.

## What the current mechanism proves — and does not prove

It can establish that the direct multiprocessing child has exited and been reaped in the normal supervisor path. Parent-death signaling also targets that direct child.

It does **not** establish that every process capable of reading the materialized path has exited. In particular:

1. `PR_SET_PDEATHSIG` is a signal configured for one process; it is not inherited as a process-tree kill contract for arbitrary descendants.
2. Python's multiprocessing daemon flag prevents that process from creating children through Python's multiprocessing API; it is not an OS sandbox and does not prohibit arbitrary subprocess/fork mechanisms.
3. A direct child's exit code, a missing PID, a stale job, or an expired worker lease is not evidence that an escaped descendant cannot still read the source.
4. A process-group kill alone is not a sufficient proof unless process creation is constrained to that group and the group identity/lifecycle is protected against reuse and escape.

## Decision

Do not implement automatic durable-hold release using the current direct-child supervisor as its proof source.

Before parser execution can be enabled behind a durable hold, select and validate one enforceable containment boundary. Preferred candidate for Linux deployments:

- a dedicated per-job cgroup v2 (or equivalent isolated per-job container boundary);
- verify that the runtime has the required delegation/permissions before accepting work;
- place the parser and all permitted descendants in that boundary before exposing the source;
- prohibit migration/escape from the boundary;
- on completion/recovery, terminate the boundary and verify its process population is empty using the kernel's cgroup state, not PID enumeration alone;
- bind the evidence to host instance identity, boot identity, and the unique cgroup/job identity;
- if the host restarts, the cgroup identity is missing, permissions are unavailable, or emptiness cannot be proven, retain the durable hold and require audited manual recovery.

This candidate is not assumed to be available on Render or any current hosting plan. It requires a disposable-environment capability test and an independent security review. Do not infer cgroup delegation from the fact that the application runs on Linux.

## Required validation before implementation

1. Inspect the actual deployment/container runtime contract and determine whether cgroup v2 delegation or a dedicated per-job container is available.
2. Build a disposable Linux proof-of-concept that starts a parser plus a deliberate descendant which holds the source open.
3. Kill the supervisor and separately kill the parser; verify the containment controller terminates all descendants and reports an empty boundary.
4. Exercise PID reuse, host reboot, controller crash, permission loss, and cgroup deletion/recreation scenarios.
5. Persist recovery evidence and prove that uncertain states remain protected across attachment/account deletion.
6. Integrate the verified containment identity with durable holds and both cleanup paths, with a shared serialization/fencing protocol.
7. Run fault-injection tests and independent security review before any runtime activation.

## Explicitly not authorized or performed

- No assumption that current Render infrastructure exposes cgroup delegation.
- No changes to Render, Supabase, Upstash, secrets, environment variables, or production.
- No hosted migrations, deployment, parser execution, worker/dispatcher/scheduler/reconciler activation, or cleanup runtime activation.
- No edits to the original PR #767 branch.
