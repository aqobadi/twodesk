"""Against the real Mac: listing, trust, transfers."""

import os
import time

import pytest

from twodesk import files, ssh, tailnet
from twodesk.models import Problem
from twodesk.transfers import Direction, Queue, State, Transfer

pytestmark = pytest.mark.live


def wait(t, *states, limit=50.0):
    end = time.monotonic() + limit
    while time.monotonic() < end and t.state not in states:
        time.sleep(0.05)
    assert t.state in states, (t.state, t.error)


def test_link_and_reuse_is_fast(live_host):
    assert tailnet.status().find(live_host.address).online
    assert ssh.check(live_host) is None
    t = time.monotonic()
    assert files.list_remote(live_host, None).path.startswith("/Users/")
    assert time.monotonic() - t < 1.5


def test_blocked_folder_is_reported(live_host):
    home = files.list_remote(live_host, None).path
    try:
        files.list_remote(live_host, home + "/Documents")
    except files.BlockedError:
        return
    pytest.skip("this Mac allows full disk access over ssh")


def test_changed_host_key_stops_everything(live_host, tmp_path, monkeypatch):
    os.system(f"ssh-keygen -q -t ed25519 -N '' -f {tmp_path}/k")
    kh = tmp_path / "known"
    monkeypatch.setitem(ssh._SECURE, "UserKnownHostsFile", str(kh))
    monkeypatch.setitem(ssh._SECURE, "ControlPath", "none")
    kh.write_text("")
    assert ssh.check(live_host) is Problem.HOST_UNKNOWN
    kh.write_text(f"{live_host.address} {(tmp_path / 'k.pub').read_text()}")
    assert ssh.check(live_host) is Problem.HOST_CHANGED
    line, fingerprint = ssh.scan(live_host)
    assert fingerprint.startswith("SHA256:")
    kh.write_text("")
    ssh.trust(line, kh)
    assert ssh.check(live_host) is None


def test_mac_openrsync_round_trip_with_pause(live_host, mac_dir, tmp_path):
    src, back = tmp_path / "src", tmp_path / "back"
    src.mkdir(), back.mkdir()
    (src / "clip[1] it's é.bin").write_bytes(os.urandom(6_000_000))
    (src / "sub dir").mkdir()
    (src / "sub dir/$(x)").write_text("n")
    dest = mac_dir + "/to [here]"
    files.make_remote_dir(live_host, mac_dir, "to [here]")
    q = Queue(lambda _t: None)
    try:
        up = Transfer(Direction.UPLOAD, tuple(str(p) for p in src.iterdir()), dest)
        q.add(live_host, up)
        end = time.monotonic() + 20
        while up.fraction < 0.1 and up.state is not State.DONE and time.monotonic() < end:
            time.sleep(0.02)
        q.pause(up)
        time.sleep(1)
        q.resume(up)
        wait(up, State.DONE, State.FAILED)
        assert up.state is State.DONE, up.error
        listing = files.list_remote(live_host, dest)
        down = Transfer(Direction.DOWNLOAD, tuple(f"{dest}/{e.name}" for e in listing.entries), str(back))
        q.add(live_host, down)
        wait(down, State.DONE, State.FAILED)
    finally:
        q.close()
    got = {str(p.relative_to(back)): p.read_bytes() for p in back.rglob("*") if p.is_file()}
    assert got == {str(p.relative_to(src)): p.read_bytes() for p in src.rglob("*") if p.is_file()}
