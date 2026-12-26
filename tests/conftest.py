import os
import stat
from pathlib import Path

import pytest

from twodesk.models import Host

SHIM = """#!/bin/sh
# Stand-in for ssh: drops options and the host, then runs the remote command here.
[ -e "$FAKE_SSH_DOWN" ] && { echo "ssh: connect to host x port 22: Connection timed out" >&2; exit 255; }
while [ $# -gt 0 ]; do case "$1" in -o|-l) shift 2;; --) shift; break;; -*) shift;; *) break;; esac; done
shift
exec /bin/sh -c "$*"
"""


def pytest_addoption(parser):
    parser.addoption("--live", action="store_true", help="run tests against the real Mac (TWODESK_TEST_HOST=user@ip)")


def pytest_collection_modifyitems(config, items):
    if not config.getoption("--live"):
        for i in items:
            if "live" in i.keywords:
                i.add_marker(pytest.mark.skip(reason="needs --live"))


@pytest.fixture
def host():
    return Host("mac-mini", "100.64.0.1", "sam")


@pytest.fixture
def fake_ssh(tmp_path, monkeypatch):
    """Returns a switch file: while it exists, the 'Mac' is unreachable."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "ssh"
    shim.write_text(SHIM)
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR)
    down = tmp_path / "down"
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_SSH_DOWN", str(down))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    return down


@pytest.fixture
def live_host():
    user, _, address = os.environ["TWODESK_TEST_HOST"].partition("@")
    return Host("mac", address, user)


@pytest.fixture
def mac_dir(live_host):
    """A fresh temporary folder on the Mac, removed afterwards."""
    from twodesk import ssh

    path = ssh.command(live_host, "/usr/bin/mktemp -d /tmp/twodesk-test.XXXXXX").decode().strip()
    assert path.startswith("/tmp/twodesk-test.") and len(Path(path).name) == len("twodesk-test.XXXXXX")
    yield path
    ssh.command(live_host, "IFS= read -r -d '' p; /bin/rm -r -- \"$p\"", path.encode())
