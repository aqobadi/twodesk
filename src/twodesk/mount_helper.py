"""Entry point of the systemd service. Becomes sshfs on start; tidies up after it on stop."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from . import config, files, mounts
from .models import TwodeskError


def main(argv: list[str]) -> int:  # noqa: RET503 -- execvp never returns
    action, share_id = argv
    try:
        settings = config.load()
        share = settings.share(share_id)
        if action == "cleanup":
            mounts.release(share)
            return 0
        if settings.host is None:
            raise TwodeskError("No Mac has been chosen")
        mounts.release(share)
        mounts.check_empty(Path(share.local))
    except TwodeskError as e:
        print(e, file=sys.stderr)
        return 0 if action == "cleanup" else mounts.EXIT_CONFIG
    try:
        # Asked while the local folder is still locked: an unreachable Mac must not leave it open for writing.
        files.check_remote(settings.host, share.remote, shared=False)
    except TwodeskError as e:
        print(e, file=sys.stderr)
        return 1  # systemd tries again later
    try:
        mounts.prepare(share)
    except TwodeskError as e:
        print(e, file=sys.stderr)
        return mounts.EXIT_CONFIG
    args = mounts.sshfs_argv(settings.host, share)
    os.execvp(args[0], args)  # noqa: S606 -- argument list, no shell


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
