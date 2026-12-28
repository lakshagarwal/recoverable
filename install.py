#!/usr/bin/env python3
"""
Installer for `recoverable` hooks (Claude Code, Codex, Antigravity).

Supports --dry-run, --check, --uninstall, and --harnesses. Creates timestamped
0600 backups before modifying config files and preserves unrelated settings.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Iterator

REPO_DIR = os.path.dirname(os.path.realpath(__file__))
ADAPTERS_DIR = os.path.join(REPO_DIR, "adapters")

import recoverable  # noqa: E402
from quick import state_dir  # noqa: E402


def _canonical_adapter_path(harness: str) -> str:
    return os.path.realpath(os.path.join(ADAPTERS_DIR, f"{harness}.py"))


def _adapter_command(python_bin: str, harness: str, flags: str = "") -> str:
    return f"{shlex.quote(python_bin)} {shlex.quote(_canonical_adapter_path(harness))}{flags}"


# Which hook events each harness gets, and the adapter flags for each.
EVENTS = {
    "claude": {"PreToolUse": "", "PostToolUse": " --after", "PostToolUseFailure": " --after --failed"},
    "codex": {"PreToolUse": "", "PostToolUse": " --after"},
    "antigravity": {"PreToolUse": "", "PostToolUse": " --after"},
}


def _entry(harness: str, command: str, event: str) -> dict[str, Any]:
    handler: dict[str, Any] = {"type": "command", "command": command + EVENTS[harness][event], "timeout": 15}
    return {"matcher": _expected_matcher(harness), "hooks": [handler]}


def _adapter_path(cmd: str) -> str | None:
    """Only direct Python invocations, never a wrapper or an echo of a hook command."""
    if not isinstance(cmd, str) or "\0" in cmd:
        return None
    try:
        parts = shlex.split(cmd)
    except ValueError:
        return None
    if len(parts) < 2 or any(x not in ("--after", "--failed") for x in parts[2:]):
        return None
    names = ("python", "pypy")
    if not os.path.basename(parts[0]).startswith(names):
        target = os.path.realpath(shutil.which(parts[0]) or parts[0])
        if not os.path.basename(target).startswith(names):
            return None
    return os.path.realpath(os.path.expanduser(parts[1]))


def _command_targets_our_adapter(cmd: str, harness: str) -> bool:
    return _adapter_path(cmd) == _canonical_adapter_path(harness)


def _create_unique_backup(path: str) -> str:
    ts = time.strftime("%Y%m%d-%H%M%S")
    prefix = f"{os.path.basename(path)}.recoverable-backup-{ts}-"
    fd, backup = tempfile.mkstemp(prefix=prefix, dir=os.path.dirname(path))
    with os.fdopen(fd, "wb") as dst, open(path, "rb") as src:
        shutil.copyfileobj(src, dst)
    return backup


def _atomic_write_json(path: str, data: dict[str, Any]) -> str | None:
    path = os.path.realpath(path)  # keep a symlinked settings file (dotfiles) a symlink
    parent = os.path.dirname(path)
    os.makedirs(parent, exist_ok=True)
    orig_mode = 0o600
    backup_path = None
    if os.path.isfile(path):
        orig_mode = stat.S_IMODE(os.stat(path).st_mode)
        backup_path = _create_unique_backup(path)

    fd, tmp_path = tempfile.mkstemp(prefix=".recoverable-tmp-", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            os.fchmod(f.fileno(), orig_mode)
            json.dump(data, f, indent=2)
            f.write("\n")
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return backup_path


def _load_json_safe(path: str) -> tuple[dict[str, Any] | None, str | None]:
    if not os.path.exists(path):
        return {}, None
    try:
        with open(path, "r", encoding="utf-8") as f:
            obj = json.load(f)
    except Exception as exc:
        return None, f"Refused to modify malformed JSON at {path}: {exc}"
    if not isinstance(obj, dict):
        return None, f"Refused to modify non-object JSON at {path}"
    return obj, None


def _t3_folders(home: str) -> list[str]:
    pattern = os.path.join(glob.escape(home), ".t3", "userdata", "providers", "antigravity", "*", "config")
    return [d for d in sorted(glob.glob(pattern)) if os.path.isdir(d)]


def _places(home: str, harnesses: list[str]) -> list[tuple[str, str]]:
    """(harness, settings file) for everywhere an agent looks for hooks.

    T3 Code runs Antigravity with a settings folder of its own, so hooks in ~/.gemini never reach those sessions.
    """
    out = []
    for h in harnesses:
        out.append((h, _harness_config_path(home, h)))
        if h == "antigravity":
            out += [(h, os.path.join(d, "hooks.json")) for d in _t3_folders(home)]
    return out


def _harness_config_path(home: str, harness: str) -> str:
    if harness == "claude":
        return os.path.join(home, ".claude", "settings.json")
    if harness == "codex":
        return os.path.join(home, ".codex", "hooks.json")
    if harness == "antigravity":
        return os.path.join(home, ".gemini", "config", "hooks.json")
    raise ValueError(f"Unknown harness: {harness}")


def detect_harnesses(home: str) -> list[str]:
    found = []
    if os.path.isdir(os.path.join(home, ".claude")):
        found.append("claude")
    if os.path.isdir(os.path.join(home, ".codex")):
        found.append("codex")
    if os.path.isdir(os.path.join(home, ".gemini")) or _t3_folders(home):
        found.append("antigravity")
    return found


def _in_venv() -> bool:
    return (
        sys.prefix != sys.base_prefix
        or hasattr(sys, "real_prefix")
        or bool(os.environ.get("VIRTUAL_ENV") or os.environ.get("CONDA_PREFIX"))
    )


def _is_usable_python(path: str) -> bool:
    if not path or not os.path.isfile(path) or not os.access(path, os.X_OK):
        return False
    try:
        r = subprocess.run(
            [path, "-c", "import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)"],
            capture_output=True,
            timeout=5,
        )
        return r.returncode == 0
    except Exception:
        return False


def _tied_to_version(path: str) -> bool:
    """Will this path stop working when Python is upgraded (python3.14, .../Versions/3.14/...) or per folder (shims)?"""
    return bool(re.search(r"\d+\.\d+", path)) or "/shims/" in path


def _default_python() -> tuple[str, str | None]:
    """Return (python_bin, notice).

    The hooks run this path long after today, and a missing interpreter makes Claude Code block every
    shell command. So prefer a plain `python3` that outlives upgrades, and never a virtualenv's.
    """
    exe = sys.executable
    in_venv = _in_venv()
    if not in_venv and not _tied_to_version(exe):
        return exe, None
    venv_roots = [
        os.path.realpath(p)
        for p in (sys.prefix if sys.prefix != sys.base_prefix else "",  # outside a venv, prefix is Python itself
                  os.environ.get("VIRTUAL_ENV", ""), os.environ.get("CONDA_PREFIX", ""))
        if p and os.path.exists(p)
    ]

    def _inside_venv(p: str) -> bool:
        ap = os.path.abspath(p)
        return any(recoverable.under(s, r) for s in (ap, recoverable.canonical(ap), os.path.realpath(ap)) for r in venv_roots)

    candidates: list[str] = []
    base_exe = getattr(sys, "_base_executable", None)
    if base_exe:
        candidates.append(base_exe)
    candidates.append(os.path.join(sys.base_prefix, "bin", "python3"))
    for d in os.environ.get("PATH", "").split(os.pathsep):
        if d:
            candidates.append(os.path.join(d, "python3"))
    candidates.extend(("/opt/homebrew/bin/python3", "/usr/local/bin/python3", "/usr/bin/python3"))

    ours = os.path.realpath(base_exe or exe)
    steady = [c for c in dict.fromkeys(candidates) if not _tied_to_version(c) and not _inside_venv(c)]
    for cand in sorted(steady, key=lambda c: os.path.realpath(c) != ours):  # the Python running now, if possible
        if _is_usable_python(cand):
            if in_venv:
                return cand, f"[python] Using {cand} instead of active virtualenv ({exe})."
            same = os.path.realpath(cand) == ours
            return cand, None if same else f"[python] Using {cand}, which keeps working when Python is upgraded."
    if not in_venv:
        return exe, f"[python] NOTE: {exe} belongs to one Python version. Run install.py again after upgrading Python."

    for cand in dict.fromkeys(candidates):
        if not _inside_venv(cand) and _is_usable_python(cand):
            return cand, f"[python] Using {cand} instead of active virtualenv ({exe})."
    return exe, (
        f"[python] WARN: Using active virtualenv ({exe}); deleting it will break hooks. "
        "Re-run with --python /path/to/python3."
    )


def _update_link(home: str, *, uninstall: bool, dry_run: bool) -> None:
    """Link `recoverable` into ~/.local/bin so it can be run directly."""
    bin_dir = os.path.join(home, ".local", "bin")
    link = os.path.join(bin_dir, "recoverable")
    target = os.path.join(REPO_DIR, "recoverable.py")
    previous = os.readlink(link) if os.path.islink(link) else ""
    ours = previous and os.path.realpath(link) == os.path.realpath(target)
    dangling = os.path.isabs(previous) and previous.endswith("/recoverable.py") and not os.path.exists(link)
    if uninstall:
        if (ours or dangling) and dry_run:
            print(f"[command] [dry-run] Would remove {link}")
        elif ours or dangling:
            os.unlink(link)
            print(f"[command] Removed {link}")
        return
    if os.path.lexists(link) and not (ours or dangling):
        print(f"[command] {link} already exists; leaving it alone.")
        print(f"[command] Undo with: python3 {shlex.quote(target)} undo")
        return
    if dry_run and not ours:
        print(f"[command] [dry-run] Would link {link} -> {target}")
    elif not ours:
        os.makedirs(bin_dir, exist_ok=True)
        if dangling:
            os.unlink(link)
        os.symlink(target, link)
        print(f"[command] Linked {link} -> {target}")
    on_path = any(os.path.realpath(os.path.expanduser(p)) == os.path.realpath(bin_dir)
                  for p in os.environ.get("PATH", "").split(os.pathsep) if p)
    if not on_path:
        print('  NOTE: ~/.local/bin is not on your PATH yet. Add it to your shell profile:')
        print('    export PATH="$HOME/.local/bin:$PATH"')
        print(f"  Until then, run: python3 {shlex.quote(target)} undo")


def _expected_matcher(harness: str) -> str:
    return "run_command" if harness == "antigravity" else "Bash"


def _hook_commands(data: dict[str, Any], harness: str) -> Iterator[tuple[str, Any, str]]:
    table = data.get("recoverable" if harness == "antigravity" else "hooks")
    if not isinstance(table, dict):
        return
    for event, entries in table.items():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("hooks"), list):
                continue
            for hook in entry["hooks"]:
                if isinstance(hook, dict) and hook.get("type") == "command" and isinstance(hook.get("command"), str):
                    yield event, entry.get("matcher"), hook["command"]


def _extract_configured_commands(data: dict[str, Any], harness: str, *, require_valid_matcher: bool = True) -> list[str]:
    return [cmd for event, matcher, cmd in _hook_commands(data, harness)
            if event == "PreToolUse" and (not require_valid_matcher or matcher == _expected_matcher(harness))
            and _command_targets_our_adapter(cmd, harness)]


def _missing_adapters(data: dict[str, Any], harness: str) -> dict[str, set[str]]:
    """Report every missing adapter, but only count events with our matcher and flags as evidence of ownership."""
    missing: dict[str, set[str]] = {}
    for event, matcher, cmd in _hook_commands(data, harness):
        path = _adapter_path(cmd)
        if not path or not path.endswith(f"/adapters/{harness}.py") or os.path.isfile(path):
            continue
        events = missing.setdefault(path, set())
        if matcher == _expected_matcher(harness) and event in EVENTS[harness]:
            if shlex.split(cmd)[2:] == EVENTS[harness][event].split():
                events.add(event)
    return missing


def _apply(data: dict[str, Any], harness: str, command: str, *, uninstall: bool) -> tuple[dict[str, Any], bool]:
    """Add or remove our hook entries, leaving everything else as it was. Returns (new settings, changed)."""
    updated = json.loads(json.dumps(data))
    key = "recoverable" if harness == "antigravity" else "hooks"
    if key not in updated and uninstall:
        return updated, False
    table = updated.setdefault(key, {})
    if not isinstance(table, dict):
        raise ValueError(f"'{key}' is not a JSON object; refusing to modify.")
    for event in EVENTS[harness]:
        if not isinstance(table.get(event, []), list):
            raise ValueError(f"'{key}.{event}' is not a JSON array; refusing to modify.")
    current = {_canonical_adapter_path(harness)}
    stale = {path for path, events in _missing_adapters(data, harness).items()
             if {"PreToolUse", "PostToolUse"} <= events}
    if harness == "antigravity" and not stale:
        handlers = [h for m in table.get("PreToolUse", []) if isinstance(m, dict) for h in m.get("hooks") or []]
        if handlers and not _extract_configured_commands(updated, harness, require_valid_matcher=False):
            raise ValueError("The 'recoverable' key already points at a different program; refusing to touch it.")
    for event in EVENTS[harness]:
        kept = []
        position = None
        for entry in table.get(event, []):
            if not isinstance(entry, dict) or not isinstance(entry.get("hooks"), list) or not entry["hooks"]:
                kept.append(entry)
                continue
            owned = current | stale if entry.get("matcher") == _expected_matcher(harness) else current
            others = [h for h in entry["hooks"]
                      if not (isinstance(h, dict) and h.get("type") == "command" and _adapter_path(h.get("command")) in owned)]
            if position is None and len(others) < len(entry["hooks"]):
                position = len(kept)
            if others:
                kept.append({**entry, "hooks": others})
        if not uninstall:
            kept.insert(len(kept) if position is None else position, _entry(harness, command, event))
        if kept or (event in table and harness != "antigravity" and event == "PreToolUse"):
            table[event] = kept
        else:
            table.pop(event, None)
    if harness == "antigravity" and not table:
        del updated[key]
    return updated, updated != data


def _pure_command(cmd: str) -> str:
    return " ".join(shlex.quote(x) for x in shlex.split(cmd) if not x.startswith("--"))


def smoke_test_command(command: str, harness: str) -> tuple[bool, str]:
    """Run the exact hook command on a request it must always stop, and check that it does. Nothing is executed."""
    call = {"tool_name": "Bash", "tool_input": {"command": "trash-empty"},
            "toolCall": {"name": "run_command", "args": {"CommandLine": "trash-empty"}}}
    with tempfile.TemporaryDirectory() as tmp:
        try:
            res = subprocess.run(
                shlex.split(command), input=json.dumps({**call, "cwd": tmp}), capture_output=True, text=True, timeout=10,
                env=dict(os.environ, RECOVERABLE_HOME=os.path.join(tmp, "store")))
        except Exception as exc:
            return False, f"execution failed: {exc}"
    if res.returncode != 0:
        return False, f"unexpected exit code {res.returncode}: {res.stderr.strip()}"
    try:
        out = json.loads(res.stdout)
        got = out["decision"] if harness == "antigravity" else out["hookSpecificOutput"]["permissionDecision"]
    except (ValueError, KeyError, TypeError):
        return False, f"unexpected answer: {res.stdout[:200]!r}"
    return (True, "ok") if got in ("ask", "deny", "force_ask") else (False, f"unexpected answer: {got}")


def _last_seen(harness: str) -> str:
    """When this agent last sent us a command. Codex skips hooks it hasn't been told to trust, without saying so."""
    days = [d for d, a, w in recoverable.read_stats(os.path.join(state_dir(), "stats.log"))
            if a == harness and w in ("read", "checked", "failed")]
    if days:
        return f"last used {max(days)}"
    if harness == "codex":
        return "NOT RUNNING YET: open Codex, run `/hooks`, and trust both recoverable entries"
    return "not used yet"


def _git_error() -> str | None:
    try:
        version = subprocess.run(["git", "--version"], capture_output=True, text=True, timeout=5, check=True).stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return f"Git 2.31+ required. Could not run git --version ({exc})."
    match = re.search(r"git version (\d+)\.(\d+)", version)
    if not match or tuple(map(int, match.groups())) < (2, 31):
        return f"Git 2.31+ required. Found {version!r}."
    return None


def run_check(home: str, harnesses: list[str], python_bin: str, *, explicit: bool = False) -> int:
    print(f"Python: {python_bin}")
    error = _git_error()
    print(f"Git:    {error or shutil.which('git')}")
    ok_all = not error

    targets = harnesses or ["claude", "codex", "antigravity"]
    installed = {h for h, p in _places(home, targets)
                 if _extract_configured_commands(_load_json_safe(p)[0] or {}, h)}
    for h, cfg_path in _places(home, targets):
        data, err = _load_json_safe(cfg_path)
        if err:
            print(f"[{h}] FAIL: {err}")
            ok_all = False
            continue
        for path in _missing_adapters(data or {}, h):
            print(f"[{h}] FAIL: missing adapter {path} in {cfg_path}. Check the hook or rerun install.py.")
            ok_all = False
        configured = _extract_configured_commands(data or {}, h)
        if configured:
            smoke_ok, smoke_msg = smoke_test_command(configured[0], h)
            status = "CONFIGURED"
            _, stale = _apply(data or {}, h, _pure_command(configured[0]), uninstall=False)
            if stale:
                status = "OUT OF DATE (run install.py again)"
                ok_all = False
        else:
            smoke_ok, smoke_msg = smoke_test_command(_adapter_command(python_bin, h), h)
            status = "not configured"
            if h in installed:
                status = "MISSING HERE (run install.py again)"
            if explicit or h in installed:
                ok_all = False
        seen = f" | {_last_seen(h)}" if configured else ""
        if "NOT RUNNING" in seen:
            ok_all = False
        print(f"[{h}] config: {status} ({cfg_path}) | smoke test: {smoke_msg}{seen}")
        if not smoke_ok:
            ok_all = False

    if not installed:
        print("Not installed. Run install.py.")
        ok_all = False

    return 0 if ok_all else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Install, check, or uninstall `recoverable` hooks."
    )
    parser.add_argument(
        "--harnesses",
        help="Comma-separated list from: claude,codex,antigravity (default: auto-detect).",
    )
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without modifying files.")
    parser.add_argument("--uninstall", action="store_true", help="Remove recoverable hooks.")
    parser.add_argument("--check", action="store_true", help="Check environment and installed hooks.")
    parser.add_argument("--home", default=os.path.expanduser("~"), help=argparse.SUPPRESS)
    parser.add_argument("--python", default=None, help="Python 3.9+ interpreter for hook commands.")
    args = parser.parse_args(argv)

    if sys.version_info < (3, 9):
        print("ERROR: recoverable requires Python 3.9 or newer.", file=sys.stderr)
        return 1

    if args.python is None:
        python_bin, py_note = _default_python()
        if py_note and not args.uninstall:
            print(py_note)
    else:
        python_bin = args.python

    home = os.path.realpath(args.home)
    if args.harnesses:
        harnesses = [x.strip() for x in args.harnesses.split(",") if x.strip()]
        invalid = [x for x in harnesses if x not in ("claude", "codex", "antigravity")]
        if invalid:
            print(f"ERROR: unknown harness(es): {', '.join(invalid)}", file=sys.stderr)
            return 2
    else:
        harnesses = detect_harnesses(home)

    if args.check:
        return run_check(home, harnesses, python_bin, explicit=bool(args.harnesses))

    if not harnesses:
        print(f"No supported harness directories found under {home} (.claude, .codex, .gemini).")
        print("Pass --harnesses claude,codex,antigravity explicitly to configure one.")
        return 1

    if not args.uninstall:
        error = _git_error()
        if error:
            print(f"ERROR: {error}", file=sys.stderr)
            return 1

    action_word = "Uninstall" if args.uninstall else "Install"
    errors = 0
    places = _places(home, harnesses)
    for h, cfg_path in places:
        data, err = _load_json_safe(cfg_path)
        if err:
            print(f"[{h}] ERROR: {err}", file=sys.stderr)
            errors += 1
            continue
        cmd = _adapter_command(python_bin, h)

        # Validate the proposed command BEFORE modifying user config.
        if not args.uninstall:
            if not _command_targets_our_adapter(cmd, h):  # we'd never recognise it again, to check or uninstall it
                print(f"[{h}] ERROR: {python_bin} doesn't look like a Python interpreter. Pass --python the real one, such as "
                      "/usr/bin/python3, and not a script that starts it.", file=sys.stderr)
                errors += 1
                continue
            smoke_ok, smoke_msg = smoke_test_command(cmd, h)
            if not smoke_ok:
                print(
                    f"[{h}] ERROR: refused to install because adapter command failed preflight ({smoke_msg})",
                    file=sys.stderr,
                )
                errors += 1
                continue

        try:
            updated, changed = _apply(data or {}, h, cmd, uninstall=args.uninstall)
        except ValueError as exc:
            print(f"[{h}] ERROR: {cfg_path}: {exc}", file=sys.stderr)
            errors += 1
            continue

        if not changed:
            print(f"[{h}] No changes needed ({cfg_path}).")
            continue

        if args.dry_run:
            if args.uninstall:
                print(f"[{h}] [dry-run] Would remove recoverable hook from {cfg_path}")
            else:
                print(f"[{h}] [dry-run] Would add to {cfg_path}:")
                print(json.dumps({e: [_entry(h, cmd, e)] for e in EVENTS[h]}, indent=2))
            continue

        try:
            backup_path = _atomic_write_json(cfg_path, updated)
        except OSError as exc:
            print(f"[{h}] ERROR: could not write {cfg_path}: {exc}", file=sys.stderr)
            errors += 1
            continue
        msg = f"[{h}] {action_word}ed hook in {cfg_path}"
        if backup_path:
            msg += f" (backup: {backup_path})"
        print(msg)
        if h == "codex" and not args.uninstall:
            print("  NOTE: Codex ignores both hooks until you open it, run `/hooks` and trust them.")

    if errors < len(places) or args.uninstall:
        try:
            _update_link(home, uninstall=args.uninstall, dry_run=args.dry_run)
        except OSError as exc:
            print(f"[command] ERROR: could not update the recoverable link: {exc}", file=sys.stderr)
            errors += 1
    if not args.uninstall and not args.dry_run and not errors:
        print("[try it] " + recoverable.cli_command("demo"))
    if args.uninstall and not args.dry_run and errors < len(places):
        state = state_dir()
        user_home = os.path.expanduser("~")
        if recoverable.under(state, user_home):
            state = "~" + state[len(user_home):]
        print(f"Saved copies are still in {state}. `{recoverable.cli_command('clear')}` deletes them.")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
