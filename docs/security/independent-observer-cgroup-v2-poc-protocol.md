# Independent-observer cgroup-v2 PoC protocol

**Status:** protocol proposal with two bounded fault-injection PoCs executed in the separate private lab; the full protocol remains unexecuted.  
**Target:** disposable Linux VM with an explicitly delegated cgroup-v2 subtree.  
**Purpose:** replace the basic descendant-kill smoke test with a reproducible evidence protocol. This is still not a production verifier and does not authorize hold release.

## 1. Why the existing probe is insufficient

The existing `probe_cgroup_v2_containment.py` is a single-controller smoke test. It starts a helper, places it in a child cgroup, allows it to spawn a descendant, issues `cgroup.kill`, and polls `cgroup.events` itself. The helper and descendant are useful for proving basic subtree kill behavior, but the same controller process orchestrates the test and interprets its result.

It does not establish:
- independent observation after the supervisor/controller disappears;
- source-open ordering (no source bytes are touched before containment is ready);
- resistance to process migration or delegated-boundary escape;
- behavior when cgroup control permissions disappear;
- behavior across host reboot or boot-ID change;
- an authenticated, durable evidence chain suitable for a parser-hold verifier.

## 2. Safe test boundary

The PoC may operate only beneath the cgroup directory that the test process itself occupies and only when that directory is explicitly delegated and writable. It must never:
- write to a parent cgroup's `cgroup.procs`, `cgroup.subtree_control`, or other control files;
- move unrelated host processes;
- create or modify cgroups outside its private child directory;
- change system-wide cgroup mounts, controllers, service configuration, or kernel settings;
- attempt privilege escalation or bypass container/Android/host security controls.

If the current cgroup is not writable, `cgroup.kill` is unavailable, the mount mapping is ambiguous, or the delegated boundary cannot be established, stop with an explicit inconclusive/fail-closed result. Do not fall back to manipulating the parent cgroup.

## 3. Actors and trust boundaries

| Actor | Placement | Responsibility |
|---|---|---|
| Test coordinator | Outside the target subtree | Creates the uniquely named child cgroup, records host/boot identity, coordinates phases |
| Parser supervisor | Inside target subtree | Starts the parser helper only after it has been moved into the subtree |
| Parser helper | Inside target subtree | Waits for admission, then starts one or more descendants |
| Descendants | Inherited target subtree | Perform a harmless, bounded test action and block until terminated |
| Independent observer | Outside target subtree, separate process | Watches the cgroup event files and records whether the subtree becomes empty after supervisor loss/kill |

The observer must not share the supervisor's process tree, cleanup handler, or in-memory success flag. It should receive only the cgroup path and a unique run nonce through a narrow local IPC channel. The observer must independently read kernel state.

## 4. Required event ordering

Every run must emit a monotonic event record with run nonce, host ID, boot ID, PID, and timestamp/sequence. Wall-clock timestamps alone are insufficient for ordering.

1. **Preflight:** identify the unified mount and the current process's cgroup; prove the target parent is the current delegated cgroup and that all required control files are accessible.
2. **Create:** create one unique child cgroup below that delegated parent; record its device/inode identity and available controls.
3. **Spawn blocked supervisor:** start the supervisor with a closed admission gate. It must not open the source fixture or spawn parser descendants.
4. **Place before execution:** move the blocked supervisor into the child cgroup, then independently verify its membership before releasing the gate.
5. **Spawn descendants:** after gate release, supervisor starts helper and descendants; each reports PID and waits. Verify membership for every process, not merely the supervisor.
6. **Source-access sentinel:** only after all membership checks succeed, allow one descendant to open a disposable, non-sensitive fixture file and write a unique open marker. The observer verifies the marker sequence follows the placement evidence. No user data is used.
7. **Supervisor-loss test:** terminate the supervisor abruptly while descendants remain blocked. The independent observer—not the supervisor—issues the test's kill action only if that action is explicitly part of the selected scenario, then waits for kernel-reported `populated 0`.
8. **Evidence close:** observer records the final `cgroup.events`, all observed PIDs, run nonce, host/boot identity, and whether the source marker occurred only after admission.
9. **Cleanup:** remove only the now-empty uniquely named child cgroup. If it is not empty, preserve it for inspection and report failure; never remove or alter the parent.

Repeat as separate runs for normal parser completion, parser failure, supervisor loss, observer loss, and permission loss. The observer-loss scenario must remain inconclusive; it must not synthesize a successful release record.

## 5. Negative and fault-injection matrix

| Scenario | Injection | Required result |
|---|---|---|
| Source before admission | Attempt fixture open while gate is closed | Open denied/not attempted; run fails if marker appears |
| Unplaced supervisor | Do not move supervisor before gate release | No parser descendant may start |
| Descendant outside subtree | Test helper attempts to move itself where permitted by the disposable test boundary | Escape is detected or capability is unavailable; never claim containment |
| Supervisor crash | Kill supervisor while descendants remain | Observer independently sees whole subtree reach populated 0 |
| Observer crash | Stop observer before final observation | Inconclusive; no success evidence |
| Kill permission revoked | Remove test process's ability to issue kill only within the disposable setup | Inconclusive; all holds would remain unresolved |
| Event read failure | Make observer's event read fail | Inconclusive; never infer empty |
| Boot identity change | Compare evidence from different boot IDs | Prior observations invalid for release |
| Stale nonce/generation | Replay evidence from an earlier run | Reject |
| Partial population | Leave one descendant alive | Timeout/fail; no cleanup or release |
| Cleanup race | Attempt child cgroup removal before populated 0 | Removal fails; preserve for inspection |

A local unprivileged user may be unable to perform some permission-revocation or migration scenarios. Such cases are **not passed**; they are recorded as unavailable/inconclusive and require a suitably isolated disposable VM with a deliberate test harness.

## 6. Evidence format and integrity

Each run should produce:
- a machine-readable JSON event log;
- raw snapshots of `/proc/self/cgroup`, relevant `/proc/*/cgroup` entries, mountinfo mapping, `cgroup.procs`, `cgroup.events`, and available cgroup control files;
- host identifier, kernel release, boot ID, cgroup mount root/path, and cgroup directory device/inode;
- run nonce and monotonic sequence numbers;
- source fixture hash and open-marker record (never the fixture contents);
- explicit status: `PASS_BASIC_DESCENDANT_KILL_ONLY`, `FAIL_CLOSED`, or `INCONCLUSIVE`.

The observer should hash the final evidence bundle and write a detached manifest after collection. Hashing is tamper-evidence for the bundle, not proof that the host or observer is trusted. Do not store secrets, private keys, real uploaded files, or customer data in evidence.

## 7. Acceptance criteria and limitations

A successful run requires all required membership observations, correct source-open ordering, and observer-confirmed `populated 0` for the tested scenario. Any missing event, mismatched identity, observer failure, timeout, permission error, or incomplete process inventory is inconclusive/fail-closed.

Even if all disposable-host runs pass, they establish only behavior on that kernel, boot, and delegation configuration. They do not prove equivalence on Render or another hosted platform. They also do not by themselves provide a durable parser-hold lifecycle, a trusted verifier identity, database atomicity, or permission to delete source files.

## 8. Execution status

The private lab's deterministic `--inject-observer-loss` mode was executed in [run 47345968891](https://github.com/HVA09/ai-chat-app-containment-lab/actions/runs/47345968891), at head `c2f6844b7f50c40eb7fd959b8facdccbb305962b`. The observer exited before final observation; the coordinator recorded `INCONCLUSIVE` / `observer_failed_closed_no_release_proof`, did not emit a release pass, killed only its owned child cgroup, verified it empty, and removed it. This validates observer-loss handling only while the coordinator remains alive.

A separate independent-guardian coordinator-crash PoC was executed in [run 47511766863](https://github.com/HVA09/ai-chat-app-containment-lab/actions/runs/47511766863), at lab head `1b34fbfa632088fab5d5601260751b0a496799c5`. The guardian opened a pidfd for the coordinator before the harness allowed coordinator startup/termination, then reported `PIDFD_CONFIRMED_COORDINATOR_EXIT` after coordinator SIGKILL (`returncode=-9`). It independently observed `cgroup.events` as `populated=0`, `frozen=0`, and `remaining_pids=[]`; result `PASS_GUARDIAN_REAPED_TREE_AFTER_COORDINATOR_SIGKILL`. Artifact [15929317549](https://github.com/HVA09/ai-chat-app-containment-lab/actions/runs/47511766863/artifacts/15929317549), ZIP SHA-256 `50f0956afcee7f8bfd4f9a3a9f20fac8f06ce08a44becf368456e86014a05fe2`.

These are separate, narrowly scoped ephemeral GitHub-hosted Ubuntu PoCs, not execution of this complete protocol. They do not prove guardian restart, observer/guardian loss, permission revocation, cgroup delegation/escape resistance, reboot/recovery, authenticated hold-bound evidence, database lifecycle atomicity, or target-host equivalence. No suitable target-host-equivalent delegated Linux VM has been confirmed; the previous Termux environment was not writable for cgroup control, and the temporary cloud VM attempt did not provision a VM. No release-grade containment claim is made.
