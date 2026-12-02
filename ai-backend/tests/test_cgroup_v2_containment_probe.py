"""Unit tests for the disposable cgroup v2 capability probe."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest


PROBE_PATH = (
    Path(__file__).resolve().parents[1]
    / "scripts"
    / "probe_cgroup_v2_containment.py"
)
SPEC = importlib.util.spec_from_file_location("cgroup_v2_containment_probe", PROBE_PATH)
assert SPEC is not None and SPEC.loader is not None
probe = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(probe)


def test_mountinfo_octal_escapes_are_decoded() -> None:
    value = r"/run/user/1000\040workspace\011worker\012line\134name"
    assert probe._unescape_mount_field(value) == (
        "/run/user/1000 workspace\tworker\nline\\name"
    )


def test_populated_state_is_read_from_cgroup_events(tmp_path: Path) -> None:
    events = tmp_path / "cgroup.events"
    events.write_text("populated 0\nfrozen 0\n", encoding="utf-8")
    assert probe._populated(events) == "0"
    assert probe._wait_empty(events, timeout=0.1)


def test_wait_empty_fails_closed_when_group_remains_populated(
    tmp_path: Path,
) -> None:
    events = tmp_path / "cgroup.events"
    events.write_text("populated 1\nfrozen 0\n", encoding="utf-8")
    assert not probe._wait_empty(events, timeout=0.01)


@pytest.mark.parametrize("timeout", [0, -1, 31])
def test_probe_rejects_invalid_timeout_before_host_access(timeout: float) -> None:
    with pytest.raises(probe.ProbeError, match="timeout_must_be_between"):
        probe.run(timeout=timeout)
