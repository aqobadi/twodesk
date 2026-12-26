"""Used by uninstall.sh: disconnect everything cleanly and give the local folders back."""

from __future__ import annotations

import sys

from . import config, mounts
from .models import TwodeskError


def main() -> int:
    try:
        for share in config.load().shares:
            mounts.disconnect(share)
            mounts.set_locked(share, locked=False)
            print(f"Disconnected {share.local}")
    except TwodeskError as e:
        print(f"Stopped: {e}. Close programs that use the folder and run this again.", file=sys.stderr)
        return 1
    mounts.unit_file().unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
