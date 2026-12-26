"""Against the real Mac and the real systemd user manager, under a separate unit name."""

import os
import signal
import subprocess
import threading
import time
from pathlib import Path

import pytest

from twodesk import config as cfg
from twodesk import files, mounts
from twodesk.models import Share, ShareState

pytestmark = pytest.mark.live
UNIT = f"twodesk-test-{os.getpid()}"  # groups may run side by side


@pytest.fixture
def share(live_host, mac_dir, tmp_path, monkeypatch):
    monkeypatch.setattr(mounts, "UNIT", UNIT)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "conf %h"))
    s = Share(cfg.new_id(), mac_dir, str(tmp_path / "My Mac [1]"))
    cfg.save(cfg.Config(live_host, (s,)))
    yield s
    mounts.disconnect(s, force=True)
    mounts.set_locked(s, locked=False)
    subprocess.run(["systemctl", "--user", "reset-failed", mounts.unit(s)], capture_output=True)
    mounts.unit_file().unlink(missing_ok=True)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    assert mounts.mounted_at(s.local) is None


def until(share, *states, limit=30.0):
    started, state = time.monotonic(), ShareState.CONNECTING
    while time.monotonic() - started < limit:
        state = mounts.state_of(share, mounts.unit_states((share,))[share.id], state, mounts.mount_table())
        if state in states:
            return time.monotonic() - started
        time.sleep(0.2)
    log = subprocess.run(
        ["journalctl", "--user", "-u", mounts.unit(share), "-n", "15", "-o", "cat"], capture_output=True, text=True
    )
    raise AssertionError(f"still {state}\n{log.stdout}")


def test_life_of_a_mapping(share):
    local = Path(share.local)
    mounts.connect(share)
    print(f"connected in {until(share, ShareState.CONNECTED):.1f}s")
    (local / "note é.txt").write_text("hello")
    assert (local / "note é.txt").read_text() == "hello"
    with (local / "note é.txt").open():
        with pytest.raises(mounts.BusyError):
            mounts.disconnect(share)
        until(share, ShareState.CONNECTED)
    mounts.disconnect(share)
    until(share, ShareState.OFF)
    mounts.retry_now(share)  # a late retry must not bring it back
    time.sleep(1)
    assert mounts.mounted_at(share.local) is None
    assert not list(local.iterdir())
    with pytest.raises(PermissionError):
        (local / "lost.txt").touch()


def test_crash_and_frozen_link(share):
    mounts.connect(share)
    until(share, ShareState.CONNECTED)
    pid = int(mounts._systemctl("show", "--property=MainPID", "--value", mounts.unit(share)))
    os.kill(pid, signal.SIGKILL)
    time.sleep(0.5)
    print(f"back after crash in {until(share, ShareState.CONNECTED):.1f}s")
    group = mounts._systemctl("show", "--property=ControlGroup", "--value", mounts.unit(share)).strip()
    pids = [int(p) for p in Path(f"/sys/fs/cgroup{group}/cgroup.procs").read_text().split()]
    link = next(p for p in pids if Path(f"/proc/{p}/comm").read_text().strip() == "ssh")
    os.kill(link, signal.SIGSTOP)
    started = time.monotonic()
    assert not mounts.answers(share)
    assert time.monotonic() - started < mounts.PROBE_TIMEOUT + 1
    os.kill(link, signal.SIGCONT)
    until(share, ShareState.CONNECTED)
    os.kill(link, signal.SIGKILL)
    print(f"back after drop in {until(share, ShareState.CONNECTED):.1f}s")


def test_refuses_to_hide_files(share):
    local = Path(share.local)
    local.mkdir()
    (local / "mine.txt").write_text("keep")
    mounts.connect(share)
    until(share, ShareState.ATTENTION)
    assert mounts.mounted_at(share.local) is None
    local.chmod(0o700)
    assert (local / "mine.txt").read_text() == "keep"


def test_read_only(share, live_host):
    ro = Share(share.id, share.remote, share.local, read_only=True)
    cfg.save(cfg.Config(live_host, (ro,)))
    mounts.connect(ro)
    until(ro, ShareState.CONNECTED)
    with pytest.raises(OSError, match="Read-only"):
        (Path(ro.local) / "x").touch()


@pytest.mark.parametrize("force", [False, True])
def test_turning_off_on_a_dead_link(share, force):
    """Requests stuck in the mount are not a program using it, and the unit must end up plainly off."""
    mounts.connect(share)
    until(share, ShareState.CONNECTED)
    group = mounts._systemctl("show", "--property=ControlGroup", "--value", mounts.unit(share)).strip()
    pids = [int(p) for p in Path(f"/sys/fs/cgroup{group}/cgroup.procs").read_text().split()]
    link = next(p for p in pids if Path(f"/proc/{p}/comm").read_text().strip() == "ssh")
    os.kill(link, signal.SIGSTOP)
    assert not mounts.answers(share)
    threading.Timer(6, os.kill, (link, signal.SIGKILL)).start()  # what the keepalive does to a dead link
    started = time.monotonic()
    mounts.disconnect(share, force=force)
    print(f"off after {time.monotonic() - started:.1f}s (force={force})")
    assert mounts.mounted_at(share.local) is None
    assert mounts.unit_states((share,))[share.id] is mounts.UnitState.STOPPED


def test_missing_mac_folder_heals_when_it_appears(share, live_host, mac_dir):
    s = Share(share.id, mac_dir + "/later", share.local)
    cfg.save(cfg.Config(live_host, (s,)))
    mounts.connect(s)
    time.sleep(2.5)
    assert mounts.mounted_at(s.local) is None
    files.make_remote_dir(live_host, mac_dir, "later")
    print(f"healed in {until(s, ShareState.CONNECTED):.1f}s")
