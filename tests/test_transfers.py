import os
import threading
import time

import pytest

from twodesk import transfers as tr
from twodesk.transfers import Direction, Queue, State, Transfer

NAMES = ["a b", "it's", "clip[1].mov", "star*", "$(touch pwn)", "-dash", "semi;x", "new\nline"]


def wait(t, *states, limit=15.0):
    end = time.monotonic() + limit
    while time.monotonic() < end:
        if t.state in states:
            return
        time.sleep(0.01)
    raise AssertionError(f"still {t.state}: {t.error}")


@pytest.fixture
def queue(fake_ssh):
    q = Queue(lambda _t: None, backoff=0.05)
    yield q
    q.close()


@pytest.fixture
def places(tmp_path):
    a, b = tmp_path / "from", tmp_path / "to [x] $y"
    a.mkdir(), b.mkdir()
    return a, b


@pytest.mark.parametrize("direction", Direction)
def test_awkward_names_and_folders(queue, host, places, direction):
    a, b = places
    for n in NAMES:
        (a / n).write_text(n)
    (a / "dir").mkdir()
    (a / "dir/in ner").write_text("i")
    t = Transfer(direction, tuple(str(p) for p in a.iterdir()), str(b))
    queue.add(host, t)
    wait(t, State.DONE, State.FAILED)
    assert t.state is State.DONE, t.error
    assert {p.name: p.read_text() for p in b.iterdir() if p.is_file()} == {n: n for n in NAMES}
    assert (b / "dir/in ner").read_text() == "i"
    assert t.fraction == 1.0


# BR-2
def test_existing_files_are_kept_unless_told(queue, host, places):
    a, b = places
    (a / "f").write_text("new longer")
    (b / "f").write_text("old")
    keep = Transfer(Direction.UPLOAD, (str(a / "f"),), str(b))
    queue.add(host, keep)
    wait(keep, State.DONE)
    assert (b / "f").read_text() == "old"
    replace = Transfer(Direction.UPLOAD, (str(a / "f"),), str(b), replace=True)
    queue.add(host, replace)
    wait(replace, State.DONE)
    assert (b / "f").read_text() == "new longer"


def test_names_that_would_land_on_each_other():
    assert tr.duplicates(["File.txt", "é.txt", "new", "file.TXT", "e\u0301.txt"]) == ["file.TXT", "e\u0301.txt"]


def test_drop_waits_and_recovers(queue, host, places, fake_ssh):
    a, b = places
    (a / "f").write_text("x")
    fake_ssh.touch()
    t = Transfer(Direction.UPLOAD, (str(a / "f"),), str(b))
    queue.add(host, t)
    wait(t, State.RECONNECTING)
    fake_ssh.unlink()
    wait(t, State.DONE)
    assert (b / "f").read_text() == "x"


def test_gives_up_visibly_then_retry_works(queue, host, places, fake_ssh, monkeypatch):
    monkeypatch.setattr(tr, "MAX_FAILURES", 2)
    a, b = places
    (a / "f").write_text("x")
    fake_ssh.touch()
    t = Transfer(Direction.UPLOAD, (str(a / "f"),), str(b))
    queue.add(host, t)
    wait(t, State.FAILED)
    assert t.error
    fake_ssh.unlink()
    queue.resume(t)
    wait(t, State.DONE)
    assert not t.error


def test_no_attempts_while_link_is_down(queue, host, places):
    a, b = places
    (a / "f").write_text("x")
    queue.set_linked(False)
    t = Transfer(Direction.UPLOAD, (str(a / "f"),), str(b))
    queue.add(host, t)
    wait(t, State.RECONNECTING)
    assert not t.started
    queue.set_linked(True)
    wait(t, State.DONE)


def test_missing_source_fails_with_reason(queue, host, places):
    a, b = places
    t = Transfer(Direction.UPLOAD, (str(a / "gone"),), str(b))
    queue.add(host, t)
    wait(t, State.FAILED)
    assert t.error == "A file or folder no longer exists"


@pytest.mark.parametrize("direction", Direction)
def test_pause_resume_cancel(queue, host, places, direction, monkeypatch):
    """Slow rsync down so that it can be stopped half-way."""
    a, b = places
    (a / "d").mkdir()
    (a / "d/big").write_bytes(os.urandom(6_000_000))
    real = tr.argv
    monkeypatch.setattr(tr, "argv", lambda h, t: [*(r := real(h, t))[:1], "--bwlimit=2000", *r[1:]])
    t = Transfer(direction, (str(a / "d"),), str(b))
    queue.add(host, t)
    wait_fraction(t, 0.2)
    queue.pause(t)
    wait(t, State.PAUSED)
    time.sleep(0.5)
    assert t.state is State.PAUSED and not (b / "d/big").exists()
    queue.resume(t)
    wait(t, State.RUNNING)
    time.sleep(0.3)
    queue.cancel(t)
    end = time.monotonic() + 8
    while time.monotonic() < end and list(b.rglob(tr.PARTIAL)):
        time.sleep(0.05)
    assert t.state is State.CANCELLED
    assert not list(b.rglob(tr.PARTIAL)) and not (b / "d/big").exists()
    assert (a / "d/big").exists()


def wait_fraction(t, f):
    end = time.monotonic() + 10
    while time.monotonic() < end and t.fraction < f:
        time.sleep(0.01)
    assert t.fraction >= f


def test_cancel_queued_and_close_is_quick(host, places, fake_ssh):
    a, b = places
    (a / "f").write_text("x")
    q = Queue(lambda _t: None)
    q.set_linked(False)
    t = Transfer(Direction.UPLOAD, (str(a / "f"),), str(b))
    q.add(host, t)
    wait(t, State.RECONNECTING)
    q.cancel(t)
    assert not q.busy
    started = time.monotonic()
    q.close()
    assert time.monotonic() - started < 2
    assert "transfers" not in {x.name for x in threading.enumerate()}


# --- found by the independent review -----------------------------------------------------------


@pytest.fixture
def slow(monkeypatch):
    real = tr.argv
    monkeypatch.setattr(tr, "argv", lambda h, t: [*(r := real(h, t))[:1], "--bwlimit=1000", *r[1:]])


def gone(test, limit=8.0):
    end = time.monotonic() + limit
    while time.monotonic() < end and not test():
        time.sleep(0.02)
    assert test()


@pytest.mark.parametrize("direction", Direction)
def test_cancel_leaves_other_transfers_alone(queue, host, places, direction, slow):
    a, b = places
    for n in ("one", "two"):
        (a / n).write_bytes(os.urandom(4_000_000))
    one, two = (Transfer(direction, (str(a / n),), str(b)) for n in ("one", "two"))
    for t in (one, two):
        queue.add(host, t)
        wait_fraction(t, 0.3)
        queue.pause(t)
        gone(lambda t=t: (b / tr.PARTIAL / t.names[0]).exists())
    queue.resume(two)
    wait(two, State.RUNNING)
    queue.cancel(one)
    wait(two, State.DONE, State.FAILED)
    assert two.state is State.DONE, two.error
    assert (b / "two").read_bytes() == (a / "two").read_bytes()
    gone(lambda: not (b / tr.PARTIAL).exists())


def test_parts_are_removed_later_when_the_mac_is_away(host, places, fake_ssh, tmp_path, slow):
    a, b = places
    (a / "f").write_bytes(os.urandom(4_000_000))
    store = tmp_path / "todo.json"
    q = Queue(lambda _t: None, store=store)
    t = Transfer(Direction.UPLOAD, (str(a / "f"),), str(b))
    q.add(host, t)
    wait_fraction(t, 0.3)
    q.pause(t)
    gone(lambda: (b / tr.PARTIAL / "f").exists())
    fake_ssh.touch()
    q.set_linked(False)
    q.cancel(t)
    q.close()
    assert (b / tr.PARTIAL / "f").exists() and '"f"' in store.read_text()
    fake_ssh.unlink()
    again = Queue(lambda _t: None, store=store)
    gone(lambda: not (b / tr.PARTIAL).exists())
    again.close()
    assert store.read_text() == "[]"


@pytest.mark.parametrize("direction", Direction)
def test_closing_removes_parts(host, places, fake_ssh, tmp_path, slow, direction):
    a, b = places
    (a / "f").write_bytes(os.urandom(4_000_000))
    q = Queue(lambda _t: None, store=tmp_path / "todo.json")
    t = Transfer(direction, (str(a / "f"),), str(b))
    q.add(host, t)
    wait_fraction(t, 0.3)
    q.close()
    assert not list(b.iterdir())


def test_damaged_cleanup_list_is_harmless(host, tmp_path, fake_ssh):
    store = tmp_path / "todo.json"
    for text in ("{", '[{"host": 1}]', "[1]"):
        store.write_text(text)
        q = Queue(lambda _t: None, store=store)
        q.close()


def test_skipped_files_are_counted(queue, host, places):
    a, b = places
    (a / "d").mkdir(), (b / "d").mkdir()
    for n in ("1", "2", "3"):
        (a / "d" / n).write_text("new")
    (b / "d/2").write_text("old!")
    for direction in Direction:
        t = Transfer(direction, (str(a / "d"),), str(b))
        queue.add(host, t)
        wait(t, State.DONE)
        assert t.kept == (1 if direction is Direction.DOWNLOAD else 3)  # the second run finds all three
    assert (b / "d/2").read_text() == "old!"


@pytest.mark.parametrize("direction", Direction)
def test_selected_link_brings_its_content(queue, host, places, direction):
    a, b = places
    (a / "real").mkdir()
    (a / "real/in").write_text("x")
    (a / "alias").symlink_to("real")
    t = Transfer(direction, (str(a / "alias"),), str(b), follow=True)
    queue.add(host, t)
    wait(t, State.DONE, State.FAILED)
    assert (b / "alias").is_dir() and not (b / "alias").is_symlink() and (b / "alias/in").read_text() == "x"


def test_pausing_at_the_very_end_still_counts_as_done(queue, host, places, monkeypatch):
    a, b = places
    (a / "f").write_text("x")
    t = Transfer(Direction.UPLOAD, (str(a / "f"),), str(b))
    real = queue._run

    def run(h, x):
        result = real(h, x)
        queue.pause(x)
        return result

    monkeypatch.setattr(queue, "_run", run)
    queue.add(host, t)
    wait(t, State.DONE)
    assert t.kept == 0
