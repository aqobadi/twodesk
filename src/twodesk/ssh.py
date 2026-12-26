"""OpenSSH: one place that decides how we connect."""

from __future__ import annotations

import os
import re
import shlex
from pathlib import Path

from . import proc
from .models import Host, Problem, TwodeskError

# Strict host keys, key login only, nothing forwarded back to this laptop.
# With a 5 s keepalive a silently dead link is noticed after about 15 s.
_SECURE = {
    "StrictHostKeyChecking": "yes",
    "PreferredAuthentications": "publickey",
    "PasswordAuthentication": "no",
    "KbdInteractiveAuthentication": "no",
    "ForwardAgent": "no",
    "ForwardX11": "no",
    "ClearAllForwardings": "yes",
    "PermitLocalCommand": "no",
    "ConnectTimeout": "8",
    "ServerAliveInterval": "5",
    "ServerAliveCountMax": "3",
}
TIMEOUT = 20.0


class ConnectionProblem(TwodeskError):
    def __init__(self, problem: Problem) -> None:
        super().__init__(problem.value)
        self.problem = problem


def options(*, batch: bool = True) -> list[str]:
    pairs = {**_SECURE, "BatchMode": "yes"} if batch else _SECURE
    return [a for k, v in pairs.items() for a in ("-o", f"{k}={v}")]


def _shared() -> list[str]:
    """Reuse one connection for the many small requests of browsing (0.1 s instead of 0.9 s each)."""
    run_dir = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}") / "twodesk"
    run_dir.mkdir(mode=0o700, exist_ok=True)
    return ["-o", "ControlMaster=auto", "-o", f"ControlPath={run_dir}/%C", "-o", "ControlPersist=60"]


def command(host: Host, script: str, *args: bytes, timeout: float = TIMEOUT, shared: bool = True) -> bytes:
    """Run a fixed zsh script on the Mac and return its output.

    `script` is always a constant of this program. Anything variable goes in `args`, which travel over
    stdin separated by NUL and are read with `read -d ""`, so no name can ever become part of a command.
    `shared` reuses one connection; the mount service must not, or stopping it would cut off the app.
    """
    reuse = _shared() if shared else []
    argv = ["ssh", *options(), *reuse, "--", host.target, "exec /bin/zsh -f -c " + shlex.quote(script)]
    try:
        r = proc.run(argv, timeout=timeout, stdin=b"".join(a + b"\0" for a in args))
    except proc.TimedOutError as e:
        if shared:
            reset(host)
        raise ConnectionProblem(Problem.TIMEOUT) from e
    if r.code == 255:
        raise ConnectionProblem(classify(r.err))
    if r.code:
        raise RemoteError(r.code, r.err)
    return r.out


class RemoteError(TwodeskError):
    """The script ran on the Mac and reported a failure."""

    def __init__(self, code: int, detail: str) -> None:
        super().__init__(detail.splitlines()[-1] if detail else "The Mac reported an error")
        self.code = code


def reset(host: Host) -> None:
    """Drop the shared connection, for example after the network changed."""
    try:
        proc.run(["ssh", *_shared(), "-O", "exit", "--", host.target], timeout=3)
    except proc.TimedOutError:
        return


def check(host: Host) -> Problem | None:
    try:
        command(host, "true", timeout=12)
    except ConnectionProblem as e:
        return e.problem
    except RemoteError:
        return Problem.OTHER
    return None


def classify(err: str) -> Problem:
    e = err.lower()
    for needle, problem in (
        ("remote host identification has changed", Problem.HOST_CHANGED),
        ("host key verification failed", Problem.HOST_UNKNOWN),
        ("permission denied", Problem.KEY_REJECTED),
        ("too many authentication failures", Problem.KEY_REJECTED),
        ("connection refused", Problem.SSH_REFUSED),
        ("timed out", Problem.TIMEOUT),
        ("no route to host", Problem.MAC_OFFLINE),
        ("network is unreachable", Problem.MAC_OFFLINE),
    ):
        if needle in e:
            return problem
    return Problem.OTHER


def shell_script(path: str | None) -> str:
    """Remote command that opens a login shell, in `path` when given."""
    return f"cd {shlex.quote(path)} && exec $SHELL -l" if path else ""


def copy_command(host: Host, path: str | None) -> str:
    """The line a person pastes into any terminal. Plain ssh, no secret, safe quoting."""
    if not path:
        return f"ssh {host.target}"
    return f"ssh -t {host.target} {shlex.quote(shell_script(path))}"


# Homebrew's folders are not on PATH for commands started over ssh, hence the explicit lookup.
_TMUX = (
    "for t in tmux /opt/homebrew/bin/tmux /usr/local/bin/tmux; do "
    'if command -v "$t" >/dev/null 2>&1; then exec "$t" new-session -A -s {session}; fi; done; '
)


def terminal_argv(host: Host, path: str | None, session: str) -> list[str]:
    """Interactive session. If tmux exists on the Mac, programs survive a dropped link."""
    if not re.fullmatch(r"[a-z0-9-]{1,40}", session):
        raise ValueError(session)
    cd = f"cd {shlex.quote(path)} && " if path else ""
    script = cd + "{ " + _TMUX.format(session=session) + "exec $SHELL -l; }"
    return ["ssh", "-tt", *options(batch=False), "--", host.target, script]


_TMUX_END = """
IFS= read -r -d '' s
for t in tmux /opt/homebrew/bin/tmux /usr/local/bin/tmux; do
  command -v "$t" >/dev/null 2>&1 && { "$t" kill-session -t "=$s" 2>/dev/null; exit 0; }
done
exit 0
"""


def end_session(host: Host, session: str) -> None:
    """A tab closed on purpose must not leave its tmux session running on the Mac."""
    command(host, _TMUX_END, session.encode(), timeout=5)


# --- first-time trust ---------------------------------------------------------------------------


def scan(host: Host) -> tuple[str, str]:
    """Fetch the Mac's public host key. Returns (known_hosts line, fingerprint) for the user to confirm."""
    r = proc.run(["ssh-keyscan", "-T", "6", "-t", "ed25519", host.address], timeout=10)
    line = next((x for x in r.out.decode().splitlines() if x and not x.startswith("#")), "")
    parts = line.split()
    if len(parts) != 3 or parts[0] != host.address or parts[1] != "ssh-ed25519":
        raise ConnectionProblem(Problem.SSH_REFUSED)
    fp = proc.run(["ssh-keygen", "-lf", "-"], timeout=5, stdin=line.encode() + b"\n")
    if fp.code:
        raise ConnectionProblem(Problem.OTHER)
    return line, fp.out.decode().split()[1]


def trust(line: str, known_hosts: Path | None = None) -> None:
    """Remember a host key the user has confirmed."""
    path = known_hosts or Path.home() / ".ssh" / "known_hosts"
    path.parent.mkdir(mode=0o700, exist_ok=True)
    old = path.read_bytes() if path.exists() else b""
    with path.open("ab") as f:
        if old and not old.endswith(b"\n"):
            f.write(b"\n")
        f.write(line.encode() + b"\n")
    path.chmod(0o600)


# An existing private key is never overwritten: if only its public half is missing, that half is recreated.
KEY_SETUP = r"""
set -e
k="$HOME/.ssh/id_ed25519"
if [ -z "$(ls "$HOME"/.ssh/id_*.pub 2>/dev/null)" ]; then
  if [ -e "$k" ]; then
    ssh-keygen -y -f "$k" >"$k.pub.new"
    mv "$k.pub.new" "$k.pub"
  else
    ssh-keygen -t ed25519 -f "$k"
  fi
fi
ssh-copy-id -o StrictHostKeyChecking=yes "$1"
"""


def key_setup_argv(host: Host) -> list[str]:
    """Runs in a visible terminal: the Mac password is typed to ssh itself and never reaches this app."""
    return ["/bin/sh", "-c", KEY_SETUP, "key-setup", host.target]
