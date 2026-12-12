# Review: cgroup-v2 disposable containment probe

Status: static review plus two successful, bounded GitHub-hosted Ubuntu 24.04 executions of the separate private-lab PoC. The second run adds a non-root parent-control write-denial check. Results remain basic PoC evidence only, not release-grade proof.

Reviewed sources:
- Private lab: `HVA09/ai-chat-app-containment-lab`
- `scripts/probe_cgroup_v2_containment.py`
- `.github/workflows/cgroup-v2-containment-poc.yml`

## What the current probe establishes when it passes

- Locates the unified cgroup v2 mount and the current process cgroup using procfs.
- Creates one uniquely named child cgroup directly beneath its own current cgroup and checks for `cgroup.kill`.
- Starts a supervisor, moves it into the child cgroup, and verifies membership.
- Drops the worker to the original non-root runner UID/GID, then verifies that write-only opens of the parent cgroup's `cgroup.procs`, `cgroup.subtree_control`, and `cgroup.kill` are denied. The test does not write to those controls.
- Starts a helper and descendant, verifies all three process memberships in the child cgroup, and only then allows the helper to open a disposable fixture and create a source-open marker.
- Abruptly SIGKILLs the supervisor. A separate observer process, verified to remain in the original parent cgroup, writes `cgroup.kill` to the unique child and waits for kernel `cgroup.events` to report `populated=0`.
- Confirms no remaining PIDs and removes only the now-empty unique child cgroup.

A pass is limited to these operations on the exact disposable host, kernel, boot, and permissions tested. The parent-control test is a narrow DAC check: it does not prove comprehensive escape resistance, capability isolation, or that every possible cgroup migration/delegation path is blocked.

## Recorded execution — initial basic sequence — 2026-12-04

- Workflow run: [47301372651](https://github.com/HVA09/ai-chat-app-containment-lab/actions/runs/47301372651)
- Run head SHA: `b9f6257b4d67e1e660ac77297f4cc87646ff10d0`
- Runner: ephemeral GitHub-hosted `ubuntu-24.04`, Ubuntu 24.04.5, kernel `7.0.0-1020-azure`; probe ran as EUID 0.
- Result: `PASS_BASIC_DESCENDANT_KILL_ONLY`.
- Evidence artifact: [JSON evidence](https://github.com/HVA09/ai-chat-app-containment-lab/actions/runs/47301372651/artifacts/15823613414); SHA-256 ZIP digest `96d7f13efb6652012266172d573e990fc7c841617a00f64a2b3d4963407ffe4f`.

## Recorded execution — parent-control negative path — 2026-12-04

- Workflow run: [47302510433](https://github.com/HVA09/ai-chat-app-containment-lab/actions/runs/47302510433)
- Exact lab head SHA: `db9a58bd92aef725444d07e7a95c6b074268ac7e`
- Job conclusion: `success`; workflow conclusion: `success`.
- Result emitted by the probe: `PASS_BASIC_DESCENDANT_KILL_AND_PARENT_CONTROL_WRITE_DENIAL`.
- The worker dropped from root to the original non-root runner UID/GID. Write-only opens of all three tested parent controls were denied before helper startup and before fixture access.
- The supervisor/helper/descendant were verified in the unique child cgroup before the helper opened the fixture and created the marker.
- After abrupt supervisor SIGKILL, the separate observer remained in the original parent cgroup, killed the child subtree, and observed `populated=0` with no remaining PIDs. The empty child was removed.
- Evidence artifact: [JSON evidence](https://github.com/HVA09/ai-chat-app-containment-lab/actions/runs/47302510433/artifacts/15825535516); SHA-256 ZIP digest `a99b48aad137dd5ebb4ccb643d238f8a1a71cc014aacdaf4231bfeef8ef57ead`. Artifact retention is three days from creation.

This second run closes the previously pending narrow parent-control open-denial check for this runner configuration. It does not establish resistance to privileged or capability-bearing parsers, all migration paths, hostile kernel interfaces, or equivalent behavior on the eventual application host.

## Gaps that prevent treating this as release-grade evidence

1. **No comprehensive escape-resistance proof.** The test checks unprivileged write-open denial on three parent controls. It does not exhaustively test cgroup migration, delegation, namespace, capability, or alternate escape paths.
2. **No permission-revocation test.** It does not revoke permissions or controllers during parser execution and prove fail-closed behavior.
3. **No reboot/recovery test.** It records boot identity but does not restart the host or prove that old holds remain unresolved across a boot identity change.
4. **No verifier identity or durable-hold binding.** Output is ordinary JSON, not signed/authenticated, and is not bound to a durable hold, upload lease generation, object identity, or parser invocation.
5. **No database race or transaction-window coverage.** The probe has no database and cannot validate atomic hold acquisition, stale-token fencing, crash recovery, or release authorization.
6. **No target-host equivalence.** GitHub-hosted Ubuntu is a useful disposable test target, not proof of cgroup delegation, kernel behavior, or security posture on the eventual application host.
7. **Limited fault injection.** The observer-loss injection was executed in private-lab run [47345968891](https://github.com/HVA09/ai-chat-app-containment-lab/actions/runs/47345968891) at lab head `c2f6844b7f50c40eb7fd959b8facdccbb305962b`. It returned `INCONCLUSIVE` / `observer_failed_closed_no_release_proof`; the still-running coordinator killed only its owned child, verified it empty, and removed it. Separately, the independent-guardian coordinator-crash PoC [47511766863](https://github.com/HVA09/ai-chat-app-containment-lab/actions/runs/47511766863) at head `1b34fbfa632088fab5d5601260751b0a496799c5` confirmed a pidfd-pinned guardian observed coordinator SIGKILL and reaped the subtree (`populated=0`, no remaining PIDs). Both are bounded ephemeral-runner PoCs. Helper startup failure, cgroup write failure, cleanup failure, permission revocation, reboot/recovery, and target-host equivalence remain unproven.
8. **No production release authorization.** A pass must never be interpreted as permission to release a source object or activate a worker.

## Required next PoC stages

- Stage A: retain monotonic event sequencing and source-open witness; add stronger independent evidence capture and identity checks.
- Stage B: test migration/delegation boundaries safely inside a dedicated disposable delegated subtree, without touching host/system cgroups.
- Stage C: observer-loss injection has been executed and returned `INCONCLUSIVE` with owned-child cleanup; the separate guardian PoC has also exercised coordinator SIGKILL. Next inject permission revocation, missing controls, failed writes, helper startup failure, and cleanup failures. Every uncertain outcome must remain inconclusive/fail-closed.
- Stage D: capture and independently verify host boot ID, cgroup path and inode identity, process identities, event snapshots, and exit states. Any identity mismatch or missing evidence is inconclusive.
- Stage E: add a separate lifecycle harness for hold/generation/token transitions, stale-token fencing, transaction races, and crash windows. Do not couple this harness to a production worker.
- Stage F: repeat on a genuinely disposable Linux host matching the intended deployment kernel and cgroup delegation. The GitHub-hosted runner is not a substitute for target-host validation.
- Stage G: obtain independent security review and exact-head CI before considering any runtime integration proposal.

## Safety boundary

This review does not authorize runtime integration, worker/scheduler/dispatcher/reconciler activation, cleanup execution, hosted migrations, deployment, or production configuration changes. No release-grade containment claim can be made until the remaining PoC stages, target-host validation, lifecycle tests, and independent review pass.


## Clarification: observer independence boundary

The successful second run demonstrates a distinct observer process outside the tested child subtree, with its own kernel reads and the ability to issue `cgroup.kill` after the parser supervisor is SIGKILLed. This is meaningful separation from the parser supervisor, but it must not be overstated as loss-independent control-plane resilience.

The current workflow still has a test coordinator that creates the child cgroup, launches the actors, and manages the overall run. The observer-loss run does **not** demonstrate coordinator-loss behavior: its coordinator remained alive to perform bounded cleanup. A separate private-lab guardian PoC now demonstrates one narrower coordinator-loss case: a guardian opened a pidfd for the coordinator before the kill, then observed coordinator SIGKILL and confirmed the target subtree became empty. That result is still limited to one ephemeral GitHub-hosted runner execution. It does not demonstrate guardian restart, durable external authority, authenticated hold-bound evidence, reboot survival, or survival after loss of all processes capable of managing the delegated subtree.

Before treating the observer as a trusted verifier, a later disposable-host stage must separately test:
- observer process crash before and during final observation (result must be inconclusive; no synthetic success);
- broader coordinator/guardian failure combinations and guardian restart while parser descendants remain (the existing single coordinator-SIGKILL PoC is not sufficient for release);
- observer restart with a fresh process identity and independently re-read kernel state, without trusting coordinator memory;
- tampered, replayed, stale, or mismatched run nonce / host / boot / cgroup identity evidence;
- failure to persist evidence before any release decision.

These are protocol requirements, not completed tests. They must run only inside a disposable, explicitly delegated child subtree. Do not attempt to revoke host-level controls, manipulate parent/system cgroups, or use production data.

The current PoC result therefore remains: separate-observer confirmation of subtree emptiness after **supervisor** loss, plus a narrow parent-control DAC check. It is not proof of observer/control-plane survivability or a production-grade verifier.
