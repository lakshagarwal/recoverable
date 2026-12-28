#!/usr/bin/env python3
"""Claude Code hook. Runs before a shell command, and with --after once it has finished."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
from adapters import common  # noqa: E402

if __name__ == "__main__":
    if "--after" in sys.argv:
        raise SystemExit(common.run_after("claude", common.notify))
    raise SystemExit(common.run_before("claude", common.respond, common.notify, can_ask=True))
