"""Shared hook plumbing: read one payload, save before or compare after, answer in the harness's own format."""

from __future__ import annotations

import json
import os
import re
import signal
import sys
from typing import Any, Callable

TOOLS = {"claude": {"Bash", "bash"}, "codex": {"Bash", "bash", "shell", "exec_command"}, "antigravity": {"run_command"}}


TIME_LIMIT = 9  # seconds; past 15 the harness gives up on us
DESTRUCTIVE = re.compile(r"\b(?:rm|unlink|rimraf|rsync|shred)\b|-delete\b|\bgit\b.*\b(?:reset|clean|checkout|restore|switch|"
                         r"stash|branch|worktree)\b", re.S)


class ForAgent(str):
    """A note that's of use to the agent, but not worth interrupting the person for."""


# The answers Claude Code expects. Codex takes the same ones.
EVENT = "PreToolUse"
if "--after" in sys.argv:
    EVENT = "PostToolUseFailure" if "--failed" in sys.argv else "PostToolUse"


def respond(decision: str, reason: str) -> None:
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": decision, "permissionDecisionReason": reason}}))


def notify(note: str, call: Call | None = None) -> None:
    shown = {} if isinstance(note, ForAgent) else {"systemMessage": note}
    print(json.dumps({**shown, "hookSpecificOutput": {"hookEventName": EVENT, "additionalContext": note}}))


class TookTooLong(BaseException):
    """Not an Exception, so nothing in between mistakes it for a git command that failed."""


def _out_of_time(*_: Any) -> None:
    raise TookTooLong


def _failed(harness: str, command: str, why: str, respond: Callable[[str, str], None],
            notify: Callable[[str], None]) -> None:
    """We couldn't save anything. Ask before a delete; let everything else run, but say so."""
    try:
        from quick import count
        count(harness, "failed")
    except Exception:
        pass  # a half-updated install, say: still answer below
    if DESTRUCTIVE.search(command):
        respond("ask", f"recoverable: {why}, so there would be no undo. Run it anyway?")
    else:
        notify(f"recoverable: {why}, so that command ran without a safety copy.")


class Call:
    """One shell tool call, whichever harness it came from."""

    def __init__(self, data: Any, harness: str):
        if not isinstance(data, dict):
            raise ValueError("the payload isn't an object")
        if harness == "antigravity":
            tool = data.get("toolCall")
            if not isinstance(tool, dict):
                raise ValueError("toolCall is missing")
            name, args, call_id = tool.get("name"), tool.get("args"), tool.get("id") or data.get("stepIdx")
            cmd = args.get("CommandLine", args.get("command")) if isinstance(args, dict) else None
            session = data.get("conversationId")
        else:
            name, args, call_id = data.get("tool_name"), data.get("tool_input"), data.get("tool_use_id")
            cmd = args.get("command") if isinstance(args, dict) else None
            session = data.get("session_id")
        if name is not None and not isinstance(name, str):
            raise ValueError("the tool name isn't text")
        self.is_shell = name is None or name in TOOLS[harness]
        self.result = data["result"] if isinstance(data.get("result"), str) else None
        if not self.is_shell:
            return
        if not isinstance(cmd, str):
            raise ValueError("the command is missing")
        cwd = data["cwd"] if "cwd" in data else os.getcwd()
        if not isinstance(cwd, str) or not cwd:
            raise ValueError("the working directory is missing")
        self.command, self.cwd = cmd, cwd
        log = data.get("transcript_path", data.get("transcriptPath"))
        self.log = log if isinstance(log, str) else ""
        self.background = bool(args.get("run_in_background") or args.get("IsDaemon"))
        # Antigravity stops waiting after WaitMsBeforeAsync. It calls us when the command ends, and the result says so.
        # If it doesn't say, go by the time that has passed.
        wait = args.get("WaitMsBeforeAsync")
        self.waited = wait / 1000 if isinstance(wait, (int, float)) and not isinstance(wait, bool) else None
        self.failed = "--failed" in sys.argv
        ended = re.search(r"^Command exited with code (-?\d+)", self.result or "", re.M)
        if ended:
            self.background, self.waited, self.failed = False, None, ended.group(1) != "0"
        self.session = f"{harness}:{session}"
        self.key = f"{self.session}:{call_id if call_id is not None else cmd}"


def _unsaid(session: str, note: str = "") -> str:
    """Hold a note until the command is done, or take the ones that are waiting."""
    from quick import state_dir
    path = os.path.join(state_dir(), "unsaid-" + re.sub(r"\W", "", session)[-60:])
    try:
        if note:
            with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "w", encoding="utf-8") as f:
                f.write(note + "\n")
            return ""
        with open(path, encoding="utf-8") as f:
            text = f.read().strip()
        os.unlink(path)
        return text
    except OSError:
        return ""


def run_before(harness: str, respond: Callable[[str, str], None], notify: Callable[[str], None],
               *, can_ask: bool) -> int:
    """This is a safety net, not a guard: if it breaks, ordinary commands still run, with a warning."""
    command = ""
    try:
        call = Call(json.loads(sys.stdin.read()), harness)
        if not call.is_shell:
            return 0
        command = call.command
        from quick import count, harmless
        if harmless(command):
            count(harness, "read")
            return 0
        import recoverable
        signal.signal(signal.SIGALRM, _out_of_time)
        signal.alarm(TIME_LIMIT)
        dec = recoverable.before(command, call.cwd, key=call.key, session=call.session, can_ask=can_ask, log=call.log)
        signal.alarm(0)
        count(harness, "checked")
        if dec.action != recoverable.PASS:
            count(harness, "asked" if dec.action == recoverable.ASK else "blocked")
            respond(dec.action, "\n".join(x for x in (dec.reason, dec.note) if x))
        elif dec.note and harness == "antigravity":  # shows nothing before a command, so say it afterwards
            _unsaid(call.session, dec.note)
        elif dec.note:
            notify(dec.note)
    except TookTooLong:
        _failed(harness, command, "this was too much to save in time", respond, notify)
    except ValueError as exc:
        _failed(harness, command, f"couldn't read what {harness} sent ({exc})", respond, notify)
    except Exception as exc:
        _failed(harness, command, f"something went wrong ({exc!r})", respond, notify)
    return 0


def run_after(harness: str, notify: Callable[[str, "Call"], None]) -> int:
    """The command has already run: speak up only if it destroyed something, and never fail."""
    try:
        call = Call(json.loads(sys.stdin.read()), harness)
        if not call.is_shell or call.background:
            return 0
        from quick import harmless
        if harmless(call.command):
            return 0
        import recoverable
        from vault import Store
        signal.signal(signal.SIGALRM, _out_of_time)
        signal.alarm(TIME_LIMIT)
        running = call.waited is not None and Store().pending_for(call.key) >= call.waited
        note = recoverable.after(call.key, running=running, failed=call.failed)
        signal.alarm(0)
        if harness == "antigravity":
            note = "\n".join(x for x in (_unsaid(call.session), note) if x)
        if note:
            notify(note, call)
    except (Exception, TookTooLong) as exc:
        print(f"recoverable: couldn't check what that command changed ({exc!r})", file=sys.stderr)
        try:
            from quick import count
            count(harness, "failed")
        except Exception:
            pass
    return 0
