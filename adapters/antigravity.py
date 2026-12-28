#!/usr/bin/env python3
"""Google Antigravity hook. Runs before a shell command, and with --after once it has finished."""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
from adapters import common  # noqa: E402


def respond(decision: str, reason: str) -> None:
    print(json.dumps({"decision": "force_ask" if decision == "ask" else decision, "reason": reason}))


def notify(note: str) -> None:
    print(note, file=sys.stderr)  # only for when the hook breaks: before a command, stdout only accepts decisions


def notify_after(note: str, call: common.Call) -> None:
    # The only way to add something is to replace the output, so repeat it, or say that it's missing.
    output = "(This note takes the place of the command's output.)" if call.result is None else call.result
    print(json.dumps({"overwriteResult": f"{output}\n\n{note}".strip()}))


if __name__ == "__main__":
    if "--after" in sys.argv:
        raise SystemExit(common.run_after("antigravity", notify_after))
    raise SystemExit(common.run_before("antigravity", respond, notify, can_ask=True))
