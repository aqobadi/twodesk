"""Run external programs with an argument list and a deadline that always holds."""

from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Result:
    code: int
    out: bytes
    err: str


class TimedOutError(Exception):
    """The program did not finish within its deadline."""


def run(argv: Sequence[str], *, timeout: float, stdin: bytes = b"") -> Result:
    """Run to completion or raise TimedOutError.

    A process stuck on a dead mount can ignore SIGKILL until the link gives up, so after the
    deadline it is killed and reaped by a background thread; the caller never waits for it.
    """
    env = {**os.environ, "LC_ALL": "C.UTF-8"}
    p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    try:
        out, err = p.communicate(stdin, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        p.kill()
        threading.Thread(target=_reap, args=(p,), daemon=True, name=f"reap-{p.pid}").start()
        raise TimedOutError(argv[0]) from e
    return Result(p.returncode, out, err.decode(errors="replace").strip())


def _reap(p: subprocess.Popen[bytes]) -> None:
    started = time.monotonic()
    p.communicate()
    log.debug("reaped %s after %.1fs", p.args, time.monotonic() - started)
