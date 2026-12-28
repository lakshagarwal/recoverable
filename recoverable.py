#!/usr/bin/env python3
"""
recoverable: know when a coding agent destroys your work, and get it back.

Runs as a hook in Claude Code, Codex and Antigravity:

  before a shell command   save the repository's uncommitted work (and any other
                           files the command names)
  after it                 compare. Nothing lost: throw the save away, say nothing.
                           Something lost: say exactly what, and keep the save.

`recoverable undo` puts it back. The hook never approves anything: the harness's own
permission rules still apply. Python 3.9+ standard library and git only.
"""

from __future__ import annotations

import argparse
import collections
import dataclasses
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any

import compare
import origin
import push
import vault
from adapters.common import ForAgent, TookTooLong
from commands import Look, _home_dir, _temp_roots, canonical, display, read
from gitstate import FOLDER_FILES, SaveError, git_out
from quick import count, harmless
from vault import SETTLE_AFTER, Store, under

# Programs that only ever work on the files they're given. Anything else could be running git.
FILE_TOOLS = {"rm", "rmdir", "unlink", "mv", "cp", "ln", "install", "rsync", "tee", "dd", "truncate", "sed", "sort", "find", "gfind", "fd", "fdfind", "xargs", "parallel", "trash", "trash-put", "tar", "unzip", "zip", "gzip", "gunzip", "curl", "wget",
              "patch", "chown", "rimraf", "shred", "cat", "echo", "printf"}
MOVERS = {"mv", "cp", "rsync", "install", "ln", "git mv"}
PASS = "pass"
ASK = "ask"
DENY = "deny"
MAX_SHOWN = 12
STALE_EXPIRE = 3600  # seconds after which a command can't still be running: compare its save for the last time
SLOW = 1.5          # seconds; a repository that takes longer is saved without its ignored files for a while


@dataclasses.dataclass
class Decision:
    action: str = PASS
    reason: str = ""                     # for ASK and DENY
    note: str = ""                       # something to tell the person, without stopping the command
    save: dict[str, Any] | None = None


# ---------------------------------------------------------------- before

def before(command: str, cwd: str, *, key: str = "", session: str = "", home: str | None = None, temp_roots: list[str] | None = None,
           store: Store | None = None, can_ask: bool = True,
           keep: bool = True, log: str = "") -> Decision:
    """Called just before a shell command. Saves what it could destroy; stops it only if nothing else helps.

    `key` identifies the tool call, so after() can find the save. With `keep` off, nothing is written.
    `log` is where the agent records what it does.
    """
    if not command.strip() or harmless(command):
        return Decision()
    deadline = time.monotonic() + vault.SAVE_BUDGET  # for everything below: harnesses give hooks 15 seconds
    home = os.path.realpath(home) if home else _home_dir()
    store = store or Store(vault.default_dir(home))
    note = _settle_stale(store, home) if keep else ""
    look = Look(os.path.realpath(cwd), home, _temp_roots() if temp_roots is None else temp_roots)
    read(command, look)
    if look.denies:
        return Decision(DENY, _say("recoverable blocked this command:", look.denies), note)
    if look.asks and not can_ask:
        return Decision(ASK, _say("recoverable: please check this one.", look.asks), note)
    if not keep:
        return Decision(ASK, _say("recoverable: please check this one.", look.asks)) if look.asks else Decision()
    save, stuck, warning = _save(look, store, cwd, session, deadline, log)
    if save:
        store.pend(key or save["id"], save["id"])
    asks = look.asks + stuck + ([warning] if warning and look.dangerous else [])
    info = save["info"] if save and save.get("info") else ""
    if asks:
        return Decision(ASK, _say("recoverable: please check this one.", asks), note, save)
    said = [note] + ["recoverable: " + x for x in (warning, info) if x]
    return Decision(PASS, "", "\n".join(x for x in said if x), save)


def _save(look: Look, store: Store, cwd: str, session: str, deadline: float, log: str) -> tuple[dict[str, Any] | None, list[str], str]:
    """(save, things that would be gone for good, something to warn about)."""
    if not (look.roots or look.files):
        return None, [], ""
    programs = [p for p in look.programs if not p.startswith("$")]
    save = vault.Save(store, ", ".join(programs[:3]) or "a command", os.path.realpath(cwd), deadline)
    save.meta.update(
        pending=True, session=session, named=list(look.named)[:500], popped=look.popped,
        # `trash a || rm a` may have deleted it after all, so a path both name doesn't count.
        trashed=[p for p in look.trashed if not any(under(p, d) or under(d, p) for d in look.doomed)][:500],
        trashes_unnamed=look.trashes_unnamed and not look.dangerous,
        doomed=list(look.doomed)[:500], dangerous=look.dangerous, tops=list(look.roots), home=look.home, log=log,
        moves=any(p in MOVERS for p in programs),
        only_trash=bool(programs) and all(p in ("trash", "trash-put", "gio") for p in programs),
        background=look.background, git=not programs or any(p not in FILE_TOOLS for p in look.programs))
    origin.before(store, save.meta, list(look.written)[:500])
    save.doomed = set(look.doomed)
    stuck: list[str] = []
    warning = ""
    for root in list(look.roots)[:6]:
        if not os.path.isdir(root):
            continue
        light = store.note_age(root, "slow") < 3600 and not look.dangerous
        start = time.monotonic()
        many = False
        try:
            st = save.add_repo(root, light=light)
            many = len(st.ignored) > FOLDER_FILES or bool(st.whole)
            if look.pins:  # git is about to clean up: hold on to every stash, commit and branch, and to all uncommitted work
                step = next(s for s in reversed(save.meta["steps"]) if s["op"] == "tree")
                store.hold_files(step, [*step["raw"], *step["staged"]], deadline)
                if step["refs"]["stashes"]:
                    store.hold(root, [sha for sha, _ in step["refs"]["stashes"][:200]], step["odb"], deadline)
                _hold_branches(store, step, deadline)
        except (SaveError, vault.UndoError, OSError) as exc:
            if look.dangerous or store.note_age(root, "warned") > 86400:
                warning = f"couldn't save the uncommitted work in {look.show(root)} first ({exc})"
                store.note(root, "warned")
        if time.monotonic() - start > SLOW and many:
            store.note(root, "slow")
            if store.note_age(root, "said-slow") > 86400:
                store.note(root, "said-slow")
                save.meta["info"] = (f"{look.show(root)} has a lot of files git ignores. For the next hour they're only saved "
                           "before commands that delete things, to keep this fast")
    for root, args in look.pushes:
        try:
            push.remember(save, root, args)
        except (SaveError, OSError):
            pass
    doomed_dirs = [d for d in look.doomed if os.path.isdir(d)]
    for p in look.files:
        doomed = p in look.doomed or any(under(p, d) for d in doomed_dirs) or os.path.isdir(p) and any(under(d, p) for d in look.doomed)
        skip = [os.path.join(t, d) for t, ds, _ in os.walk(p) for d in ds if d in ("node_modules", "__pycache__")] \
            if os.path.isdir(p) else []
        try:
            save.add_files([p], skip, link=doomed)
        except (SaveError, OSError) as exc:
            if doomed:
                stuck.append(f"no copy could be kept of {look.show(p)} ({exc}), so deleting it is for good")
    left = save.meta.get("uncopied", [])
    for d in list(look.doomed):  # a named folder with too many files to store one by one: copy it whole
        inside = [p for p in left if under(p, d)]
        if inside:
            try:
                save.add_files([d], link=True)
                left = [p for p in left if p not in inside]
            except (SaveError, OSError) as exc:
                stuck.append(f"no copy could be kept of {look.show(inside[0])} ({exc}), so deleting it is for good")
    if left and look.sweeping and not stuck:
        warning = (f"{look.show(left[0])}" + (f" and {len(left) - 1} more files" if len(left) > 1 else "")
                   + " couldn't be copied, so this might delete something for good")
    save.meta["uncopied"] = left[:200]
    save.meta["uncopied_meta"] = {p: was for p in left[:200] if (was := vault.identity(p))}
    try:
        return save.commit(), stuck, warning
    except SaveError as exc:
        if look.doomed and look.files:
            return None, stuck + [f"{exc}, so this can't be undone"], ""
        return None, stuck, str(exc)


def _hold_branches(store: Store, step: dict[str, Any], deadline: float) -> None:
    """Most clean-ups drop no branch, so this gets a few seconds at most, and the command goes ahead without it."""
    refs = step["refs"]
    commits = list(dict.fromkeys(sha for sha in (refs["head"], *refs["heads"].values()) if sha))
    if commits:
        try:
            store.hold(step["root"], commits, step["odb"], min(deadline, time.monotonic() + 3), live=True)
        except (SaveError, OSError):
            pass


def _say(title: str, items: list[str]) -> str:
    more = [f"...and {len(items) - MAX_SHOWN} more"] if len(items) > MAX_SHOWN else []
    return "\n".join([title] + ["- " + x for x in items[:MAX_SHOWN] + more])


# ---------------------------------------------------------------- after

def after(key: str, *, home: str | None = None, store: Store | None = None, running: bool = False,
          failed: bool = False) -> str:
    """Called once the command has finished. Returns what to say, or "" when nothing was lost.

    If it may still be `running`, say what's lost so far, and look again later. `failed`: it ended with an error.
    """
    home = os.path.realpath(home) if home else _home_dir()
    store = store or Store(vault.default_dir(home))
    sid = store.pend(key)
    meta = store.load(sid) if sid else None
    if not meta or not meta.get("pending"):
        return ""
    running = running or meta.get("background", False)
    meta.update(running=running, failed=failed, unconfirmed=False)
    try:
        said = _settle(store, meta, home, peek=running)
    except TookTooLong:
        return _keep_all(store, meta)
    except BaseException:  # interrupted: compare it another time
        store.pend(key, meta["id"])
        raise
    if running and meta.get("pending"):
        store.pend(key, meta["id"])
    return said


def _keep_all(store: Store, meta: dict[str, Any]) -> str:
    """Out of time, or a bug: there's no telling what happened, so hold on to everything."""
    meta.update(pending=False, loud=True, label=f"{meta['label']}: couldn't compare, kept just in case")
    store.write_meta(os.path.join(store.saves_dir, meta["id"]), meta)
    return ("recoverable: couldn't work out what that command changed, so everything from before it was kept: "
            + undo_command(vault.short_id(meta)))


def _settle(store: Store, meta: dict[str, Any], home: str, *, peek: bool = False) -> str:
    try:
        kept, lost = compare.settle(store, meta, peek=peek)
    except Exception:
        return "" if peek and _finished(store, meta) else _keep_all(store, meta)
    if peek and _finished(store, meta):
        return ""  # its own hook came in the meantime, and says it all

    def show(p: str) -> str:
        return display(p, home, os.path.realpath(meta["cwd"]))

    parts = []
    if kept and lost.loud():
        kept["label"] = f"{kept['label']}: {compare.describe(lost, show)}"
        store.write_meta(os.path.join(store.saves_dir, kept["id"]), kept)
    if peek:
        meta["so_far"] = compare.describe(lost, show)
    lost = lost.without(meta.get("told", []))
    what = compare.describe(lost, show)
    if lost.loud():
        count(meta.get("session", "").split(":")[0], "lost", len(lost.everything()), where=store.path)
    if peek:
        kept = meta
        meta["told"] = meta.get("told", []) + lost.everything()
        store.write_meta(os.path.join(store.saves_dir, meta["id"]), meta)
    if what and kept:
        parts.append(f"recoverable: that command {what}. To get it back: {undo_command(vault.short_id(kept))}")
        if kept["bytes"] > 1024 * vault.MIB:
            parts.append(f"(It still takes up {kept['bytes'] / 1024 ** 3:.1f} GB. To free that now: "
                         f"{cli_command('clear', vault.short_id(kept))})")
    for what in (f"deleted {compare.a_few(lost.uncopied, show)}" if lost.uncopied else "",
                 f"overwrote {compare.a_few(lost.cut, show)}" if lost.cut else "",
                 f"dropped {compare.a_few(lost.vanished, str)}" if lost.vanished else ""):
        if what:
            parts.append(f"recoverable: that command {what}. There was no copy, so it can't be undone.")
    if kept and lost.tidied and not parts:
        return ForAgent(f"recoverable: for you only, no need to mention it: that command deleted {compare.a_few(lost.tidied, show)}, "
                        f"which you made earlier. If you need it again: {undo_command(vault.short_id(kept))}")
    return "\n".join(parts)


def _finished(store: Store, meta: dict[str, Any]) -> bool:
    now = store.load(meta["id"])
    return not (now and now.get("pending"))


def _settle_stale(store: Store, home: str, older_than: float = SETTLE_AFTER) -> str:
    """Compare saves whose "after" hook hasn't come: denied commands, long or background jobs, older harnesses.

    The command may still be running, so for the first hour this only looks. The save stays, and so does the marker its
    own hook finds it by, which may come at any moment.
    """
    notes = []
    folder, stop = os.path.join(store.path, "pending"), time.monotonic() + 3
    try:
        waiting = [os.path.join(folder, n) for n in os.listdir(folder)]
    except OSError:
        return ""

    def _when(path: str) -> float:
        try:
            with open(path) as f:
                m = store.load(f.read())
            return float(m["time"]) if m and "time" in m else 0.0
        except OSError:
            return 0.0

    waiting.sort(key=_when)
    for p in waiting:
        if time.monotonic() > stop:
            break  # the rest can wait for the next command
        try:
            age = time.time() - os.stat(p).st_mtime
            with open(p) as f:
                sid = f.read()
            meta = store.load(sid)
            if age < (SETTLE_AFTER if meta and meta.get("running") else older_than):
                continue
            early = bool(meta and meta.get("pending")) and time.time() - meta["time"] < STALE_EXPIRE
            if early:
                os.utime(p)  # the next look is a while from now
            else:
                os.unlink(p)
        except OSError:
            continue  # another agent's hook got there first
        if not meta or not meta.get("pending"):
            continue
        try:
            meta.update(late=True, unconfirmed=not meta.get("running"))
            notes.append(_settle(store, meta, home, peek=early))
        except TookTooLong:  # don't run into the same wall with every command
            if not early or not _finished(store, meta):
                _keep_all(store, meta)
            if os.path.exists(p):
                os.unlink(p)
            raise
        except BaseException:
            if not early:
                with open(p, "w") as f:
                    f.write(sid)
            raise
    return "\n".join(n for n in notes if n and not isinstance(n, ForAgent))


def _finish(store: Store, meta: dict[str, Any], home: str) -> dict[str, Any] | None:
    """Stop watching a command that may still be running, because someone wants to undo what it did so far."""
    folder = os.path.join(store.path, "pending")
    for name in os.listdir(folder) if os.path.isdir(folder) else []:
        try:
            with open(os.path.join(folder, name)) as f:
                mine = f.read() == meta["id"]
            if mine:
                os.unlink(os.path.join(folder, name))
        except OSError:
            continue
    note = _settle(store, meta, home)
    if note:
        print(note)
    return store.load(meta["id"])


def cli_command(verb: str = "undo", arg: str = "") -> str:
    """What to type to run this program, wherever it's installed."""
    me = os.path.realpath(__file__)
    link = shutil.which("recoverable")
    if link and os.path.realpath(link) == me:
        program = "recoverable"
    else:
        home = os.path.realpath(os.path.expanduser("~"))
        program = "python3 " + ("~/" + shlex.quote(os.path.relpath(me, home)) if under(me, home) else shlex.quote(me))
    return f"{program} {verb} {arg}".rstrip()


def undo_command(sid: str) -> str:
    return cli_command("undo", sid)


# ---------------------------------------------------------------- command line

def _age(ts: float) -> str:
    s = max(0, time.time() - ts)
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "min")):
        if s >= size:
            n = int(s // size)
            return f"{n} {unit}{'s' if n > 1 and unit != 'min' else ''} ago"
    return "just now"


def _cwd() -> str:
    """The current folder, even if it was deleted a moment ago. "" if nothing says where that was."""
    try:
        return os.path.realpath(os.getcwd())
    except FileNotFoundError:
        path = os.environ.get("PWD", "")
        return os.path.realpath(path) if os.path.isabs(path) else ""


def _nowhere() -> int:
    print("This folder no longer exists. Go to another one with cd first, or pass a save id "
          "(recoverable list --all shows them).", file=sys.stderr)
    return 1


def _here(cwd: str) -> str:
    return Look(cwd, _home_dir(), []).git_root(cwd) or cwd


def _report(store: Store, meta: dict[str, Any], only: list[str] | None = None) -> int:
    done = vault.undo(store, meta, only)
    if done.paths or done.messages:
        count("you", "undone", len(done.paths) + len(done.messages), where=store.path)
    home, cwd = _home_dir(), _cwd()
    if done.paths or done.messages:
        print(f"Restored from {_age(meta['time'])}, before {meta['label'].split(':')[0]}:")
    for m in done.messages:
        print(f"  {m}")
    for p in done.paths[:MAX_SHOWN]:
        print(f"  {display(p, home, cwd)}")
    if len(done.paths) > MAX_SHOWN:
        print(f"  ...and {len(done.paths) - MAX_SHOWN} more")
    for p in done.left[:MAX_SHOWN]:
        print(f"  left alone, it changed since: {display(p, home, cwd)}")
    if done.left:
        print(f"  (to replace one anyway: {undo_command('<file>')})")
    for p in done.problems:
        print(f"recoverable: {p}", file=sys.stderr)
    if done.problems and only is None:  # it counts as undone now, so a plain undo would go on to an older one
        print(f"To try this one again: {undo_command(vault.short_id(meta))}")
    if done.back:
        print(f"Changed your mind? {undo_command(done.back)}")
    return 1 if done.problems else 0


def _changed_since(store: Store, meta: dict[str, Any], cwd: str) -> bool:
    """Say which files a plain undo leaves alone, and how to get the old version anyway."""
    newer, home = vault.left_alone(store, meta), _home_dir()
    if newer:
        path = display(newer[0], home, cwd)
        path = "~/" + shlex.quote(path[2:]) if path.startswith("~/") else shlex.quote(path)
        print(f"{vault.short_id(meta)}  {_age(meta['time'])}  {meta['label']}\n"
              f"Left alone, because it changed since: {', '.join(display(p, home, cwd) for p in newer[:MAX_SHOWN])}\n"
              f"To put the old version back anyway: {undo_command(path)}")
    return bool(newer)


def _versions(store: Store, path: str) -> list[dict[str, Any]]:
    """Saves to look for an older version of this file in, newest first. When the last thing that happened to it was an
    undo, go on from there: starting over would bounce between two versions.
    """
    saves = sorted(store.all(), key=lambda m: -m["time"])
    last = next((m for m in saves if not m.get("pending") and any(
        under(p, path) or under(path, p) for p in vault.touched_paths(m))), {})
    undone = next((m for m in saves if m["id"] == last.get("undid")), None)
    if undone and vault.would_change(store, undone, [path]):
        undone = None  # edited by hand since that undo, so this is a new start
    return [m for m in saves if not m.get("is_undo") and (not undone or m["time"] < undone["time"])]


def cmd_undo(store: Store, what: list[str]) -> int:
    cwd = _cwd()
    note = _settle_stale(store, _home_dir(), older_than=2)
    if note:
        print(note)
    if not what and not cwd:
        return _nowhere()
    if not what:
        here = _here(cwd)
        for m in store.all():
            if m.get("pending") and m.get("told") and vault.in_scope(m, here):
                _finish(store, m, _home_dir())
        for m in store.all():
            if not m["loud"] or m.get("undone") or not vault.in_scope(m, here):
                continue
            if vault.would_change(store, m):
                return _report(store, m)
            if _changed_since(store, m, cwd):
                return 1
        print("Nothing to undo in this folder. `recoverable list --all` shows everything that's saved.")
        return 1
    rc = 0
    for w in what:
        m = store.find(w)
        if m and m.get("pending"):
            m = _finish(store, m, _home_dir())
        if m:
            if vault.would_change(store, m):
                rc |= _report(store, m)
            elif _changed_since(store, m, cwd):
                rc = 1
            else:
                print("Nothing to do: everything in that save is already as it was.")
            continue
        if not cwd and not os.path.isabs(w):
            rc = _nowhere()
            continue
        path = canonical(os.path.join(cwd, w))
        for m in _versions(store, path):
            if vault.would_change(store, m, [path]):
                rc |= _report(store, m, [path])
                break
        else:
            if not os.path.exists(path) and git_out(_here(os.path.dirname(path)), ["ls-files", "--", path]):
                print(f"No saved copy of {w}, but git has it: git restore {shlex.quote(w)}")
            else:
                print(f"No saved copy of {w} that differs from what's there now.")
            rc = 1
    return rc


def cmd_list(store: Store, everything: bool) -> int:
    note = _settle_stale(store, _home_dir(), older_than=2)
    if note:
        print(note)
    cwd = _cwd()
    if not cwd and not everything:
        return _nowhere()
    here, hidden, shown = _here(cwd) if cwd else "", 0, 0
    for m in store.all():
        running = bool(m.get("pending") and m.get("told"))
        if m.get("pending") and not running:
            continue
        if not everything and not ((m["loud"] or running) and vault.in_scope(m, here)):
            hidden += 1
            continue
        shown += 1
        what = m["label"]
        if running:
            what += f": {m['so_far']}  (may still be running)"
        elif not m["loud"]:
            paths = [display(p, _home_dir(), here) for p in vault.touched_paths(m)[:3]]
            others = [x for x in map(_about, m["steps"]) if x][:3]
            what += ": changed " + ", ".join(paths) if paths else ": " + ", ".join(others) if others else ""
        print(f"{vault.short_id(m)}  {_age(m['time']):<12}  {what}{'  (undone)' if m.get('undone') else ''}")
    if not shown:
        print("Nothing has been lost in this folder." if hidden else "Nothing saved yet.")
    if hidden:
        print(f"({hidden} more from other folders and ordinary edits: recoverable list --all)")
    return 0


def _about(s: dict[str, Any]) -> str:
    """A saved commit, branch or stash in a few words. "" for a step about files."""
    at = s.get("sha", "")[:10]
    if s["op"] == "head":
        return f"HEAD at {at} on {vault._branch_name(s['on']) or 'no branch'}"
    if s["op"] == "stash":
        return f"stash {s['message']}"
    return {"branch": f"branch {s.get('name')} at {at}", "push": f"{s.get('remote')}/{s.get('name')} at {at}"}.get(s["op"], "")


def cmd_show(store: Store, sid: str) -> int:
    m = store.find(sid)
    if not m:
        print(f"No save called {sid}.", file=sys.stderr)
        return 1
    print(f"{vault.short_id(m)}  {_age(m['time'])}  {m['label']}")
    for about in filter(None, map(_about, m["steps"])):
        print(f"  {about}")
    for p in vault.touched_paths(m)[:200]:
        print(f"  {display(p, _home_dir())}")
    print(f"Kept in {os.path.join(store.saves_dir, m['id'])}")
    return 0


AGENTS = {"claude": "Claude Code", "codex": "Codex", "antigravity": "Antigravity"}


def read_stats(*paths: str) -> dict[tuple[str, str, str], list[int]]:
    """{(day, agent, what): [times, items]}"""
    out: dict[tuple[str, str, str], list[int]] = collections.defaultdict(lambda: [0, 0])
    for path in paths:
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) == 5 and parts[3].isdigit() and parts[4].isdigit():
                        out[(parts[0], parts[1], parts[2])][0] += int(parts[3])
                        out[(parts[0], parts[1], parts[2])][1] += int(parts[4])
        except OSError:
            continue
    return out


def tidy_stats(path: str) -> None:
    """Fold the tally into one line per day, agent and word once it gets long.

    The result takes the log's place in one step, so nothing counts twice, whatever stops this halfway or does the same
    at the same moment.
    """
    left = path + ".folding"  # what an older version left when it stopped halfway
    try:
        size = os.path.getsize(path) if os.path.exists(path) else 0
        if not os.path.exists(left) and size < 1024 * 1024:
            return
        fd, new = tempfile.mkstemp(prefix=".stats-", dir=os.path.dirname(path))  # only readable by its owner
        mine = new + ".old"
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                if os.path.exists(left):
                    os.rename(left, mine)  # so that no one else adds it too
                f.writelines(f"{d} {a} {w} {n} {k}\n" for (d, a, w), (n, k) in sorted(read_stats(path, mine).items()))
            if size and os.path.getsize(path) != size:
                raise OSError("an agent has just added to it: next time")
            os.replace(new, path)
        except BaseException:
            os.unlink(new)
            if os.path.exists(mine):
                os.rename(mine, left)
            raise
        if os.path.exists(mine):
            os.unlink(mine)
    except OSError:
        pass


def _things(n: int) -> str:
    return f"{n:,} file{'' if n == 1 else 's'}, commit{'' if n == 1 else 's'} or stash{'' if n == 1 else 'es'}"


def cmd_stats(store: Store) -> int:
    path = os.path.join(store.path, "stats.log")
    tidy_stats(path)
    rows = read_stats(path)
    if not rows:
        print("Nothing counted yet. The tally starts with the next shell command an agent runs.")
        return 0
    times: collections.Counter[str] = collections.Counter()
    items: collections.Counter[str] = collections.Counter()
    seen: collections.Counter[str] = collections.Counter()
    for (_, agent, what), (n, k) in rows.items():
        times[what] += n
        items[what] += k
        if what in ("read", "checked"):
            seen[agent] += n

    def line(n: int, one: str, many: str, extra: str = "") -> None:
        print(f"  {n:>7,}  {one if n == 1 else many}{extra}")

    first = time.strptime(min(r[0] for r in rows), "%Y-%m-%d")
    print(f"Since {time.strftime('%d %B %Y', first).lstrip('0')}\n")
    by = ", ".join(f"{name} {seen[a]:,}" for a, name in AGENTS.items())
    line(sum(seen.values()), "shell command", "shell commands", f" ({by})")
    line(times["checked"], "could change files, so work was saved first", "could change files, so work was saved first")
    line(times["lost"], "loss reported", "losses reported", f" ({_things(items['lost'])} in all)" if times["lost"] else "")
    line(times["undone"], "undo", "undos", f" ({_things(items['undone'])} put back)" if times["undone"] else "")
    line(times["asked"] + times["blocked"], "command stopped", "commands stopped")
    line(times["failed"], "time it couldn't protect a command", "times it couldn't protect a command")
    quiet = [name for a, name in AGENTS.items() if not seen[a]]
    if quiet:
        print(f"\nNothing has reached it from {' or '.join(quiet)}. If you use "
              f"{'it' if len(quiet) == 1 else 'them'}, run install.py --check.")
    return 0


def cmd_demo() -> int:
    """A real loss and a real undo, in a throwaway folder. Uses nothing of yours, and says nothing to an agent."""
    top = os.path.realpath(tempfile.mkdtemp(prefix="recoverable-demo-"))
    project, store = os.path.join(top, "project"), Store(os.path.join(top, "store"))
    app, notes = os.path.join(project, "app.py"), os.path.join(project, "notes.txt")
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({f"GIT_{who}_{what}": "demo" for who in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")})

    def sh(command: str) -> None:
        subprocess.run(["sh", "-c", command], cwd=project, env=env, capture_output=True, check=True)

    def show() -> None:
        with open(app, encoding="utf-8") as f:
            edited = "half-finished" in f.read()
        print(f"    app.py     {'has your unfinished edit' if edited else 'back to the last commit, your edit is gone'}")
        print(f"    notes.txt  {'is there' if os.path.exists(notes) else 'is gone'}")

    try:
        os.mkdir(project)
        sh("git init -q . && echo 'print(1)' > app.py && git add app.py && "
           "git -c commit.gpgsign=false -c core.hooksPath=/dev/null commit -qm start")
        sh("echo '# half-finished work' >> app.py && echo 'things to remember' > notes.txt")
        command = "git checkout . && rm notes.txt"
        print("A throwaway project, with work that was never committed:")
        show()
        print(f"\nAn agent decides to start clean:\n\n    $ {command}\n")
        before(command, project, key="demo", home=top, temp_roots=[], store=store)
        sh(command)
        show()
        note = after("demo", home=top, store=store)
        print(f"\nYou'd see this:\n\n    {note.split('. To get')[0]}.\n\nSo you run:\n\n    $ recoverable undo\n")
        done = vault.undo(store, store.all()[0])
        show()
        with open(app, encoding="utf-8") as f:
            worked = not done.problems and "half-finished" in f.read() and os.path.exists(notes)
        print("\nThat was a real loss and a real undo. The throwaway project has been removed." if worked
              else "\nThat didn't work. Please open an issue and include this output.")
        return 0 if worked else 1
    except (OSError, IndexError, subprocess.SubprocessError) as exc:
        print(f"The demo couldn't run here ({exc}). `install.py --check` may say why.", file=sys.stderr)
        return 1
    finally:
        shutil.rmtree(top, ignore_errors=True)


def cmd_check(store: Store, command: str) -> int:
    if harmless(command):
        print("Runs, with nothing saved.")
        return 0
    cwd = _cwd()
    if not cwd:
        return _nowhere()
    dec = before(command, cwd, store=store, keep=False)
    print(dec.reason or "Runs. Saves work first if it could change files; you'd hear about it only if something is lost.")
    return 0 if dec.action == PASS else 2


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="recoverable", description="Get back what a coding agent deleted, overwrote or reset.")
    sub = ap.add_subparsers(dest="cmd", metavar="command")
    p = sub.add_parser("undo", help="undo the last loss here, or a given save or file")
    p.add_argument("what", nargs="*", metavar="save-id or path")
    p = sub.add_parser("list", help="what was lost in this folder")
    p.add_argument("--all", action="store_true", help="every folder, and ordinary edits too")
    p = sub.add_parser("show", help="what a save holds")
    p.add_argument("id")
    sub.add_parser("demo", help="see it lose and restore a throwaway file")
    sub.add_parser("stats", help="how much it has checked, caught and put back")
    p = sub.add_parser("check", help="what the hook would do with a command (nothing is run)")
    p.add_argument("command")
    p = sub.add_parser("clear", help="delete saved copies")
    p.add_argument("id", nargs="?", help="just this one (default: all of them)")
    p.add_argument("--days", type=int, default=0, help="only those older than this many days")
    args = ap.parse_args(argv)
    store = Store()
    if args.cmd == "undo":
        return cmd_undo(store, args.what)
    if args.cmd == "list":
        return cmd_list(store, args.all)
    if args.cmd == "show":
        return cmd_show(store, args.id)
    if args.cmd == "demo":
        return cmd_demo()
    if args.cmd == "stats":
        return cmd_stats(store)
    if args.cmd == "check":
        return cmd_check(store, args.command)
    if args.cmd == "clear" and args.id:
        m = store.find(args.id)
        if not m:
            print(f"No save called {args.id}.", file=sys.stderr)
            return 1
        store.delete(m)
        print(f"Deleted it. {m['label']} can't be undone any more. (Its contents may stay in today's shared store "
              "until other saves expire; `recoverable clear` wipes everything now.)")
        return 0
    if args.cmd == "clear":
        n = store.prune(force=True, days=max(0, args.days))
        print(f"Deleted {n} save{'' if n == 1 else 's'}.")
        return 0
    ap.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
