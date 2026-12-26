import json
import shlex
import subprocess
import time
from pathlib import Path

import pytest

from twodesk import config as cfg
from twodesk import files, monitor, mount_helper, mounts, proc, ssh, tailnet
from twodesk.models import Host, InvalidError, LinkState, Problem, Share, ShareState, TwodeskError, tilde

ID, ID2 = "0123456789ab", "ba9876543210"


# SR-1: only the user's own tailnet
@pytest.mark.parametrize(
    "address", ["192.168.1.5", "8.8.8.8", "100.128.0.1", "mac-mini", "", "-oProxyCommand=x", "::1"]
)
def test_host_outside_tailnet_is_refused(address):
    with pytest.raises(InvalidError):
        Host("m", address, "sam")


@pytest.mark.parametrize("user", ["", "-l", "a b", "a@b", "a;b", "a" * 65])
def test_bad_user_is_refused(user):
    with pytest.raises(InvalidError):
        Host("m", "100.64.0.1", user)


def test_ipv6_spec_has_brackets():
    assert Host("m", "fd7a:115c:a1e0::5", "sam").spec("/x") == "sam@[fd7a:115c:a1e0::5]:/x"


@pytest.mark.parametrize("path", ["relative", "", "/a/../b", "/a\nb", "/a\0b"])
def test_bad_share_path_is_refused(path):
    with pytest.raises(InvalidError):
        Share(ID, path, "/home/x/y")
    with pytest.raises(InvalidError):
        Share(ID, "/x", path)


def test_tilde():
    assert [tilde(p, "/home/a") for p in ("/home/a", "/home/a/b", "/home/ab")] == ["~", "~/b", "/home/ab"]


def test_config_round_trip_is_private(tmp_path):
    c = cfg.Config(Host("m", "100.64.0.1", "sam"), (Share(ID, "/Users/a/ü [1]", "/home/a/M", read_only=True),))
    f = tmp_path / "d" / "config.json"
    cfg.save(c, f)
    assert cfg.load(f) == c
    assert f.stat().st_mode & 0o777 == 0o600
    assert [p.name for p in f.parent.iterdir()] == ["config.json"]


@pytest.mark.parametrize(
    "text", ["{", "[]", "{}", '{"format": 9, "host": null, "shares": []}', '{"format":1,"host":{"x":1},"shares":[]}']
)
def test_damaged_config_is_reported_not_reset(tmp_path, text):
    f = tmp_path / "c.json"
    f.write_text(text)
    with pytest.raises(InvalidError):
        cfg.load(f)
    assert f.read_text() == text


def test_missing_config_is_first_run(tmp_path):
    assert cfg.load(tmp_path / "none.json") == cfg.Config()


def test_overlapping_shares_cannot_exist():
    with pytest.raises(InvalidError):
        cfg.Config(None, (Share(ID, "/a", "/home/x/M"), Share(ID2, "/b", "/home/x/M/in")))


# BR-1
@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home"
    h.mkdir()
    return h


def check(path, home, shares=(), table=()):
    return mounts.check_local(str(path), cfg.Config(None, tuple(shares)), home=home, table=list(table))


def test_local_folder_new_or_empty_is_accepted(home):
    assert check(home / "Mac/New", home) == str(home / "Mac/New")
    (home / "empty").mkdir()
    assert check(home / "empty", home) == str(home / "empty")


def test_local_folder_rules(home):
    (home / "full").mkdir()
    (home / "full/keep.txt").write_text("x")
    (home / "file").write_text("x")
    (home / "link").symlink_to(home)
    for bad in (home, home.parent, Path("/"), home / "full", home / "file", home / "link", Path("/usr/lib/none")):
        with pytest.raises(InvalidError):
            check(bad, home)
    s = Share(ID, "/a", str(home / "M"))
    for bad in (home / "M", home / "M/in"):
        with pytest.raises(InvalidError):
            check(bad, home, [s])
    with pytest.raises(InvalidError, match="already mounted"):
        check(home / "S", home, table=[mounts.Mount(str(home / "S"), "fuse.sshfs", "sam@x:/y")])
    with pytest.raises(InvalidError, match="network"):
        check(home / "S/in", home, table=[mounts.Mount(str(home / "S"), "fuse.sshfs", "sam@x:/y")])


def test_mountinfo_parsing():
    line = r"80 29 0:80 / /home/a/My\040Mac rw,nosuid - fuse.sshfs twodesk:0123456789ab rw,user_id=1000"
    assert mounts.parse_mounts(line) == [mounts.Mount("/home/a/My Mac", "fuse.sshfs", f"twodesk:{ID}")]
    assert mounts.mount_table()


# BR-3
def test_foreign_mount_is_never_released(tmp_path, monkeypatch):
    s = Share(ID, "/r", str(tmp_path / "m"))
    (tmp_path / "m").mkdir()
    monkeypatch.setattr(mounts, "mount_table", lambda: [mounts.Mount(s.local, "fuse.sshfs", "sam@x:/r")])
    monkeypatch.setattr(proc, "run", lambda *a, **k: pytest.fail("touched a mount that is not ours"))
    mounts.release(s)
    with pytest.raises(InvalidError):
        mounts.prepare(s)


def test_disconnected_folder_is_locked(tmp_path):
    s = Share(ID, "/r", str(tmp_path / "m"))
    mounts.prepare(s)
    (Path(s.local) / "ok").touch()
    (Path(s.local) / "ok").unlink()
    mounts.release(s)
    with pytest.raises(PermissionError):
        (Path(s.local) / "lost").touch()
    mounts.set_locked(s, locked=False)


def test_unit_paths_are_escaped():
    assert mounts._quote('A=/x y/%h/"q"\\') == '"A=/x y/%%h/\\"q\\"\\\\"'


@pytest.mark.parametrize(
    ("unit", "answers", "before", "expected"),
    [
        (mounts.UnitState.STOPPED, True, ShareState.CONNECTED, ShareState.OFF),
        (mounts.UnitState.REFUSED, True, ShareState.OFF, ShareState.ATTENTION),
        (mounts.UnitState.RUNNING, True, ShareState.OFF, ShareState.CONNECTED),
        (mounts.UnitState.RUNNING, False, ShareState.CONNECTED, ShareState.RECONNECTING),
        (mounts.UnitState.RETRYING, True, ShareState.OFF, ShareState.CONNECTING),
        (mounts.UnitState.RETRYING, True, ShareState.RECONNECTING, ShareState.RECONNECTING),
    ],
)
def test_share_state(monkeypatch, unit, answers, before, expected):
    s = Share(ID, "/r", "/home/x/M")
    monkeypatch.setattr(mounts, "answers", lambda _s: answers)
    assert mounts.state_of(s, unit, before, [mounts.Mount(s.local, "fuse.sshfs", mounts.source_name(s))]) is expected


def test_deadline_holds_even_when_the_program_ignores_it():
    t = time.monotonic()
    with pytest.raises(proc.TimedOutError):
        proc.run(["sleep", "30"], timeout=0.2)
    assert time.monotonic() - t < 1


# SR-2, SR-3
def test_ssh_options_are_strict(host):
    for argv in (ssh.options(), ssh.terminal_argv(host, None, "s-1")):
        text = " ".join(argv)
        for must in (
            "StrictHostKeyChecking=yes",
            "PasswordAuthentication=no",
            "ForwardAgent=no",
            "ClearAllForwardings=yes",
        ):
            assert must in text


@pytest.mark.parametrize(
    ("err", "problem"),
    [
        ("@ WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! @\nHost key verification failed.", Problem.HOST_CHANGED),
        ("No ED25519 host key is known for x.\nHost key verification failed.", Problem.HOST_UNKNOWN),
        ("a@b: Permission denied (publickey,password).", Problem.KEY_REJECTED),
        ("connect to host x port 22: Connection refused", Problem.SSH_REFUSED),
        ("Connection timed out during banner exchange", Problem.TIMEOUT),
        ("weird", Problem.OTHER),
    ],
)
def test_ssh_errors_are_explained(err, problem):
    assert ssh.classify(err) is problem


# FR-8, SR-4
@pytest.mark.parametrize("shell", ["zsh", "bash"])
@pytest.mark.parametrize("path", ["/a b", "/it's", "/$(touch pwn)", "/x; echo INJECTED", '/q"q', "/[1]*"])
def test_copy_command_reaches_the_mac_intact(host, shell, path, tmp_path):
    fake = tmp_path / "ssh"
    fake.write_text('#!/bin/sh\nfor a; do last=$a; done; printf %s "$last"\n')
    fake.chmod(0o755)
    line = ssh.copy_command(host, path)
    r = subprocess.run(
        [shell, "-c", line], env={"PATH": f"{tmp_path}:/usr/bin"}, capture_output=True, text=True, timeout=5
    )
    assert r.stdout == ssh.shell_script(path) and not r.stderr
    assert shlex.split(r.stdout)[:2] == ["cd", path]


def test_trust_appends_cleanly(tmp_path):
    k = tmp_path / "known_hosts"
    k.write_text("old line")
    ssh.trust("100.64.0.1 ssh-ed25519 AAAA", k)
    assert k.read_text() == "old line\n100.64.0.1 ssh-ed25519 AAAA\n"


def test_tailnet_parsing():
    peer = {"DNSName": "mac-mini.t.ts.net.", "OS": "macOS", "TailscaleIPs": ["100.64.0.1"], "Online": True, "UserID": 1}
    other = {**peer, "DNSName": "theirs.t.ts.net.", "UserID": 2}
    raw = {"BackendState": "Running", "Self": {"UserID": 1}, "Peer": {"a": other, "b": peer}}
    net = tailnet.parse(json.dumps(raw).encode())
    assert net.devices == (tailnet.Device("mac-mini", "100.64.0.1", "macOS", True),)
    assert tailnet.parse(b'{"BackendState":"Stopped"}').problem is Problem.TAILSCALE_OFF
    assert tailnet.parse(b"garbage").problem is Problem.TAILSCALE_OFF


# listing: the same zsh script, run here
NAMES = [
    "a b",
    "it's",
    "clip[1].mov",
    "star*",
    "$(touch pwn)",
    "é ü",
    "-dash",
    "semi;x",
    'q"q',
    "back\\slash",
    "new\nline",
    ".hidden",
]


def test_remote_listing_survives_awkward_names(host, fake_ssh, tmp_path):
    d = tmp_path / "de st [1]"
    d.mkdir()
    for n in NAMES:
        (d / n).write_text("12345")
    (d / "sub").mkdir()
    (d / "alias").symlink_to(d / "sub")
    (d / "dead").symlink_to("/nowhere")
    remote, local = files.list_remote(host, str(d)), files.list_local(str(d))
    assert remote.path == str(d)
    assert {e.name for e in remote.entries} == {*NAMES, "sub", "alias", "dead"}
    assert [(e.name, e.is_dir, e.size) for e in remote.entries] == [(e.name, e.is_dir, e.size) for e in local.entries]
    assert [e.name for e in remote.entries[:2]] == ["alias", "sub"]


def test_remote_folder_problems(host, fake_ssh, tmp_path):
    with pytest.raises(TwodeskError, match="does not exist"):
        files.list_remote(host, str(tmp_path / "none"))
    closed = tmp_path / "closed"
    closed.mkdir()
    closed.chmod(0o100)  # cd works, reading does not: what macOS privacy protection looks like
    with pytest.raises(files.BlockedError):
        files.list_remote(host, str(closed))
    closed.chmod(0o700)
    fake_ssh.touch()
    with pytest.raises(ssh.ConnectionProblem) as e:
        files.list_remote(host, None)
    assert e.value.problem is Problem.TIMEOUT


def test_make_dir(host, fake_ssh, tmp_path):
    files.make_remote_dir(host, str(tmp_path), "-n $(x)")
    assert (tmp_path / "-n $(x)").is_dir()
    with pytest.raises(TwodeskError, match="already"):
        files.make_remote_dir(host, str(tmp_path), "-n $(x)")
    for bad in ("", "..", "a/b", "a\nb"):
        with pytest.raises(TwodeskError):
            files.make_remote_dir(host, str(tmp_path), bad)
        with pytest.raises(TwodeskError):
            files.make_local_dir(str(tmp_path), bad)


def test_monitor_retries_at_once_when_the_link_returns(monkeypatch, host):
    s = Share(ID, "/r", "/home/x/M")
    seen, retried, problems = [], [], [Problem.MAC_OFFLINE, None]
    monkeypatch.setattr(monitor, "check_link", lambda _h: problems.pop(0) if problems else None)
    monkeypatch.setattr(mounts, "unit_states", lambda _s: {ID: mounts.UnitState.RETRYING})
    monkeypatch.setattr(mounts, "retry_now", lambda x: retried.append(x.id))
    monkeypatch.setattr(files, "check_remote", lambda *_a: None)
    m = monitor.Monitor(lambda: cfg.Config(host, (s,)), lambda snap: (seen.append(snap), m.wake()))
    m.start()
    for _ in range(100):
        if len(seen) > 1:
            break
        time.sleep(0.02)
    m.close()
    assert [x.link for x in seen[:2]] == [LinkState.BROKEN, LinkState.LINKED]
    assert retried == [ID]


# --- found by the independent review -----------------------------------------------------------


@pytest.fixture
def service(host, tmp_path, monkeypatch):
    """The systemd helper, with everything but the final exec."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "conf"))
    (tmp_path / "mac").mkdir()
    s = Share(ID, str(tmp_path / "mac"), str(tmp_path / "here"))
    cfg.save(cfg.Config(host, (s,)))
    started = []
    monkeypatch.setattr(mount_helper.os, "execvp", lambda _f, a: started.append(a))
    return s, started


def mode(path):
    return Path(path).stat().st_mode & 0o777


def test_unreachable_mac_never_unlocks_the_local_folder(service, fake_ssh, monkeypatch):
    s, started = service
    Path(s.local).mkdir()
    seen = []
    real = files.check_remote
    monkeypatch.setattr(files, "check_remote", lambda *a, **k: (seen.append(mode(s.local)), real(*a, **k)))
    fake_ssh.touch()
    assert mount_helper.main(["start", ID]) == 1  # systemd retries
    assert seen == [0o500] and mode(s.local) == 0o500 and not started
    fake_ssh.unlink()
    mount_helper.main(["start", ID])
    assert started and mode(s.local) == 0o700


def test_missing_mac_folder_is_retried_not_mounted(service, fake_ssh):
    s, started = service
    Path(s.remote).rmdir()
    assert mount_helper.main(["start", ID]) == 1 and not started


def test_files_in_the_local_folder_stay_movable(service, fake_ssh):
    s, started = service
    Path(s.local).mkdir()
    (Path(s.local) / "mine").write_text("x")
    assert mount_helper.main(["start", ID]) == mounts.EXIT_CONFIG and not started
    mount_helper.main(["cleanup", ID])
    (Path(s.local) / "mine").unlink()


def test_retry_cannot_start_a_folder_that_was_turned_off(monkeypatch):
    calls = []
    monkeypatch.setattr(mounts, "_systemctl", lambda *a, **_k: calls.append(a))
    mounts.retry_now(Share(ID, "/r", "/home/x/M"))
    assert calls == [("try-restart", f"{mounts.UNIT}@{ID}.service")]


def test_stopping_is_not_shown_as_off():
    assert mounts._unit_state({"ActiveState": "deactivating"}) is mounts.UnitState.RETRYING


def test_dead_link_is_not_blamed_on_a_program(monkeypatch):
    s = Share(ID, "/r", "/home/x/M")
    results = [proc.Result(1, b"", "busy"), proc.Result(1, b"", "busy"), proc.Result(0, b"", "")]
    monkeypatch.setattr(proc, "run", lambda *_a, **_k: results.pop(0))
    monkeypatch.setattr(mounts, "mounted_at", lambda *_a: True)
    monkeypatch.setattr(mounts, "answers", lambda _s: False)
    mounts._unmount(s)
    assert not results
    monkeypatch.setattr(proc, "run", lambda *_a, **_k: proc.Result(1, b"", "busy"))
    monkeypatch.setattr(mounts, "answers", lambda _s: True)
    with pytest.raises(mounts.BusyError):
        mounts._unmount(s)


def test_asking_always_gets_a_fresh_answer(monkeypatch, host):
    """Even when nothing changed; and its serial tells it from a look that was already under way."""
    monkeypatch.setattr(monitor, "check_link", lambda _h: None)
    monkeypatch.setattr(mounts, "unit_states", lambda _s: {})
    seen = []
    m = monitor.Monitor(lambda: cfg.Config(host), seen.append)
    m.start()
    for _ in range(3):
        wanted, end = m.wake(), time.monotonic() + 2
        while time.monotonic() < end and not (seen and seen[-1].serial >= wanted):
            time.sleep(0.01)
        assert seen[-1].serial >= wanted
    m.close()


def test_existing_names_are_asked_of_the_disk(host, fake_ssh, tmp_path):
    for n in NAMES:
        (tmp_path / n).touch()
    (tmp_path / "dead").symlink_to("/nowhere")
    ask = [*NAMES, "dead", "absent"]
    assert (
        files.existing_remote(host, str(tmp_path), ask) == files.existing_local(str(tmp_path), ask) == {*NAMES, "dead"}
    )
    with pytest.raises(TwodeskError):
        files.existing_remote(host, str(tmp_path / "none"), ["x"])


def test_blocked_folder_is_told_from_an_empty_one(host, fake_ssh, tmp_path):
    d = tmp_path / "d"
    d.mkdir()
    files.check_remote(host, str(d))
    d.chmod(0o100)
    with pytest.raises(files.BlockedError):
        files.check_remote(host, str(d))
    d.chmod(0o700)


def test_key_setup_never_overwrites_a_private_key(tmp_path):
    home, fake = tmp_path / "home", tmp_path / "bin"
    (home / ".ssh").mkdir(parents=True), fake.mkdir()
    (fake / "ssh-copy-id").write_text("#!/bin/sh\necho copied\n")
    (fake / "ssh-copy-id").chmod(0o755)
    key = home / ".ssh/id_ed25519"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key], check=True)
    private, public = key.read_bytes(), key.with_suffix(".pub").read_text().split()[:2]
    key.with_suffix(".pub").unlink()
    r = subprocess.run(
        ["/bin/sh", "-c", ssh.KEY_SETUP, "key-setup", "a@b"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env={"HOME": str(home), "PATH": f"{fake}:/usr/bin"},
        timeout=10,
    )
    assert r.stdout.strip() == "copied", r.stderr
    assert key.read_bytes() == private and key.with_suffix(".pub").read_text().split()[:2] == public
