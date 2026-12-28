#!/usr/bin/env python3
"""Codex hook. Runs before a shell command, and with --after once it has finished."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
from adapters import common  # noqa: E402


def respond(decision: str, reason: str) -> None:
    if decision == "ask":  # Codex hooks can only allow or deny
        decision = "deny"
        reason += "\nCodex can't show a prompt here. Ask the user to run this themselves if they want it."
    common.respond(decision, reason)


if __name__ == "__main__":
    if "--after" in sys.argv:
        raise SystemExit(common.run_after("codex", common.notify))
    raise SystemExit(common.run_before("codex", respond, common.notify, can_ask=False))
