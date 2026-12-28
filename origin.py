"""
Did the agent make this file itself? When it deletes its own probe by name it's tidying up, and only the agent needs
to know. When it deletes yours, that's the reason this tool exists. So a file counts as the agent's only if it is still
exactly as the agent left it when it created it:

  - a shell command in this session wrote it with `>`, and its modification time hasn't changed since, or only through
    later commands of the same session that name it; or
  - the log of Claude Code or Codex says the agent created it at the very moment it was last modified.
"""

from __future__ import annotations

import datetime
import glob
import hashlib
import json
import os
import re
import time
from typing import Any

from vault import Store, under

ADDED = re.compile(rb'\*\*\* Add File: ([^\\\n"]+)')
CALL = re.compile(rb'"call_id"\s*:\s*"([^"]+)"')
STAMP = re.compile(rb'"timestamp"\s*:\s*"([^"]+)"')


def _ledger(store: Store, meta: dict[str, Any]) -> str:
    return os.path.join(store.path, "made", hashlib.sha1(meta.get("session", "").encode("utf-8", "replace")).hexdigest())


def _known(store: Store, meta: dict[str, Any]) -> dict[str, int]:
    """{file: modification time} for what this session's shell commands wrote."""
    try:
        with open(_ledger(store, meta), encoding="utf-8", errors="surrogateescape") as f:
            return dict(json.load(f))
    except (OSError, ValueError, TypeError):
        return {}


def _mtime(path: str) -> int | None:
    try:
        return os.lstat(path).st_mtime_ns
    except OSError:
        return None


def before(store: Store, meta: dict[str, Any], written: list[str]) -> None:
    """Note which of the files this command names are the agent's so far, counting those it's about to create."""
    known = _known(store, meta)
    meta["own"] = [p for p in written if _mtime(p) is None] + [p for p in meta["named"] if p in known and known[p] == _mtime(p)]


def after(store: Store, meta: dict[str, Any]) -> None:
    times = {p: t for p in meta.get("own", []) if (t := _mtime(p))}
    if times and not meta.get("running"):
        path = _ledger(store, meta)
        try:
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            with open(f"{path}.{meta['id']}", "w", encoding="utf-8", errors="surrogateescape") as f:
                json.dump({**_known(store, meta), **times}, f, ensure_ascii=False)
            os.replace(f"{path}.{meta['id']}", path)
        except OSError:
            pass


def own(store: Store, meta: dict[str, Any], files: dict[str, int]) -> set[str]:
    """Which of these deleted files (path -> last modified) did the agent make, and now delete by name?"""
    files = {p: t for p, t in files.items() if any(under(p, d) for d in meta.get("doomed", []))}
    known = _known(store, meta) if files else {}
    mine = {p for p, t in files.items() if known.get(p) == t}
    if files.keys() - mine and meta.get("log"):
        try:
            mine |= {p for p, start, end in _created(meta) if p in files and start - 1 <= files[p] / 1e9 <= end + 1}
        except Exception:
            pass  # it's another program's log, in whatever shape it has today: no proof, then
    return mine


def _created(meta: dict[str, Any]) -> list[tuple[str, float, float]]:
    """(file, from, until) for each file the agent's log says it created."""
    out, stop = [], time.monotonic() + 1.5
    logs = [meta["log"], *glob.glob(os.path.join(glob.escape(os.path.splitext(meta["log"])[0]), "**", "*.jsonl"), recursive=True)]
    for name in logs:  # the session's own, then its subagents'
        waiting: dict[bytes, tuple[list[str], float]] = {}  # call -> files, until its result comes
        with open(name, "rb") as f:
            for line in f:
                if time.monotonic() > stop:
                    return out
                try:
                    for call in [c for c in waiting if c in line]:
                        paths, start = waiting.pop(call)
                        if b"has been updated" not in line:  # Claude's words for a file that was there already
                            out += [(p, start, _when(line)) for p in paths]
                    if b'"Write"' in line and b'"tool_use"' in line:
                        for x in json.loads(line)["message"]["content"]:
                            if x.get("name") == "Write":
                                waiting[x["id"].encode()] = [os.path.realpath(x["input"]["file_path"])], _when(line)
                    elif ADDED.search(line) and CALL.search(line):
                        added = [os.path.realpath(os.path.join(meta["cwd"], os.fsdecode(p).strip())) for p in ADDED.findall(line)]
                        waiting[CALL.search(line)[1]] = added, _when(line)  # type: ignore[index]
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue  # a line of some other kind
    return out


def _when(line: bytes) -> float:
    return datetime.datetime.fromisoformat(STAMP.search(line)[1].decode().replace("Z", "+00:00")).timestamp()  # type: ignore[index]
