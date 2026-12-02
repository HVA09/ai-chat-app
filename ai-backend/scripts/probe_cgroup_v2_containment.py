#!/usr/bin/env python3
"""Disposable-host probe for basic cgroup v2 descendant containment.

This is a capability experiment, NOT a production controller and NOT a
release-proof verifier. Run only in a disposable Linux environment explicitly
delegated a writable cgroup v2 subtree. It creates one temporary child cgroup,
moves a blocked helper into it, lets that helper spawn a descendant, invokes
cgroup.kill, and requires cgroup.events to report populated 0.

A pass proves only this basic kernel/runtime behavior for the current host,
identity, and boot. It does not prove that an untrusted parser cannot migrate
itself out of the cgroup, that the supervisor is authenticated, or that a
durable hold can safely be released.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import platform
import select
import signal
import subprocess
import sys
import time
import uuid


HELPER = r"""
import subprocess
import sys
import time

if sys.stdin.readline().strip() != "go":
    raise SystemExit(20)
child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(300)"],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    close_fds=True,
)
print(child.pid, flush=True)
time.sleep(300)
"""


class ProbeError(RuntimeError):
    pass


def _unescape_mount_field(value: str) -> str:
    return (
        value.replace(r"\040", " ")
        .replace(r"\011", "\t")
        .replace(r"\012", "\n")
        .replace(r"\134", "\\")
    )


def _cgroup_directory() -> Path:
    if platform.system() != "Linux":
        raise ProbeError("linux_required")

    cgroup_path = None
    for line in Path("/proc/self/cgroup").read_text().splitlines():
        if line.startswith("0::"):
            cgroup_path = line[3:]
            break
    if cgroup_path is None or not cgroup_path.startswith("/"):
        raise ProbeError("unified_cgroup_v2_path_not_found")

    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        fields = line.split()
        try:
            separator = fields.index("-")
        except ValueError:
            continue
        if separator + 3 >= len(fields) or fields[separator + 1] != "cgroup2":
            continue
        mount_root = _unescape_mount_field(fields[3])
        mount_point = Path(_unescape_mount_field(fields[4]))
        if cgroup_path == mount_root:
            relative = "."
        elif mount_root == "/" and cgroup_path.startswith("/"):
            relative = cgroup_path.lstrip("/")
        elif cgroup_path.startswith(mount_root.rstrip("/") + "/"):
            relative = cgroup_path[len(mount_root):].lstrip("/")
        else:
            continue
        candidate = (mount_point / relative).resolve()
        mount_resolved = mount_point.resolve()
        if candidate == mount_resolved or mount_resolved in candidate.parents:
            return candidate
    raise ProbeError("cgroup2_mount_for_current_process_not_found")


def _populated(events: Path) -> str | None:
    for line in events.read_text().splitlines():
        key, _, value = line.partition(" ")
        if key == "populated":
            return value.strip()
    return None


def _wait_empty(events: Path, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _populated(events) == "0":
            return True
        time.sleep(0.05)
    return _populated(events) == "0"


def run(timeout: float = 5.0) -> dict[str, object]:
    if timeout <= 0 or timeout > 30:
        raise ProbeError("timeout_must_be_between_0_and_30_seconds")

    parent = _cgroup_directory()
    kill_file = parent / "cgroup.kill"
    procs_file = parent / "cgroup.procs"
    if not kill_file.is_file():
        raise ProbeError("cgroup_kill_unavailable_kernel_or_mount")
    if not os.access(parent, os.W_OK) or not os.access(procs_file, os.W_OK):
        raise ProbeError("current_cgroup_not_writable_or_not_delegated")

    boot_id_path = Path("/proc/sys/kernel/random/boot_id")
    boot_id = boot_id_path.read_text().strip() if boot_id_path.exists() else None
    child_group = parent / f"chat-parser-probe-{uuid.uuid4().hex}"
    child_group.mkdir(mode=0o700)

    helper: subprocess.Popen[str] | None = None
    descendant_pid: int | None = None
    try:
        helper = subprocess.Popen(
            [sys.executable, "-c", HELPER],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            close_fds=True,
            start_new_session=True,
        )
        (child_group / "cgroup.procs").write_text(f"{helper.pid}\n")
        assert helper.stdin is not None and helper.stdout is not None
        helper.stdin.write("go\n")
        helper.stdin.flush()
        ready, _, _ = select.select([helper.stdout], [], [], timeout)
        if not ready:
            raise ProbeError("descendant_start_timed_out")
        line = helper.stdout.readline().strip()
        if not line.isdigit():
            raise ProbeError("descendant_start_failed")
        descendant_pid = int(line)

        members = set((child_group / "cgroup.procs").read_text().split())
        if str(helper.pid) not in members or str(descendant_pid) not in members:
            raise ProbeError("helper_or_descendant_not_confined_to_probe_cgroup")

        (child_group / "cgroup.kill").write_text("1\n")
        events = child_group / "cgroup.events"
        if not _wait_empty(events, timeout):
            raise ProbeError("cgroup_population_did_not_reach_zero")
        helper.wait(timeout=timeout)

        return {
            "status": "PASS_BASIC_DESCENDANT_KILL_ONLY",
            "cgroup_v2_path": str(parent),
            "probe_cgroup": str(child_group),
            "host_boot_id": boot_id,
            "supervisor_pid": helper.pid,
            "descendant_pid": descendant_pid,
            "cgroup_events": events.read_text().strip(),
            "scope_limit": (
                "Not release-grade proof: does not test escape prevention, "
                "authenticated controller identity, host restart recovery, "
                "or durable-hold binding."
            ),
        }
    finally:
        if helper is not None:
            # Clean up descendants even if the helper itself exited unexpectedly.
            try:
                events = child_group / "cgroup.events"
                if child_group.exists() and _populated(events) != "0":
                    (child_group / "cgroup.kill").write_text("1\\n")
                    _wait_empty(events, timeout)
            except (OSError, ProbeError):
                # The helper has a dedicated process group; kill the entire
                # probe group if cgroup.kill unexpectedly cannot be used.
                try:
                    os.killpg(helper.pid, signal.SIGKILL)
                except OSError:
                    pass
            if helper.poll() is None:
                try:
                    helper.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(helper.pid, signal.SIGKILL)
                        helper.wait(timeout=timeout)
                    except (OSError, subprocess.TimeoutExpired):
                        pass
        if child_group.exists():
            try:
                if _populated(child_group / "cgroup.events") == "0":
                    child_group.rmdir()
            except OSError:
                # Never remove or alter the parent cgroup. A non-empty probe
                # directory is deliberately left for manual inspection.
                pass


if __name__ == "__main__":
    try:
        print(json.dumps(run(), sort_keys=True, indent=2))
    except (OSError, ProbeError, subprocess.SubprocessError) as exc:
        print(json.dumps({"status": "FAIL_CLOSED", "reason": str(exc)}))
        raise SystemExit(2)
