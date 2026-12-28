"""
Saved copies and undo for `recoverable`.

A "save" is a folder under ~/.local/state/recoverable/saves/ that describes how
things looked just before one shell command ran:

  tree      all uncommitted work in a repository: edits, untracked files, small
            ignored files, and what was staged. Contents go into a private git
            object store next to the saves, never into the repository itself.
  files     plain copies of files or folders (copy-on-write where supported)
  head      which commit and branch were checked out
  branch    where a branch pointed
  push      where a branch on a remote pointed
  stash     a stash entry
  worktree  where a linked worktree lived

After the command, compare.py keeps only what was really lost. The last five
steps are added then. Their commits are copied into the private store as well, so
nothing is written to the repository until someone runs undo: no refs for `git log
--all` to show, or for `git push --mirror` to publish.

Undo never destroys anything either: whatever it is about to overwrite goes into
a new save first, so an undo can itself be undone.
"""

from __future__ import annotations

import ctypes
import errno
import filecmp
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Iterable

from gitstate import (MIB, STRIPPED_GIT_ENV, RepoState, SaveError, _why, git_out, is_secret_name, regen_parts, run_git,
                      skip_secrets, status_entries)
from quick import state_dir as default_dir

MAX_FILES = 100000
MAX_FREE_BYTES = 64 * 1024 * MIB  # instant copies and hard links take no extra space up front
MAX_COPY_BYTES = 200 * MIB     # real byte-for-byte copies
KEEP_LOUD = 300
KEEP_QUIET = 500
QUIET_DAYS = 7
SECRET_HOURS = 24
SAVE_BUDGET = 8.0              # seconds; harness hook timeout is 15
SETTLE_AFTER = 60              # seconds before a save whose "after" hook never came is compared anyway
KEPT = ("--branches", "--remotes", "--tags")  # what git itself holds on to
# Where people fetch pull requests to. Other refs could be some tool's hidden snapshots.
PULLS = ("refs/pull", "refs/pulls", "refs/pr", "refs/prs", "refs/review", "refs/reviews", "refs/merge-requests", "refs/changes")
LOCAL_HISTORY = 16 * MIB       # commits that were never pushed can be rewritten too, so up to this much goes along
ID_RE = re.compile(r"^\d{8}-\d{6}-([0-9a-f]{6})$")


class UndoError(Exception):
    """An undo could not be applied safely."""


# ---------------------------------------------------------------- copying

def _make_cloner() -> Any:
    """Return clone(src, dst) -> bool using copy-on-write, or None if unsupported."""
    try:
        if sys.platform == "darwin":
            fn = ctypes.CDLL(None, use_errno=True).clonefile
            fn.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32]
            fn.restype = ctypes.c_int
            return lambda s, d: fn(os.fsencode(s), os.fsencode(d), 1) == 0  # 1 = CLONE_NOFOLLOW
        if sys.platform.startswith("linux"):
            import fcntl

            def clone(s: str, d: str) -> bool:
                try:
                    with open(s, "rb") as fs, open(d, "wb") as fd:
                        fcntl.ioctl(fd.fileno(), 0x40049409, fs.fileno())  # FICLONE
                    shutil.copystat(s, d)
                    return True
                except OSError:
                    try:
                        os.unlink(d)
                    except OSError:
                        pass
                    return False
            return clone
    except Exception:
        pass
    return None


class Copier:
    def __init__(self, deadline: float | None = None):
        self.clone = _make_cloner()
        self.deadline = deadline
        self.files = 0
        self.bytes = 0
        self.copied = 0  # bytes that needed a real copy
        self.linked: dict[str, list[int]] = {}  # path inside the entry -> [size, mtime] of files kept as hard links
        self.no_secrets = skip_secrets()
        self.left_secrets = False  # came across one, and left it out

    def _check(self, link: bool = False) -> None:
        if self.files > MAX_FILES:
            raise SaveError(f"more than {MAX_FILES} files")
        if self.bytes > (MAX_FREE_BYTES if self.clone or link else MAX_COPY_BYTES) or self.copied > MAX_COPY_BYTES:
            raise SaveError("too big to copy")
        if self.deadline is not None and time.monotonic() > self.deadline:
            raise SaveError("copying took too long")

    def measure(self, src: str, skip: set[str], link: bool = False) -> None:
        """Fail early on huge folders instead of after copying half of them. Adds secrets nobody wants copied to `skip`."""
        stack = [src]
        while stack:
            p = stack.pop()
            if p in skip:
                continue
            try:
                st = os.lstat(p)
                if stat.S_ISDIR(st.st_mode):
                    stack.extend(e.path for e in os.scandir(p))
                    continue
            except OSError as exc:
                raise SaveError(f"couldn't read {os.path.basename(p)} ({exc.strerror})")
            if self.no_secrets and is_secret_name(os.path.basename(p)):
                skip.add(p)
                self.left_secrets = True
                continue
            self.files += 1
            self.bytes += st.st_size
            self._check(link)

    def copy(self, src: str, dst: str, skip: set[str], dirmodes: dict[str, int], rel: str = "", *,
             link: bool = False) -> None:
        """Copy instantly where the disk can. With `link`, fall back to a hard link: a second name for the same
        file, free and instant on any disk. It survives the file being deleted or replaced, though not being
        written to in place, so it's for files in danger of deletion and for ones too big to copy every time.
        """
        st = os.lstat(src)
        if stat.S_ISLNK(st.st_mode):
            os.symlink(os.readlink(src), dst)
        elif stat.S_ISDIR(st.st_mode):
            if not any(under(x, src) for x in skip) and self.clone and sys.platform == "darwin" and self.clone(src, dst):
                return  # APFS copies a whole folder in one go, modes included
            os.mkdir(dst, 0o700)
            dirmodes[rel] = stat.S_IMODE(st.st_mode)
            for e in sorted(os.listdir(src)):
                child = os.path.join(src, e)
                if child not in skip:
                    self.copy(child, os.path.join(dst, e), skip, dirmodes, f"{rel}/{e}" if rel else e, link=link)
        elif stat.S_ISREG(st.st_mode):
            if self.clone and self.clone(src, dst):
                return
            self.clone = None
            if link and not is_secret_name(os.path.basename(src)):
                try:
                    os.link(src, dst, follow_symlinks=False)
                    self.linked[rel] = [st.st_size, st.st_mtime_ns]
                    return
                except OSError:
                    pass  # the store is on another disk, or the filesystem has no hard links
            self.copied += st.st_size
            self._check(link)
            shutil.copy2(src, dst, follow_symlinks=False)
        # sockets, pipes and devices hold no data worth keeping


def _beside(path: str) -> str:
    """A temporary name in the same folder. Not made from the file's own name, which may be as long as names can be."""
    return os.path.join(os.path.dirname(path), ".recoverable-" + secrets.token_hex(4))


def _put_back(src: str, dst: str) -> bool:
    """Copy a saved file back. True if there was only room to hand over the saved file itself."""
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp, shared = _beside(dst), False
    if os.path.islink(src):
        os.symlink(os.readlink(src), tmp)
    else:
        clone = _make_cloner() if os.path.getsize(src) > MIB else None
        if not (clone and clone(src, tmp)):
            try:
                shutil.copy2(src, tmp)
            except OSError as exc:
                if os.path.lexists(tmp):
                    os.unlink(tmp)
                if exc.errno != errno.ENOSPC:
                    raise
                os.link(src, tmp)
                shared = True
    os.replace(tmp, dst)
    return shared


def _same(a: str, b: str) -> bool:
    try:
        if os.path.islink(a) or os.path.islink(b):
            return os.path.islink(a) and os.path.islink(b) and os.readlink(a) == os.readlink(b)
        if os.path.isdir(a) or os.path.isdir(b):
            return os.path.isdir(a) and os.path.isdir(b)
        return (
            stat.S_IMODE(os.stat(a).st_mode) == stat.S_IMODE(os.stat(b).st_mode)
            and filecmp.cmp(a, b, shallow=False)
        )
    except OSError:
        return False


def _same_bytes(a: str, b: str) -> bool:
    try:
        return os.path.isfile(a) and os.path.isfile(b) and filecmp.cmp(a, b, shallow=False)
    except OSError:
        return False


def _rmtree(p: str) -> None:
    def fix(fn: Any, path: str, _exc: Any) -> None:
        try:
            os.chmod(os.path.dirname(path), 0o700)
            if os.path.isdir(path) and not os.path.islink(path):  # a file may be a hard link to the real one
                os.chmod(path, 0o700)
            fn(path)
        except OSError:
            pass
    if sys.version_info >= (3, 12):
        shutil.rmtree(p, onexc=fix)
    else:
        shutil.rmtree(p, onerror=fix)


def _inside(folder: str) -> list[str]:
    """The paths in a folder, if it's there."""
    try:
        return [os.path.join(folder, n) for n in os.listdir(folder)]
    except OSError:
        return []


def identity(p: str) -> list[int] | None:
    """[disk, inode, size]: the same for a file that was only moved."""
    try:
        st = os.lstat(p)
        return [st.st_dev, st.st_ino, st.st_size]
    except OSError:
        return None


def tree_size(p: str) -> int:
    try:
        if os.path.islink(p) or not os.path.isdir(p):
            return os.lstat(p).st_size
        return sum(tree_size(e.path) for e in os.scandir(p))
    except OSError:
        return 0


def under(p: str, root: str) -> bool:
    return p == root or p.startswith(root.rstrip("/") + "/")


class Links:
    """Finds folders below `top` that are symlinks now. Saved paths never led through one, so whatever is behind
    it belongs to someone else: undo must not read, write or delete there.
    """

    def __init__(self, top: str):
        self.top = top.rstrip("/")
        self._known: dict[str, str | None] = {}

    def above(self, path: str) -> str | None:
        """The topmost such folder on the way to `path`."""
        d = os.path.dirname(path)
        if d == "/" or len(d) <= len(self.top) or not under(d, self.top or "/"):
            return None
        if d not in self._known:
            self._known[d] = self.above(d) or (d if os.path.islink(d) else None)
        return self._known[d]

    def forget(self) -> None:
        self._known.clear()


# ---------------------------------------------------------------- store

def _env_int(name: str, default: int) -> int:
    try:
        v = int(os.environ.get(name, ""))
        return v if v >= 0 else default
    except ValueError:
        return default


class Store:
    def __init__(self, path: str | None = None):
        self.path = path or default_dir()
        self.saves_dir = os.path.join(self.path, "saves")

    def ids(self) -> list[str]:
        """Newest first."""
        try:
            names = [n for n in os.listdir(self.saves_dir) if ID_RE.match(n)]
        except OSError:
            return []
        return sorted(names, key=lambda n: (n[:15], self._mtime(n)), reverse=True)

    def _mtime(self, sid: str) -> float:
        try:
            return os.stat(os.path.join(self.saves_dir, sid, "meta.json")).st_mtime
        except OSError:
            return 0.0

    def load(self, sid: str) -> dict[str, Any] | None:
        try:
            with open(os.path.join(self.saves_dir, sid, "meta.json"), encoding="utf-8",
                      errors="surrogateescape") as f:
                m = json.load(f)
            return m if isinstance(m, dict) and isinstance(m.get("steps"), list) else None
        except (OSError, ValueError):
            return None

    def all(self) -> list[dict[str, Any]]:
        return [m for m in (self.load(i) for i in self.ids()) if m]

    def alongside(self, meta: dict[str, Any]) -> list[dict[str, Any]]:
        """Saves of commands that were running at the same time as this one. In the same session that takes one that was
        left running in the background: otherwise a waiting save there is of a command nobody allowed. That one sees them
        all, so it isn't blamed for what they did.
        """
        out = []
        for sid in self.ids()[:40]:
            m = self.load(sid) if sid != meta["id"] else None
            if not m:
                continue
            same = m.get("session", "") == meta.get("session", "")
            behind = meta.get("late") or any(x.get("running") or x.get("background") for x in (m, meta))
            if (not same or behind) and (time.time() - m["time"] < 600 if m.get("pending") else m.get("settled", 0) >= meta["time"]):
                out.append(m)
        return out

    def put_away(self, meta: dict[str, Any], files: dict[str, tuple[str, bool]]) -> None:
        """Note files this command moved elsewhere, for others that would think their own command lost them."""
        folder = os.path.join(self.path, "put-away")
        try:
            os.makedirs(folder, mode=0o700, exist_ok=True)
            tmp = os.path.join(folder, "." + meta["id"])
            with open(tmp, "w", encoding="utf-8", errors="surrogateescape") as f:
                json.dump({"id": meta["id"], "files": files}, f)
            os.replace(tmp, os.path.join(folder, meta["id"]))
        except OSError:
            pass

    def put_away_since(self, meta: dict[str, Any]) -> dict[str, list[Any]]:
        """{path: [content id, certain]} for what others moved elsewhere while this command ran."""
        folder, out = os.path.join(self.path, "put-away"), {}
        for name in os.listdir(folder) if os.path.isdir(folder) else []:
            try:
                if os.stat(os.path.join(folder, name)).st_mtime >= meta["time"]:
                    with open(os.path.join(folder, name), encoding="utf-8", errors="surrogateescape") as f:
                        note = json.load(f)
                    if note["id"] != meta["id"]:
                        out.update(note["files"])
            except (OSError, ValueError, KeyError):
                continue
        return out

    def find(self, key: str) -> dict[str, Any] | None:
        for sid in self.ids():
            if sid == key or sid.endswith("-" + key):
                return self.load(sid)
        return None

    def odb(self, root: str) -> tuple[str, str]:
        """Today's private object store for a repository: (key, path). One per day, so expiry is just a delete."""
        key = f"{hashlib.sha1(os.fsencode(root)).hexdigest()[:16]}/{time.strftime('%Y%m%d')}"
        path = self.odb_path(key)
        try:
            os.makedirs(self.path, mode=0o700, exist_ok=True)
            os.chmod(self.path, 0o700)
            os.makedirs(path, mode=0o700, exist_ok=True)
        except OSError as exc:
            raise SaveError(f"can't write to {self.path} ({exc.strerror})")
        return key, path

    def odb_path(self, key: str) -> str:
        return os.path.join(self.path, "git", key)

    def all_odbs(self, key: str) -> str:
        """Every day's store for the same repository, this one first, the way git wants them."""
        top = os.path.dirname(self.odb_path(key))
        days = [d for d in sorted(os.listdir(top), reverse=True) if os.path.isdir(os.path.join(top, d))] if os.path.isdir(top) else []
        return os.pathsep.join(dict.fromkeys([self.odb_path(key), *(os.path.join(top, d) for d in days)]))

    def hold(self, root: str, commits: list[str], key: str, deadline: float | None = None, *, live: bool = False) -> bool:
        """Copy commits git may soon clean up, along with the unpushed history below them: that can be rewritten and
        cleaned up later. False if secrets were left out. With `live`, a branch still leads to them: then it's all of
        that or nothing, because leaving out what's on a branch would leave out everything.
        """
        odb = self.odb_path(key)
        listed = os.path.join(odb, "complete")  # commits that are in here with all of their history
        try:
            with open(listed, encoding="ascii") as f:
                below = ["--remotes", "--tags", *f.read().split()[-200:]]
        except OSError:
            below = ["--remotes", "--tags"]
        size = git_out(root, ["rev-list", "--objects", "--missing=allow-any", "--disk-usage", *commits, "--not", *below],
                       env={"GIT_ALTERNATE_OBJECT_DIRECTORIES": odb, "GIT_NO_LAZY_FETCH": "1"}, timeout=2, deadline=deadline)
        if size is None or not size.isdigit() or int(size) > (MAX_COPY_BYTES if live else LOCAL_HISTORY):
            if live:
                raise SaveError("too big to copy")
            return copy_objects(root, commits, odb, odb, deadline)
        whole = copy_objects(root, commits, odb, odb, deadline, below)
        if whole:
            with open(listed, "a", encoding="ascii") as f:
                f.write("\n".join(commits) + "\n")
        return whole

    def hold_files(self, step: dict[str, Any], scope: Iterable[str], deadline: float | None = None) -> None:
        """The same for files. Saving them skipped what git had already, but git may only have it until it cleans up:
        staged versions, a popped stash, a dropped commit. Secrets stay out: what's in here isn't deleted after a day.
        """
        mine, root, odb = set(scope), step["root"], self.odb_path(step["odb"])
        env = {"GIT_ALTERNATE_OBJECT_DIRECTORIES": odb}
        want = {step["raw"][p][1] for p in mine if p in step["raw"]} | {step["tree"], step["index"] or step["tree"]}
        staged = [p for p in step["staged"] if p in mine and not is_secret_name(os.path.basename(p))]
        if staged and step["index"]:
            want |= {v[1] for v in ls_tree(root, step["index"], staged, env).values() if v[0] != "160000"}

        dirs = sorted({os.path.dirname(p) for p in mine} - {""})
        for tree in {step["tree"], step["index"]} - {None}:
            for k in range(0, len(dirs), 500):
                # -t lists the folders above each one as well: git needs them all to find a file.
                rows = git_out(root, ["ls-tree", "-d", "-t", "--full-tree", tree, "--", *dirs[k:k + 500]],
                               env={**env, "GIT_LITERAL_PATHSPECS": "1"}, deadline=deadline) or ""
                want |= {x.split()[2] for x in rows.splitlines() if " tree " in x}
        # Most of it was written there when it was saved. Look without the repository's help, and add only what isn't.
        rows = git_out(root, ["cat-file", "--batch-check"], input_text="\n".join(sorted(want)) + "\n",
                       env={"GIT_OBJECT_DIRECTORY": odb}, deadline=deadline) or ""
        absent = [x.split()[0] for x in rows.splitlines() if x.endswith(" missing")]
        if absent:
            _pack(root, "\n".join(absent) + "\n", odb, odb, deadline)

    def note(self, root: str, name: str) -> None:
        """Remember when something was last so for a repository: that it was slow, or that a warning was given."""
        p = os.path.join(self.path, "git", hashlib.sha1(os.fsencode(root)).hexdigest()[:16], name)
        try:
            os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
            with open(p, "w"):
                pass
        except OSError:
            pass

    def note_age(self, root: str, name: str) -> float:
        p = os.path.join(self.path, "git", hashlib.sha1(os.fsencode(root)).hexdigest()[:16], name)
        try:
            return time.time() - os.stat(p).st_mtime
        except OSError:
            return float("inf")

    def pend(self, key: str, sid: str | None = None) -> str | None:
        """Remember, or look up and forget, the save made just before a tool call."""
        p = os.path.join(self.path, "pending", hashlib.sha1(key.encode("utf-8", "replace")).hexdigest())
        try:
            if sid is not None:
                os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
                with open(p, "w") as f:
                    f.write(sid)
                return sid
            with open(p) as f:
                sid = f.read()
            os.unlink(p)
            return sid
        except OSError:
            return None

    def pending_for(self, key: str) -> float:
        """Seconds since the save for this tool call was made."""
        p = os.path.join(self.path, "pending", hashlib.sha1(key.encode("utf-8", "replace")).hexdigest())
        try:
            return time.time() - os.stat(p).st_mtime
        except OSError:
            return 0.0

    def write_meta(self, folder: str, meta: dict[str, Any]) -> None:
        tmp = os.path.join(folder, ".meta.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape") as f:
            json.dump(meta, f, ensure_ascii=False)
        os.replace(tmp, os.path.join(folder, "meta.json"))

    def delete(self, meta: dict[str, Any]) -> None:
        _rmtree(os.path.join(self.saves_dir, meta["id"]))

    def prune(self, *, force: bool = False, days: int | None = None, keep_id: str | None = None) -> int:
        """Drop old saves. Runs at most hourly unless forced."""
        stamp = os.path.join(self.path, ".pruned")
        try:
            if not force and time.time() - os.stat(stamp).st_mtime < 3600:
                return 0
        except OSError:
            pass
        try:
            with open(stamp, "w"):
                pass
        except OSError:
            return 0
        everything = days == 0
        if days is None:
            days = _env_int("RECOVERABLE_KEEP_DAYS", 30)
        now, gone = time.time(), 0
        loud = quiet = 0
        kept: list[dict[str, Any]] = []
        for m in self.all():
            loud, quiet = loud + bool(m.get("loud")), quiet + (not m.get("loud"))
            age = now - m.get("time", 0)
            limit = days if m.get("loud") else min(days, QUIET_DAYS)
            crowded = age >= 86400 and (loud > KEEP_LOUD if m.get("loud") else quiet > KEEP_QUIET)
            if m["id"] != keep_id and (crowded or age >= limit * 86400):
                self.delete(m)
                gone += 1
                continue
            if age > SECRET_HOURS * 3600:
                try:
                    self._forget_secrets(m)
                except OSError:
                    pass  # next time, then
            kept.append(m)
        # From here on other agents' hooks may be adding and removing files too, so any of these can vanish.
        for name, keep in (("put-away", 1), ("made", QUIET_DAYS)):
            for p in _inside(os.path.join(self.path, name)):
                try:
                    if everything or now - os.stat(p).st_mtime > keep * 86400:
                        os.unlink(p)
                except OSError:
                    continue
        # Object stores go once no save needs them.
        used = {s["odb"] for m in kept for s in m["steps"] if s.get("odb")}
        weight: dict[str, int] = {}
        for repo in _inside(os.path.join(self.path, "git")):
            for p in _inside(repo):
                day = os.path.basename(p)
                key = f"{os.path.basename(repo)}/{day}"
                if not os.path.isdir(p):
                    if everything:
                        try:
                            os.unlink(p)
                        except OSError:
                            continue
                elif key not in used and (everything or day != time.strftime("%Y%m%d")):
                    _rmtree(p)
                else:
                    weight[key] = tree_size(p)
        # Over the size limit: drop the heaviest first. The last day is safe unless the disk is filling up.
        disk = shutil.disk_usage(self.path)
        short = disk.free < min(5 * 1024 * MIB, disk.total // 10)
        room = _env_int("RECOVERABLE_MAX_MB", 2048) * MIB - sum(weight.values())
        size = sum(m.get("bytes", 0) for m in kept)
        for m in sorted(kept, key=lambda m: (now - m["time"] < 86400, -m.get("bytes", 0))):
            if size <= room or (now - m["time"] < 86400 and not short):
                break
            if m["id"] != keep_id and m.get("bytes", 0) > MIB:
                size -= m["bytes"]
                self.delete(m)
                gone += 1
        # Still too much? Then whole days go, oldest first, but never the last one.
        for key in sorted(weight, key=lambda k: k.rsplit("/", 1)[-1]):
            if size <= room or key.rsplit("/", 1)[-1] >= time.strftime("%Y%m%d", time.localtime(now - 86400)):
                break
            for m in kept:
                if m["id"] != keep_id and any(s.get("odb") == key for s in m["steps"]):
                    self.delete(m)
                    gone += 1
            _rmtree(self.odb_path(key))
            room += weight[key]
        for p in _inside(self.saves_dir):
            try:
                if os.path.basename(p).startswith(".tmp-") and (everything or now - os.lstat(p).st_mtime > 3600):
                    _rmtree(p)
            except OSError:
                continue
        return gone

    def _forget_secrets(self, m: dict[str, Any]) -> None:
        if m.get("secrets_cleared"):
            return
        folder = os.path.join(self.saves_dir, m["id"])
        for s in m["steps"]:
            if s["op"] != "files":
                continue
            for e in list(s["entries"]):
                at = os.path.join(folder, e["at"])
                if is_secret_name(os.path.basename(e["path"])):
                    if os.path.isdir(at) and not os.path.islink(at):
                        _rmtree(at)
                    elif os.path.lexists(at):
                        os.unlink(at)
                    s["entries"].remove(e)
                    continue
                for top, _, files in os.walk(at) if not os.path.islink(at) else []:  # a link leads to the real folder
                    found = [f for f in files if is_secret_name(f)]
                    mode = stat.S_IMODE(os.stat(top).st_mode)
                    locked = found and not mode & 0o200
                    if locked:
                        os.chmod(top, mode | 0o200)
                    try:
                        for f in found:
                            os.unlink(os.path.join(top, f))
                    finally:
                        if locked:
                            os.chmod(top, mode)
        m["secrets_cleared"] = True
        self.write_meta(folder, m)


def copy_objects(root: str, commits: list[str], store: str, into: str, deadline: float | None = None,
                 below: Iterable[str] = KEPT) -> bool:
    """Pack `commits`, down to `below`, into the object folder `into`. False if secrets were left out."""
    r = run_git(root, ["rev-list", "--objects", "--missing=allow-any", *commits, "--not", *below],
                env={"GIT_ALTERNATE_OBJECT_DIRECTORIES": store, "GIT_NO_LAZY_FETCH": "1"}, timeout=8, deadline=deadline)
    if r is None or r.returncode != 0:
        raise SaveError(_why(r))
    every = r.stdout.splitlines()
    rows = [x for x in every if not is_secret_name(x.partition(" ")[2].rsplit("/", 1)[-1])] if skip_secrets() else every
    if rows:
        _pack(root, "\n".join(rows) + "\n", store, into, deadline)
    return len(rows) == len(every)


def _pack(root: str, rows: str, store: str, into: str, deadline: float | None) -> None:
    try:
        os.makedirs(os.path.join(into, "pack"), mode=0o700, exist_ok=True)
    except OSError as exc:
        raise SaveError(f"can't write to {into} ({exc.strerror})")
    r = run_git(root, ["pack-objects", "-q", "--non-empty", os.path.join(into, "pack", "pack")], input_text=rows,
                env={"GIT_ALTERNATE_OBJECT_DIRECTORIES": store, "GIT_NO_LAZY_FETCH": "1"}, timeout=8, deadline=deadline)
    if r is None or r.returncode != 0:
        raise SaveError(_why(r))


def bring_back(store: Store, s: dict[str, Any]) -> None:
    """Give the repository a saved commit again, in case git has cleaned it up since."""
    def complete() -> bool:
        r = run_git(s["root"], ["rev-list", "--objects", "--quiet", "--exclude-promisor-objects", s["sha"], "--not", *KEPT],
                    env={"GIT_NO_LAZY_FETCH": "1"}, timeout=30)
        return r is not None and r.returncode == 0

    if complete():
        return
    objects = git_out(s["root"], ["rev-parse", "--path-format=absolute", "--git-path", "objects"])
    if objects:
        try:
            copy_objects(s["root"], [s["sha"]], store.all_odbs(s["odb"]), objects)
        except SaveError:
            pass
    if not complete():
        why = ("it holds secret files, which RECOVERABLE_SKIP_SECRETS kept out of the copy, and git has cleaned up the original"
               if s.get("stripped") else "git has cleaned up something it needs")
        raise UndoError(f"commit {s['sha'][:10]} can't be brought back: {why}")


class Save:
    """Collects steps, then becomes visible all at once in commit()."""

    def __init__(self, store: Store, label: str, cwd: str, deadline: float | None = None):
        self.store = store
        self.id = time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(3)
        self.tmp = os.path.join(store.saves_dir, ".tmp-" + self.id)
        self.deadline = deadline
        self.meta: dict[str, Any] = {
            "v": 1, "id": self.id, "time": time.time(), "label": label, "cwd": cwd,
            "loud": False, "steps": [], "bytes": 0,
        }
        self.copier = Copier(deadline)
        self.captured: set[str] = set()
        self.doomed: set[str] = set()   # paths the command deletes by name
        self.odb = ""                   # which private object store commits go into (default: today's)
        self._n = 0
        self._made = False

    def _folder(self) -> str:
        if not self._made:
            try:
                os.makedirs(self.store.saves_dir, mode=0o700, exist_ok=True)
                os.chmod(self.store.path, 0o700)
                os.mkdir(self.tmp, 0o700)
            except OSError as exc:
                raise SaveError(f"can't write to {self.store.path} ({exc.strerror})")
            self._made = True
        return self.tmp

    def _add_commit(self, op: str, root: str, sha: str, **more: Any) -> None:
        """A step that needs a commit git no longer has a name for."""
        odb = self.odb or self.store.odb(root)[0]
        try:
            if not self.store.hold(root, [sha], odb, self.deadline):
                more["stripped"] = True
        except (SaveError, OSError):
            pass  # too much to copy in time: git itself still keeps it for about two weeks
        self.meta["steps"].append({"op": op, "root": root, "odb": odb, "sha": sha, **more})

    def add_files(self, paths: Iterable[str], skip: Iterable[str] = (), *, link: bool = False) -> None:
        skipset = set(skip)
        have = [e["path"] for s in self.meta["steps"] if s["op"] == "files" for e in s["entries"]]
        todo: list[str] = []
        for p in sorted(set(paths)):
            # A path inside a folder that's being copied is covered, unless it sits in a part that's skipped.
            covered = any(under(p, q) and not any(under(p, x) and under(x, q) for x in skipset) for q in have + todo)
            if os.path.lexists(p) and not covered:
                todo.append(p)
        if not todo:
            return
        folder = self._folder()
        self.copier.left_secrets = False
        before = (self.copier.files, self.copier.bytes, self.copier.copied)
        try:
            for p in todo:
                self.copier.measure(p, skipset, link)
        except SaveError:  # one file that's too big shouldn't use up the room for others
            self.copier.files, self.copier.bytes, self.copier.copied = before
            raise
        if self.copier.left_secrets and self.meta.get("is_undo"):
            raise SaveError("RECOVERABLE_SKIP_SECRETS is set, and there are secrets in the way")
        todo = [p for p in todo if p not in skipset]
        if not todo:
            return
        entries = []
        for p in todo:
            at = f"f{self._n}"
            self._n += 1
            dirmodes: dict[str, int] = {}
            self.copier.linked = {}
            try:
                self.copier.copy(p, os.path.join(folder, at), skipset, dirmodes, link=link)
            except OSError as exc:
                raise SaveError(f"couldn't copy {os.path.basename(p)} ({exc.strerror or exc})")
            e: dict[str, Any] = {"path": p, "at": at, "dir": os.path.isdir(p) and not os.path.islink(p)}
            if dirmodes:
                e["modes"] = dirmodes
            if self.copier.linked:
                e["linked"] = self.copier.linked
            entries.append(e)
        self.meta["steps"].append({"op": "files", "entries": entries})

    def guard(self, paths: Iterable[str]) -> None:
        """Copy files that undo is about to replace, unless add_repo() already recorded how they were."""
        self.add_files([p for p in paths if not any(under(p, r) for r in self.captured)], link=True)

    def add_repo(self, root: str, *, light: bool = False) -> RepoState:
        """All uncommitted work in `root`, plus where its branches and stashes point."""
        key, odb = self.store.odb(root)
        with ThreadPoolExecutor(1) as pool:
            refs = pool.submit(read_refs, root, self.deadline)
            st = RepoState(root, odb, self.deadline, light=light)
        self.meta["steps"].append({
            "op": "tree", "root": root, "odb": key, "tree": st.tree, "index": st.index, "raw": st.raw,
            "gone": st.gone, "staged": st.staged, "ignored": st.ignored, "whole": st.whole, "filtered": st.filtered,
            "unmerged": st.unmerged, "scope": None, "refs": refs.result(),
            "gitid": _git_id(root),
        })
        if os.path.isfile(os.path.join(root, ".git")) and not refs.result()["common"]:  # a submodule
            with open(os.path.join(root, ".git"), encoding="utf-8", errors="surrogateescape") as f:
                self.meta["steps"][-1]["gitfile"] = f.read()
        uncopied = [os.path.join(root, p) for p in st.overflow]
        written = {p for p in self.meta.get("named", []) if not any(under(p, d) for d in self.doomed)}
        big = [os.path.join(root, p) for p in st.left_out]
        # A big file the command names may be written to in place, which a hard link wouldn't survive.
        for group, link in (([os.path.join(root, p) for p in st.secrets] + [p for p in big if p in written], False),
                            ([p for p in big if p not in written], True)):
            try:
                self.add_files(group, link=link)
            except SaveError:
                for p in group:
                    try:
                        self.add_files([p], link=True)
                    except SaveError:
                        uncopied.append(p)
        if uncopied:
            rels = {p: os.path.relpath(p, root) for p in uncopied}  # nobody misses build output that git ignores
            self.meta["uncopied"] = self.meta.get("uncopied", []) + [
                p for p, rel in rels.items() if rel in st.wanted or not regen_parts(rel)]
        else:
            self.captured.add(root)
        return st

    def add_head_at(self, root: str, sha: str, on: str | None, now: str | None = None,
                    now_on: str | None = None) -> None:
        self._add_commit("head", root, sha, on=on, now=now, now_on=now_on)  # now: where the command left it

    def add_branch(self, root: str, name: str, sha: str, now: str | None = None) -> None:
        self._add_commit("branch", root, sha, name=name, now=now)

    def add_push(self, root: str, remote: str, name: str, sha: str, now: str | None) -> None:
        self._add_commit("push", root, sha, remote=remote, name=name, now=now)

    def add_stash(self, root: str, sha: str, message: str) -> None:
        self._add_commit("stash", root, sha, message=message)

    def add_worktree(self, root: str, path: str, sha: str, on: str | None) -> None:
        self._add_commit("worktree", root, sha, on=on, path=path)

    def commit(self) -> dict[str, Any] | None:
        if not self.meta["steps"]:
            self.abort()
            return None
        self.meta["bytes"] = self.copier.bytes
        try:
            folder = self._folder()
            self.store.write_meta(folder, self.meta)
            os.rename(folder, os.path.join(self.store.saves_dir, self.id))
        except (OSError, SaveError) as exc:
            self.abort()
            raise SaveError(f"couldn't write the save ({exc})")
        try:
            self.store.prune(force=self.copier.bytes > 100 * MIB, keep_id=self.id)
        except OSError:
            pass  # the save itself is safe, and tidying up can wait
        return self.meta

    def abort(self) -> None:
        self.meta["steps"] = []
        if self._made:
            _rmtree(self.tmp)
            self._made = False


# ---------------------------------------------------------------- describe

def short_id(meta: dict[str, Any]) -> str:
    return meta["id"].rsplit("-", 1)[-1]


def touched_paths(meta: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for s in meta["steps"]:
        if s["op"] == "files":
            out += [e["path"] for e in s["entries"]]
        elif s["op"] == "tree":
            out += [os.path.join(s["root"], p) for p in (s["scope"] if s["scope"] is not None else s["raw"])]
        elif s["op"] == "worktree":
            out.append(s["path"])
    return out


def in_scope(meta: dict[str, Any], where: str) -> bool:
    """Is this save about `where` (a repo root or folder)?"""
    spots = {meta["cwd"]} | {s["root"] for s in meta["steps"] if s.get("root")}
    spots |= {p.rstrip("/") for p in touched_paths(meta)[:50]}
    return any(under(x, where) for x in spots)


# ---------------------------------------------------------------- undo

def _want(path: str, only: list[str] | None) -> bool:
    return only is None or any(under(path, o) for o in only)


def _clear_way(target: str, save: Save, links: Links) -> None:
    """Make room for writing `target`: a folder in its place, or a file or a link where a parent folder goes."""
    link = links.above(target)
    if link:
        save.add_files([link])
        os.unlink(link)
        links.forget()
    if os.path.isdir(target) and not os.path.islink(target):
        save.add_files([target])
        _rmtree(target)
    parent = os.path.dirname(target)
    while parent and parent != "/" and not os.path.isdir(parent):
        if os.path.lexists(parent):
            save.add_files([parent])
            os.unlink(parent)
            break
        parent = os.path.dirname(parent)


def _top(meta: dict[str, Any], path: str) -> str:
    """The folder a saved path belongs to: its repository, or where the command ran."""
    return max((t for t in [meta["cwd"], *meta.get("tops", [])] if under(path, t) and path != t), key=len, default="")


def _file_changes(store: Store, meta: dict[str, Any], step: dict[str, Any], only: list[str] | None, left: list[str] | None = None,
                  spoiled: list[str] | None = None, later: set[str] | None = None) -> list[tuple[str, str, int | None]]:
    """(stored copy, destination, folder mode) for everything that is missing or different now.

    Fills `left` with files that changed since the command, and `spoiled` with copies that no longer hold what they did.
    `later` names the files that changed since, if that was worked out before.
    """
    out: list[tuple[str, str, int | None]] = []
    base = os.path.join(store.saves_dir, meta["id"])
    for e in step["entries"]:
        links = Links(_top(meta, e["path"]))
        stack = [("", os.path.join(base, e["at"]), e["path"])]
        while stack:
            rel, s, d = stack.pop()
            wanted = _want(d, only)
            if os.path.isdir(s) and not os.path.islink(s):
                if wanted and (links.above(d) or not os.path.isdir(d) or os.path.islink(d)):
                    out.append((s, d, e.get("modes", {}).get(rel) or stat.S_IMODE(os.stat(s).st_mode)))
                if wanted or any(under(o, d) for o in only or []):
                    stack += [(f"{rel}/{n}" if rel else n, os.path.join(s, n), os.path.join(d, n))
                              for n in os.listdir(s)]
            elif wanted and os.path.lexists(s) and (links.above(d) or not _same(s, d)):
                st = os.lstat(s)
                if rel in e.get("linked", {}) and e["linked"][rel] != [st.st_size, st.st_mtime_ns]:
                    if spoiled is not None:
                        spoiled.append(d)
                    continue
                if only is None and "after" in e and os.path.isfile(d) and not links.above(d):
                    st = os.lstat(d)
                    if d in later if later is not None else e["after"].get(rel) != [st.st_size, st.st_mtime_ns]:
                        if left is not None:
                            left.append(d)
                        continue  # written since the command: leave it alone
                out.append((s, d, None))
    return sorted(out, key=lambda x: x[1])


def ls_tree(root: str, tree: str, paths: list[str] | None = None,
            env: dict[str, str] | None = None) -> dict[str, tuple[str, str]]:
    """{path: (mode, object id)} for a commit or tree, optionally limited to literal paths."""
    out: dict[str, tuple[str, str]] = {}
    chunks: list[list[str]] = [[]] if paths is None else [paths[i:i + 500] for i in range(0, len(paths), 500)]
    for c in chunks:
        txt = git_out(root, ["ls-tree", "-r", "-z", "--full-tree", tree] + (["--"] + c if c else []),
                      env={**(env or {}), "GIT_LITERAL_PATHSPECS": "1"}, timeout=30)
        if txt is None:
            raise UndoError(f"the saved state of {root} can't be read any more")
        for line in txt.split("\0"):
            if "\t" in line:
                info, p = line.split("\t", 1)
                out[p] = (info.split()[0], info.split()[2])
    return out


def _hashes(root: str, rels: list[str], *, filters: bool) -> dict[str, str | None]:
    """Object ids of files as they are on disk now."""
    out: dict[str, str | None] = {}
    easy = []
    flag = [] if filters else ["--no-filters"]
    for p in rels:
        full = os.path.join(root, p)
        if os.path.islink(full):
            out[p] = git_out(root, ["hash-object", "--no-filters", "--stdin"], input_text=os.readlink(full))
        elif not os.path.isfile(full) or not os.access(full, os.R_OK):
            out[p] = None
        elif "\n" in p or p.startswith('"'):
            out[p] = git_out(root, ["hash-object", *flag, "--", p])
        else:
            easy.append(p)
    if easy:
        got = (git_out(root, ["hash-object", *flag, "--stdin-paths"], input_text="\n".join(easy) + "\n",
                       timeout=60) or "").splitlines()
        out.update(zip(easy, got) if len(got) == len(easy) else ((p, None) for p in easy))
    return out


def _tree_env(store: Store, step: dict[str, Any]) -> dict[str, str]:
    return {"GIT_ALTERNATE_OBJECT_DIRECTORIES": store.odb_path(step["odb"])}


def raw_changes(root: str, raw: dict[str, list[Any]], paths: Iterable[str], links: Links | None = None) -> list[str]:
    """Which stored files are missing or hold different bytes or permissions now. With `links`, a file that can only
    be reached through one of them counts as missing.
    """
    out, check = [], []
    for p in paths:
        if links and links.above(os.path.join(root, p)):
            out.append(p)
            continue
        try:
            st = os.lstat(os.path.join(root, p))
        except OSError:
            out.append(p)
            continue
        perm, _, size, mtime = raw[p]
        if stat.S_ISLNK(st.st_mode) != (perm == 0) or stat.S_ISDIR(st.st_mode) or (
                perm and stat.S_IMODE(st.st_mode) != perm) or st.st_size != size:
            out.append(p)
        elif st.st_mtime_ns != mtime:
            check.append(p)
    now = _hashes(root, check, filters=False)
    return out + [p for p in check if now[p] != raw[p][1]]


def _tree_changes(store: Store, step: dict[str, Any], only: list[str] | None,
                  later: set[str] | None = None) -> tuple[list[str], list[str], list[str]]:
    """(files to write back exactly, files git should write back, files to delete)."""
    root, raw, scope = step["root"], step["raw"], step["scope"]
    ask = scope
    if only is not None:
        ask = [os.path.relpath(o, root) for o in only if under(o, root)]
        if "." in ask:
            ask = None
        elif not ask:
            return [], [], []

    def inside(p: str) -> bool:
        return ask is None or any(under(p, a) for a in ask)

    if later is None:
        later = changed_since(step)[0] if only is None else set()
    links = Links(root)
    exact = [p for p in raw_changes(root, raw, [p for p in raw if inside(p)], links) if p not in later]
    delete = [p for p in step["gone"] if inside(p) and p not in later and os.path.lexists(os.path.join(root, p))
              and not links.above(os.path.join(root, p))
              and (os.path.islink(os.path.join(root, p)) or not os.path.isdir(os.path.join(root, p)))]
    if not os.path.exists(os.path.join(root, ".git")):
        return exact, [], delete  # the repository is gone; its uncommitted files don't need it
    if ask is not None and all(a in raw or a in step["gone"] for a in ask):
        return exact, [], delete
    saved = {p: v for p, v in ls_tree(root, step["tree"], ask, _tree_env(store, step)).items()
             if v[0] != "160000" and p not in raw and p not in later}
    if not saved:
        return exact, [], delete
    index: dict[str, str] = {}
    for line in (git_out(root, ["ls-files", "-s", "-z"], timeout=30) or "").split("\0"):
        if "\t" in line:
            info, p = line.split("\t", 1)
            index[p] = info.split()[1]
    dirty = set((git_out(root, ["diff-files", "--name-only", "-z"], timeout=30) or "").split("\0"))
    plain = [p for p in saved if not os.path.lexists(os.path.join(root, p)) or links.above(os.path.join(root, p))]
    missing = set(plain)
    doubt = [p for p in saved if p not in missing and (p in dirty or index.get(p) != saved[p][1])]
    now = _hashes(root, doubt, filters=True)
    for p in doubt:
        full = os.path.join(root, p)
        runs = not os.path.islink(full) and bool(os.lstat(full).st_mode & 0o100)
        if now[p] != saved[p][1] or (saved[p][0] == "100755") != runs:
            plain.append(p)
    return exact, plain, delete


def _index_now(root: str, paths: list[str] | None = None) -> dict[str, str]:
    """{path: "mode id stage;"} for what's staged now, optionally only for a few literal paths."""
    have: dict[str, str] = {}
    only = ["--", *paths] if paths and len(paths) <= 500 else []
    for line in (git_out(root, ["ls-files", "-s", "-z", *only], timeout=30, env={"GIT_LITERAL_PATHSPECS": "1"}) or "").split("\0"):
        if "\t" in line:
            info, p = line.split("\t", 1)
            have[p] = have.get(p, "") + info + ";"
    return have


def _disk_now(root: str, paths: list[str]) -> dict[str, str]:
    """What's at each path: an object id, "" for nothing, or "folder"."""
    here = [p for p in paths if os.path.isfile(os.path.join(root, p)) or os.path.islink(os.path.join(root, p))]
    ids = _hashes(root, here, filters=False)
    return {p: ids.get(p) or ("folder" if os.path.isdir(os.path.join(root, p)) else "") for p in paths}


def seal(step: dict[str, Any]) -> dict[str, Any]:
    """Note how the files in scope look right after the command, so undo can tell what changed later."""
    root, scope = step["root"], step["scope"]
    if not os.path.exists(os.path.join(root, ".git")):
        return step
    index = _index_now(root)
    disk = _disk_now(root, scope)
    return {**step, "after": {p: [disk[p], index.get(p, "")] for p in scope}}


def changed_since(step: dict[str, Any]) -> tuple[set[str], set[str]]:
    """(files edited since the command, files re-staged since). A plain undo leaves those alone."""
    after = step.get("after")
    if not after or not os.path.exists(os.path.join(step["root"], ".git")):
        return set(), set()
    disk, index = _disk_now(step["root"], list(after)), _index_now(step["root"])
    return ({p for p, (d, _) in after.items() if disk[p] != d},
            {p for p, (_, i) in after.items() if index.get(p, "") != i})


def _index_changes(store: Store, step: dict[str, Any], later: set[str] | None = None) -> str:
    """`git update-index --index-info` input that puts staged changes back."""
    if not step.get("index"):
        return ""
    root, scope = step["root"], step["scope"]
    want = ls_tree(root, step["index"], scope, _tree_env(store, step))
    have = _index_now(root)
    if later is None:
        later = changed_since(step)[1]
    text, zero = "", "0" * len(step["index"])
    for p in (scope if scope is not None else {**want, **dict.fromkeys(have)}):
        if p in later:
            continue
        if p in want:
            if have.get(p) != f"{want[p][0]} {want[p][1]} 0;":
                text += f"0 {zero}\t{p}\0{want[p][0]} {want[p][1]} 0\t{p}\0"
        elif p in have:
            text += f"0 {zero}\t{p}\0"
    return text


def read_blobs(where: str, oids: list[str], env: dict[str, str]) -> dict[str, bytes]:
    full_env = {k: v for k, v in os.environ.items() if k not in STRIPPED_GIT_ENV}
    full_env.update(env)
    r = subprocess.run(["git", "-C", where, "cat-file", "--batch"], input="\n".join(oids).encode() + b"\n",
                       capture_output=True, env=full_env, timeout=120)
    out, buf, i = {}, r.stdout, 0
    for oid in oids:
        j = buf.find(b"\n", i)
        head = buf[i:j].split()
        if j < 0 or len(head) != 3:
            raise UndoError("part of the saved state is missing")
        size = int(head[2])
        out[oid] = buf[j + 1:j + 1 + size]
        i = j + 1 + size + 1
    return out


def _saved_blobs(store: Store, step: dict[str, Any], oids: list[str]) -> dict[str, bytes]:
    if os.path.exists(os.path.join(step["root"], ".git")):
        return read_blobs(step["root"], oids, _tree_env(store, step))
    tmp = tempfile.mkdtemp(prefix="recoverable-")  # the repository is gone: borrow an empty one
    try:
        kind = "sha256" if len(step["tree"]) == 64 else "sha1"
        run_git(tmp, ["init", "-q", "--bare", "--object-format=" + kind, "."], locks=True)
        return read_blobs(tmp, oids, _tree_env(store, step))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def read_refs(root: str, deadline: float | None = None) -> dict[str, Any]:
    heads, has_stash, pulls = {}, False, []
    out = git_out(root, ["for-each-ref", "--format=%(objectname) %(refname)", "refs/heads", "refs/stash", *PULLS],
                  deadline=deadline) or ""
    for line in out.splitlines():
        sha, _, ref = line.partition(" ")
        if ref == "refs/stash":
            has_stash = True
        elif not ref.startswith("refs/heads/"):
            pulls.append(sha)
        else:
            heads[ref[len("refs/heads/"):]] = sha
    rows = (git_out(root, ["stash", "list", "--format=%H%x09%gs"], deadline=deadline) or "") if has_stash else ""
    head, on = _head_state(root)
    common = None
    if os.path.isfile(os.path.join(root, ".git")):
        common = git_out(root, ["rev-parse", "--path-format=absolute", "--git-common-dir"], deadline=deadline)
        if git_out(root, ["rev-parse", "--show-superproject-working-tree"], deadline=deadline):
            common = None  # a submodule, not a linked worktree
    made = None
    if head and on is None:  # not on a branch: which commits were made here, rather than looked at?
        log = git_out(root, ["reflog", "-n", "200", "--format=%H%x09%gs", "HEAD", "--"], deadline=deadline)
        if log is not None:
            made = [sha for sha, _, what in (x.partition("\t") for x in log.splitlines()) if not what.startswith(("checkout:", "reset:", "clone:"))]
    return {"heads": heads, "stashes": [x.split("\t", 1) for x in rows.splitlines()], "head": head, "on": on,
            "common": common, "pulls": pulls[:200], "made": made}


def _head_state(root: str) -> tuple[str | None, str | None]:
    """(commit, branch ref). The branch is None when detached; the commit is None before the first one."""
    out = git_out(root, ["rev-parse", "HEAD", "--symbolic-full-name", "HEAD"])
    if out and out.count("\n") == 1:
        sha, ref = out.split("\n")
        return sha, None if ref == "HEAD" else ref
    return None, git_out(root, ["symbolic-ref", "-q", "HEAD"]) or None


def _branch_name(ref: str | None) -> str | None:
    return ref[len("refs/heads/"):] if ref and ref.startswith("refs/heads/") else None


def _tip(root: str, name: str) -> str | None:
    return git_out(root, ["rev-parse", "-q", "--verify", "refs/heads/" + name])


def _stashes(root: str) -> list[str]:
    return (git_out(root, ["stash", "list", "--format=%H"]) or "").split()


def would_change(store: Store, meta: dict[str, Any], only: list[str] | None = None) -> bool:
    """False if everything in this save already looks the way it did."""
    for s in meta["steps"]:
        op = s["op"]
        try:
            if op == "files" and _file_changes(store, meta, s, only):
                return True
            if op == "tree" and (any(_tree_changes(store, s, only)) or (only is None and _index_changes(store, s))):
                return True
            if only is not None:
                continue
            if op == "head" and _head_state(s["root"]) != (s["sha"], s["on"]) and not (
                    _head_state(s["root"]) == (s["sha"], None) and _taken(s)):
                return True
            if op == "branch":
                cur = _tip(s["root"], s["name"])
                if cur != s["sha"] and (cur in (None, s.get("now")) or _tip(s["root"], _recovered(s)) != s["sha"]):
                    return True
            if op == "stash" and s["sha"] not in _stashes(s["root"]):
                return True
            if op == "worktree" and not os.path.exists(s["path"]):
                return True
            if op == "push" and git_out(s["root"], ["rev-parse", "-q", "--verify", _kept_as(s)]) != s["sha"]:
                return True
        except (UndoError, SaveError, OSError, subprocess.SubprocessError):
            if only is None:
                return True  # it can't be read: undo says what's wrong
    return False


def _taken(s: dict[str, Any]) -> bool:
    """Does the branch that was checked out lead to another commit now? Then its name is no way back to the old one."""
    name = _branch_name(s["on"])
    return bool(name) and _tip(s["root"], name or "") not in (None, s["sha"])


def _undo_head(s: dict[str, Any], save: Save, replaced: set[str] | None = frozenset(),  # type: ignore
               comes_back: bool = False) -> str | None:
    """`replaced` names the files this undo is about to put back anyway (None: all of them). `comes_back`: it's also about
    to move the branch back.
    """
    root, sha, short = s["root"], s["sha"], s["sha"][:10]
    cur, on = _head_state(root)
    if (cur, on) == (sha, s["on"]):
        return None
    back_on = None if on != s["on"] and not comes_back and _taken(s) else s["on"]
    if (cur, on) == (sha, back_on):
        return None
    if (cur, on) != (s["now"], s["now_on"]):
        raise UndoError(
            f"left the current commit alone, because HEAD has moved since. The old commit is safe: "
            f"git -C {root} branch recovered-{short} {short}")
    save.add_head_at(root, cur or sha, on, sha, back_on)
    if on == s["on"]:
        args = ["reset", "-q", "--keep", sha]
    elif back_on:
        name = _branch_name(back_on)
        if name and not _tip(root, name):  # deleted after switching away from it
            args = ["checkout", "-q", "--no-track", "-b", name, sha]
        else:
            args = ["checkout", "-q", name or back_on, "--"]
    else:
        args = ["checkout", "-q", "--detach", sha]
    r = run_git(root, args, locks=True, timeout=60)
    if r is None or r.returncode != 0:
        # Edits made since are in the way. If this undo replaces those files anyway (it has saved them), set them aside.
        dirty = {p for _, p in status_entries(root, ignored=False, untracked=False) or []}
        if dirty and (replaced is None or dirty <= replaced):
            run_git(root, ["reset", "-q", "--hard"], locks=True, timeout=60)
            r = run_git(root, args, locks=True, timeout=60)
    if r is None or r.returncode != 0:
        raise UndoError(f"git wouldn't go back to {short}: {_why(r)}. Commit or stash your current edits first.")
    return f"back on {_branch_name(back_on) or 'detached HEAD'} at {short}"


def _recovered(s: dict[str, Any]) -> str:
    """What to call an old branch when its name is in use for something newer."""
    return f"{s['name']}-recovered-{s['sha'][:7]}"


def _undo_branch(s: dict[str, Any], save: Save) -> str | None:
    root, name, sha = s["root"], s["name"], s["sha"]
    cur = _tip(root, name)
    if cur == sha:
        return None
    if cur is None:
        args, msg = ["branch", "--no-track", name, sha], f"branch {name} restored"
    elif cur == s.get("now"):
        save.add_branch(root, name, cur, sha)
        if _branch_name(_head_state(root)[1]) == name:
            args = ["reset", "-q", "--keep", sha]
        else:
            args = ["branch", "--no-track", "-f", name, sha]
        msg = f"branch {name} back at {sha[:10]}"
    else:
        new = _recovered(s)
        if _tip(root, new):
            return None
        args, msg = ["branch", "--no-track", new, sha], f"{name} has moved on, so the old one is now {new}"
    r = run_git(root, args, locks=True, timeout=60)
    if r is None or r.returncode != 0:
        raise UndoError(f"couldn't restore branch {name}: {_why(r)}")
    return msg


def _undo_stash(s: dict[str, Any], save: Save) -> str | None:
    if s["sha"] in _stashes(s["root"]):
        return None
    if git_out(s["root"], ["rev-parse", "-q", "--verify", "refs/stash"]) == s["sha"]:
        run_git(s["root"], ["update-ref", "-d", "refs/stash"], locks=True)  # its log expired: start a fresh one
    r = run_git(s["root"], ["stash", "store", "-m", s["message"] or "recovered", s["sha"]], locks=True)
    if r is None or r.returncode != 0:
        raise UndoError(f"couldn't restore the stash: {_why(r)}")
    return f"stash back in the list: {s['message'] or s['sha'][:10]}"


def _kept_as(s: dict[str, Any]) -> str:
    return f"refs/heads/{s['name']}-before-push-{s['sha'][:7]}"


def _undo_push(s: dict[str, Any], save: Save) -> str | None:
    """Bring the replaced commits back as a local branch. Changing the remote again is left to the person."""
    branch = _branch_name(_kept_as(s))
    if git_out(s["root"], ["rev-parse", "-q", "--verify", _kept_as(s)]) == s["sha"]:
        return None
    r = run_git(s["root"], ["branch", "--no-track", branch or "", s["sha"]], locks=True)
    if r is None or r.returncode != 0:
        raise UndoError(f"couldn't bring the commits back: {_why(r)}")
    lease = f"--force-with-lease={s['name']}:{s['now']} " if s["now"] else ""
    return (f"the commits are on a new local branch, {branch}\n"
            f"  To put them back on {s['remote']} in place of the push (git refuses if anyone has pushed since):\n"
            f"    git push {lease}{s['remote']} {branch}:refs/heads/{s['name']}")


def _git_id(root: str) -> list[int] | None:
    """Tells a repository from any other, even once it has moved. None for a worktree: its .git is a file."""
    git = os.path.join(root, ".git")
    return (identity(git) or [])[:2] if os.path.isdir(git) else None


def _link_on(path: str) -> str | None:
    return path if os.path.islink(path) else Links("").above(path)


def _led_away(tree: dict[str, Any]) -> str | None:
    """The link that makes a saved repository's folder lead somewhere else now. One that leads to the same repository,
    left behind when it moved, is fine.
    """
    same = tree.get("gitid") and tree["gitid"] == _git_id(tree["root"])
    return None if same else _link_on(tree["root"])


def _refuse_links(path: str, link: str | None) -> None:
    if link:
        raise UndoError(f"{path} wasn't put back, because {link} is a link to somewhere else now")


def _undo_worktree(s: dict[str, Any], save: Save) -> str | None:
    _refuse_links(s["path"], _link_on(s["path"]))
    if os.path.exists(os.path.join(s["path"], ".git")):
        return None
    if os.path.isdir(s["path"]) and os.listdir(s["path"]):
        raise UndoError(f"{s['path']} is in use by something else now")
    # Unregister this one only. `git worktree prune` would also drop any on a drive that isn't plugged in.
    if os.path.isdir(s["path"]):
        os.rmdir(s["path"])
    run_git(s["root"], ["worktree", "remove", "--force", s["path"]], locks=True)
    name = _branch_name(s["on"])
    target = [s["path"], name] if name else ["--detach", s["path"], s["sha"]]
    r = run_git(s["root"], ["worktree", "add"] + target, locks=True, timeout=60)
    if (r is None or r.returncode != 0) and name:
        r = run_git(s["root"], ["worktree", "add", "--detach", s["path"], s["sha"]], locks=True, timeout=60)
    if r is None or r.returncode != 0:
        raise UndoError(f"couldn't recreate the worktree: {_why(r)}")
    return f"worktree {s['path']} recreated"


def _undo_tree(store: Store, s: dict[str, Any], save: Save, only: list[str] | None,
               later: tuple[set[str], set[str]], out: "Undone") -> list[str]:
    """Adds each file to `out` once it's written or deleted, in case a later one fails. Returns the files staged again."""
    root, env = s["root"], _tree_env(store, s)
    link = os.path.join(root, ".git")
    _refuse_links(root, _led_away(s))
    if s.get("gitfile") and only is None and not os.path.lexists(link) and os.path.isdir(
            os.path.normpath(os.path.join(root, s["gitfile"].partition("gitdir:")[2].strip()))):
        _clear_way(link, save, Links(os.path.dirname(root)))
        os.makedirs(root, exist_ok=True)
        with open(link, "w", encoding="utf-8", errors="surrogateescape") as f:
            f.write(s["gitfile"])
    exact, plain, delete = _tree_changes(store, s, only, later[0])
    index = _index_changes(store, s, later[1]) if only is None and os.path.exists(os.path.join(root, ".git")) else ""
    blobs = _saved_blobs(store, s, list({s["raw"][p][1] for p in exact})) if exact else {}
    links = Links(root)
    save.guard(q for q in (os.path.join(root, p) for p in exact + plain + delete) if not links.above(q))
    for p in delete:
        os.unlink(os.path.join(root, p))
        out.paths.append(os.path.join(root, p))
    for p in exact + plain:
        _clear_way(os.path.join(root, p), save, links)
    for p in exact:
        perm, oid = s["raw"][p][:2]
        full = os.path.join(root, p)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        tmp = _beside(full)
        if perm == 0:
            os.symlink(os.fsdecode(blobs[oid]), tmp)
        else:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(blobs[oid])
            os.chmod(tmp, perm)
        os.replace(tmp, full)
        out.paths.append(full)
    if plain:  # git applies line endings and filters
        written = [os.path.join(root, p) for p in plain]
        out.tried += written
        r = run_git(
            root, ["restore", f"--source={s['tree']}", "--worktree", "--pathspec-from-file=-", "--pathspec-file-nul"],
            env={**env, "GIT_LITERAL_PATHSPECS": "1"}, input_text="\0".join(plain), locks=True, timeout=60)
        if r is None or r.returncode != 0:
            raise UndoError(f"git couldn't write some files back: {_why(r)}")
        out.paths += written
    if index:
        # Staged contents must live in the repository itself, not just in our store.
        oids = sorted({x.split()[1] for x in index.split("\0") if x and not x.startswith(("0 ", "160000 "))})
        have = (git_out(root, ["cat-file", "--batch-check"], input_text="\n".join(oids) + "\n", timeout=30)
                if oids else "") or ""
        lost = [x.split()[0] for x in have.splitlines() if x.endswith(" missing")]
        for data in read_blobs(root, lost, env).values() if lost else []:
            subprocess.run(["git", "-C", root, "hash-object", "-w", "--no-filters", "--stdin"], input=data, check=True,
                           capture_output=True, timeout=60, env={k: v for k, v in os.environ.items() if k not in STRIPPED_GIT_ENV})
        r = run_git(root, ["update-index", "-z", "--replace", "--index-info"], input_text=index, locks=True, timeout=30)
        if r is None or r.returncode != 0:
            raise UndoError(f"files are back, but the staged state isn't: {_why(r)}")
    return sorted({os.path.join(root, x.split("\t", 1)[1]) for x in index.split("\0") if "\t" in x})


def _undo_files(store: Store, meta: dict[str, Any], s: dict[str, Any], save: Save, only: list[str] | None,
                later: set[str], out: "Undone") -> None:
    spoiled: list[str] = []
    changes = _file_changes(store, meta, s, only, out.left, spoiled, later)
    out.problems += [f"the saved copy of {p} was written over later, so it can't come back" for p in spoiled]
    shared: dict[str, Links] = {}  # one per top folder, so taking a link away is noticed for everything behind it
    links = {d: shared.setdefault(_top(meta, d), Links(_top(meta, d))) for _, d, _ in changes}
    away = {t["root"]: _led_away(t) for t in meta["steps"] if t["op"] == "tree"}
    led = {d: next((x for r, x in away.items() if x and under(d, r)), None) or (None if links[d].top else Links("").above(d))
           for _, d, _ in changes}
    save.guard(d for _, d, mode in changes if mode is None and not led[d] and not os.path.isdir(d) and not links[d].above(d))
    before, late_modes = len(out.paths), []
    for src, dst, mode in changes:
        if led[dst]:
            out.problems.append(f"{dst} wasn't put back, because {led[dst]} is a link to somewhere else now")
            continue
        if mode is None or links[dst].above(dst) or not os.path.isdir(dst) or os.path.islink(dst):
            _clear_way(dst, save, links[dst])
        if mode is not None:
            if os.path.lexists(dst):  # a file or a link now sits where the folder was
                save.add_files([dst])
                os.unlink(dst)
                links[dst].forget()
            os.makedirs(dst, exist_ok=True)
            late_modes.append((dst, mode))
            continue
        if _put_back(src, dst):
            st = os.lstat(src)
            e = next(e for e in s["entries"] if under(dst, e["path"]))
            e.setdefault("linked", {})[os.path.relpath(dst, e["path"]) if dst != e["path"] else ""] = [st.st_size, st.st_mtime_ns]
        out.paths.append(dst)
    for d, mode in reversed(late_modes):
        os.chmod(d, mode)
    if len(out.paths) == before:  # only empty folders were missing
        out.paths += [d for d, _ in late_modes]


ORDER = {"head": 0, "branch": 1, "worktree": 2, "stash": 3, "push": 4, "tree": 5, "files": 6}


class Undone:
    def __init__(self) -> None:
        self.messages: list[str] = []
        self.paths: list[str] = []
        self.tried: list[str] = []    # files git may have written before it gave up
        self.problems: list[str] = []
        self.left: list[str] = []     # files that changed since the command, so they weren't touched
        self.back: str | None = None  # id of the save that reverses this undo


def undo(store: Store, meta: dict[str, Any], only: list[str] | None = None) -> Undone:
    """Put things back the way they were before the command, or just the paths in `only`.

    One part failing doesn't stop the others.
    """
    out = Undone()
    save = Save(store, f"undo {short_id(meta) if only is None else os.path.basename(only[0])}", meta["cwd"])
    save.meta.update(is_undo=True, undid=meta["id"])
    steps = sorted(meta["steps"], key=lambda s: ORDER[s["op"]])
    stashes = [s for s in steps if s["op"] == "stash"]
    # What changed since the command has to be worked out before anything here moves.
    later = {s["root"]: changed_since(s) if only is None else (set(), set()) for s in steps if s["op"] == "tree"}
    edited: list[str] = []
    for s in steps:
        if s["op"] == "files" and only is None:
            try:
                _file_changes(store, meta, s, None, edited)
            except OSError:
                pass  # comes up again below, where it's reported
    replaced: dict[str, set[str] | None] = {}
    if only is None:
        for s in steps:
            if s["op"] == "tree":
                try:
                    save.add_repo(s["root"])  # so undoing the undo also gets back what's staged now
                    replaced[s["root"]] = None if s["scope"] is None else set(s["scope"]) - later[s["root"]][0]
                except (SaveError, OSError):
                    pass
    for s in steps:
        try:
            if s["op"] == "tree":
                out.left += [os.path.join(s["root"], p) for p in sorted(later[s["root"]][0])]
                before = len(out.paths)
                staged_again = _undo_tree(store, s, save, only, later[s["root"]], out)
                if staged_again and len(out.paths) == before:
                    out.messages.append("staged as it was: " + ", ".join(
                        os.path.relpath(p, s["root"]) for p in staged_again[:5]) + (" and more" if staged_again[5:] else ""))
            elif s["op"] == "files":
                _undo_files(store, meta, s, save, only, set(edited), out)
            elif only is None:
                if s["op"] == "stash":
                    s = stashes.pop()  # oldest first, so the list ends up in its original order
                bring_back(store, s)
                if s["op"] == "head":
                    name = _branch_name(s["on"])
                    comes_back = any(b["op"] == "branch" and b["name"] == name and b.get("now") == _tip(s["root"], name) for b in steps)
                    m = _undo_head(s, save, replaced.get(s["root"], set()), comes_back)
                else:
                    m = {"branch": _undo_branch, "stash": _undo_stash, "worktree": _undo_worktree,
                         "push": _undo_push}[s["op"]](s, save)
                if m:
                    out.messages.append(m)
        except SaveError as exc:
            out.problems.append(f"skipped part of it: couldn't keep a copy of what undo would replace ({exc})")
        except (UndoError, OSError, subprocess.SubprocessError) as exc:
            out.problems.append(str(exc))
    for s in save.meta["steps"]:
        if s["op"] == "tree":  # redoing should only touch what this undo touched
            mine = {os.path.relpath(p, s["root"]) for p in out.paths + out.tried if under(p, s["root"])}
            staged = _index_changes(store, s)
            s["scope"] = sorted(mine | {x.split("\t", 1)[1] for x in staged.split("\0") if "\t" in x})
            s.update(seal(s))
    save.meta["steps"] = [s for s in save.meta["steps"] if s["op"] != "tree" or s["scope"]]
    back = save.commit()
    out.back = short_id(back) if back else None
    out.paths = sorted(set(out.paths))
    if only is None:
        meta["undone"] = time.time()
    folder = os.path.join(store.saves_dir, meta["id"])
    if os.path.isdir(folder):  # an old one may have expired just now
        store.write_meta(folder, meta)
    return out


def left_alone(store: Store, meta: dict[str, Any]) -> list[str]:
    """Files a plain undo wouldn't touch, because they changed after the command."""
    out: list[str] = []
    for s in meta["steps"]:
        if s["op"] == "files":
            _file_changes(store, meta, s, None, out)
        elif s["op"] == "tree":
            later = changed_since(s)[0]
            out += [os.path.join(s["root"], p) for p in raw_changes(s["root"], s["raw"], [p for p in s["raw"] if p in later])]
    return sorted(set(out))
