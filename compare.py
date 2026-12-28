"""
After a command has run: work out what it destroyed, and throw away every copy that isn't needed.

Something counts as lost only when its content no longer exists anywhere: not in the working tree
(a move or a reformat is fine), not staged, and not in any commit, branch or stash.
"""

from __future__ import annotations

import copy
import fnmatch
import hashlib
import os
import re
import subprocess
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Iterable

import origin
import push
import vault
from gitstate import STRIPPED_GIT_ENV, RepoState, git_out, is_secret_name
from vault import Save, Store, UndoError, ls_tree, raw_changes, read_blobs, read_refs, under

TOKEN_LIMIT = 2 * vault.MIB
READ_LIMIT = 64 * vault.MIB
FRESH = 1800          # a file written less than half an hour ago is probably being regenerated
LOGS = ("*.log", "*.log.*", "*.tmp", "nohup.out", "*.pid", "pid",
        # what test runners write on every run, often without git being told to ignore it
        "error-context.md", ".last-run.json", "test-failed-*.png", "test-finished-*.png", "trace.zip", "junit.xml",
        "lcov.info", "coverage.xml", ".coverage", ".coverage.*")
# Where people look for their work. Not --all: editors and agents (T3 Code, Codex) keep hidden
# snapshots under other refs, and a file that only exists in one of those is lost as far as anyone knows.
VISIBLE = ("--branches", "--remotes", "--tags")
# Ways a branch moves while the same work lives on in new commits.
REWRITES = ("commit", "rebase", "pull", "merge", "cherry-pick", "revert", "am")


class Losses:
    def __init__(self) -> None:
        self.deleted: list[str] = []     # files whose content is gone
        self.discarded: list[str] = []   # uncommitted edits thrown away, back to git's version
        self.unstaged: list[str] = []    # a staged version that was nowhere else
        self.replaced: list[str] = []    # most of an uncommitted file's text was replaced
        self.tidied: list[str] = []      # files the agent had made itself and deleted by name: only the agent is told
        self.refs: list[str] = []        # commits and stashes whose content is gone
        self.vanished: list[str] = []    # the same, but git cleaned them up before there was a copy
        self.uncopied: list[str] = []    # deleted, and there was no copy
        self.cut: list[str] = []         # overwritten in place, and there was no copy

    def without(self, told: Iterable[str]) -> "Losses":
        """The part that hasn't been mentioned yet."""
        left, told = Losses(), set(told)
        for name, found in vars(self).items():
            setattr(left, name, [x for x in found if x not in told])
        return left

    def everything(self) -> list[str]:
        return self.files() + self.refs + self.vanished + self.uncopied + self.cut

    def files(self) -> list[str]:
        return self.deleted + self.discarded + self.unstaged + self.replaced

    def loud(self) -> bool:
        return bool(self.everything())


# ---------------------------------------------------------------- text

def is_text(data: bytes) -> bool:
    return b"\0" not in data[:8000]


def tokens(data: bytes) -> list[bytes]:
    """Words and operators, without what a formatter changes: layout, quotes, commas, semicolons and brackets."""
    return re.findall(rb"\w+|[^\w\s'\"`,;()]", data)


def text_kept(old: bytes, new: bytes) -> bool:
    """Is all of the old text still there, in the same order?"""
    if old.strip() in new:
        return True
    if len(old) > TOKEN_LIMIT:
        rest = iter(new.splitlines())
        return all(line in rest for line in old.splitlines())
    rest = iter(tokens(new))
    return all(t in rest for t in tokens(old))


def only_layout(old: bytes, new: bytes) -> bool:
    return b"".join(old.split()) == b"".join(new.split()) or (
        max(len(old), len(new)) <= TOKEN_LIMIT and tokens(old) == tokens(new))


def draft_of(old: bytes, new: bytes, base: bytes, need: float = 0.5) -> bool:
    """Was `old` an earlier draft of `new`? True if what it changed in `base` mostly made it into `new`.

    Comparing whole files won't do: a small edit that's gone for good hardly shows in a big file. With a higher `need`,
    no single line may be missing either.
    """
    if not (is_text(old) and is_text(new) and is_text(base)) or max(len(old), len(new), len(base)) > TOKEN_LIMIT:
        return False
    if need > 0.5:
        was, is_, then = ({b" ".join(x.split()) for x in data.splitlines()} for data in (old, new, base))
        written = [set(re.findall(rb"\w+", x)) for x in is_ - then]
        missing = [set(re.findall(rb"\w+", x)) for x in was - then - is_]
        if len(missing) * len(written) > 500000 or any(
                len(x) > 2 and not any(len(x & y) >= 0.6 * len(x) for y in written) for x in missing):
            return False
    for split in (lambda x: re.findall(rb"\w+", x), tokens):
        o, n, b = (Counter(split(x)) for x in (old, new, base))
        added, removed = o - b, b - o
        # What it added counts. Two versions that merely replaced the same line have nothing in common.
        ours, theirs = (added, n - b) if added else (removed, b - n)
        if ours:
            return sum((ours & theirs).values()) >= need * sum(ours.values())
    return tokens(old) == tokens(base)  # it only changed the layout, so there's nothing to miss


def share_kept(old: bytes, new: bytes) -> float:
    """How much of the old text is still there, ignoring layout, quotes and punctuation."""
    if len(old) > TOKEN_LIMIT:
        lines = [x for x in old.splitlines() if x.strip()]
        picked = lines[::max(1, len(lines) // 500)]
        there = set(new.splitlines())
        return sum(x in there for x in picked) / len(picked) if picked else 1.0
    a = Counter(re.findall(rb"\w+", old))
    if not a:
        return 1.0 if old.strip() in new else 0.0
    return sum((a & Counter(re.findall(rb"\w+", new))).values()) / sum(a.values())


def read_file(path: str) -> bytes | None:
    try:
        if os.path.isfile(path) and os.path.getsize(path) <= READ_LIMIT:
            with open(path, "rb") as f:
                return f.read()
    except OSError:
        pass
    return None


def verdict(path: str, old: bytes | None, new: bytes | None, *, age: float, ignored: bool) -> str:
    """What an overwrite amounts to: "" (nothing lost), "quiet" or "replaced"."""
    if old is None or new is None:
        return "quiet"
    if is_secret_name(os.path.basename(path)):  # adding a key is fine, losing one isn't
        return "" if set(old.splitlines()) <= set(new.splitlines()) else "replaced"
    if not is_text(old) or is_log(path):
        return ""  # databases and logs change all the time
    if text_kept(old, new):
        return ""
    return "replaced" if share_kept(old, new) < 0.5 and age > FRESH and not ignored else "quiet"


def is_log(path: str) -> bool:
    return any(fnmatch.fnmatch(os.path.basename(path), g) for g in LOGS)


def _as_committed(where: str, path: str, data: bytes) -> str:
    """The id git would give this content after line-ending and filter rules."""
    env = {k: v for k, v in os.environ.items() if k not in STRIPPED_GIT_ENV}
    try:
        r = subprocess.run(["git", "-C", where, "hash-object", "--path", path, "--stdin"], input=data,
                           capture_output=True, env=env, timeout=10)
        return r.stdout.decode().strip()
    except (OSError, subprocess.SubprocessError):
        return ""


# ---------------------------------------------------------------- one repository

def _dropped_work(moves: list[str]) -> bool:
    """Could a branch have lost work, going by its log? A log that was cleared doesn't say, so that's a yes."""
    return not moves or any(not m.startswith(REWRITES) for m in moves)


def _unsure(meta: dict[str, Any]) -> bool:
    """Did the command fail, or did its own hook never say that it ran?"""
    return bool(meta.get("failed") or meta.get("unconfirmed"))


def in_trash(meta: dict[str, Any], path: str, size: int, oid: str | None = None, was: list[int] | None = None) -> bool:
    """Did this command put the file in the Trash, rather than delete it?"""
    if not (meta.get("trashes_unnamed") or any(under(path, t) for t in meta.get("trashed", []))):
        return False
    # When all it did was `trash` and that failed, or may never have run, something else may have deleted the file.
    return not (_unsure(meta) and meta.get("only_trash")) or bool(found_in_trash(meta, path, size, oid, was))


def found_in_trash(meta: dict[str, Any], path: str, size: int, oid: str | None = None, was: list[int] | None = None) -> bool | None:
    """Is it really there? For when it matters whether putting it in the Trash worked. None if there's no telling.
    `was` is the identity of a file whose content nobody knows.
    """
    home = meta.get("home") or os.path.expanduser("~")
    tops = [t for t in meta.get("trashed", []) if under(path, t)]
    for top in tops or [path]:
        stem, ext = os.path.splitext(os.path.basename(top))
        name_there = re.compile(re.escape(stem) + r"(?:[ ._(-]+\d.*)?" + re.escape(ext) + "$")  # "a 3.04.05 PM.txt", "a_1.txt"
        for trash in (os.path.join(home, ".Trash"), os.path.join(home, ".local", "share", "Trash", "files")):
            try:
                names, all_of_them = os.listdir(trash), True
            except FileNotFoundError:
                continue
            except OSError:  # macOS doesn't let every app list it, though it does let them look for one name
                names, all_of_them = [stem + ext], False
            for name in names:
                spot = os.path.normpath(os.path.join(trash, name, os.path.relpath(path, top)))
                if name_there.match(name) and os.path.lexists(spot) and os.lstat(spot).st_size == size and (
                        not was or vault.identity(spot) == was) and (
                        not oid or len(oid) != 40 or size > READ_LIMIT or content_id(spot) in (oid, "")):
                    return True
            if not all_of_them:
                return None
    return False


def content_id(path: str) -> str:
    """The id git gives a file's exact bytes, in ordinary repositories."""
    data = os.fsencode(os.readlink(path)) if os.path.islink(path) else read_file(path)
    return "" if data is None else hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def aims_at(meta: dict[str, Any], path: str) -> int:
    """How directly a command mentions a file: 2 by name or by deleting its folder, 1 through a folder, 0 not at all.
    The whole repository says nothing about one file.
    """
    if path in meta.get("named", []) or any(under(path, d) for d in meta.get("doomed", [])):
        return 2
    return int(any(under(path, n) and n not in meta.get("tops", []) for n in meta.get("named", [])))


def _shared(root: str, common: str | None = None) -> str:
    """The .git folder a worktree shares with its siblings. Another clone can hold the same commits, but not this."""
    return os.path.realpath(common or git_out(root, ["rev-parse", "--path-format=absolute", "--git-common-dir"])
                            or os.path.join(root, ".git"))


def _silent(m: dict[str, Any]) -> bool:
    """Has this waiting save's own hook gone quiet? Then the command was most likely never allowed to run, and nobody will
    report for it.
    """
    return not m.get("running") and not m.get("background") and time.time() - m.get("time", 0) >= vault.SETTLE_AFTER


class Others:
    """What other sessions were doing meanwhile. When one of their commands caused a loss, their own hook reports it,
    so this one needn't. Two rules keep both from staying quiet: a loss is left to someone who already reported that
    very content, or to a command that is still running, saved it, and is the likelier cause.
    """

    def __init__(self, store: Store, meta: dict[str, Any]):
        self.store, self.meta = store, meta
        self.saves = store.alongside(meta)
        self.away = store.put_away_since(meta)
        self.moved: dict[str, tuple[str, bool]] = {}  # what this command itself put elsewhere, and if that's certain
        # The paths this command named, and those of commands other agents are still running.
        self._groups = [meta.get("named", []), *(m.get("named", []) for m in self.saves if m.get("pending") and m.get("moves"))]

    def places(self, p: str) -> list[str]:
        """Where one of these commands could have moved `p` (absolute)."""
        out = []
        for group in self._groups:
            for s in group:
                if under(p, s):
                    rel = os.path.relpath(p, s)
                    for d in group:
                        if d != s:
                            out += [os.path.join(d, os.path.basename(s), rel), os.path.join(d, rel)]
        return [x for x in dict.fromkeys(os.path.normpath(x) for x in out) if x != p and os.path.exists(x)]

    def note_moves(self) -> None:
        if self.moved and any(m.get("pending") for m in self.saves):
            self.store.put_away(self.meta, self.moved)

    def _blames(self, m: dict[str, Any], path: str, size: int, oid: str | None) -> bool:
        """Has that command's hook reported this, or is it sure to, being the likelier cause?"""
        if not m.get("pending"):
            return any(under(path, p) for p in m.get("reported", []))
        mine, theirs = aims_at(self.meta, path), aims_at(m, path)
        if mine == 2:
            return False
        if in_trash(m, path, size, oid):
            found = found_in_trash(m, path, size, oid)
            return bool(found) if _silent(m) else found is not False
        if _silent(m):
            return False
        if self.meta.get("dangerous"):
            return theirs == 2 and m.get("dangerous", False)
        return theirs > mine or m.get("dangerous", False)

    def moved_on(self, path: str) -> bool:
        """Did another command put a later version of this file somewhere else?"""
        return path in self.away and (aims_at(self.meta, path) < 2 or self.away[path][1] and not self.meta.get("dangerous"))

    def report(self, path: str, size: int, oid: str | None = None, at: str | None = None, *, staged: bool = False) -> bool:
        """Is this content (an id, or a stored copy), which was at `path`, for another hook to report or already safe?"""
        if staged:  # only a command that can run git unstages anything
            return any(m.get("git") and self._blames(m, path, size, oid) and self._has(m, path, oid, at) for m in self.saves)
        busy = [m for m in self.saves if m.get("pending")]
        if at and (path in self.away or any(in_trash(m, path, size) for m in busy)):
            oid = content_id(at)
        if path in self.away:
            what, certain = self.away[path]
            if what == oid and (certain or aims_at(self.meta, path) < 2):
                return True
        if any(in_trash(m, path, size, oid) and found_in_trash(m, path, size, oid) for m in busy):
            return True
        return any(self._blames(m, path, size, oid) and self._has(m, path, oid, at) for m in self.saves)

    def _has(self, m: dict[str, Any], path: str, oid: str | None, at: str | None) -> bool:
        for s in m["steps"]:
            if s["op"] == "tree" and oid and under(path, s["root"]):
                if s["raw"].get(os.path.relpath(path, s["root"]), [0, None])[1] == oid:
                    return True
            for e in s["entries"] if s["op"] == "files" and at else []:
                if under(path, e["path"]):
                    theirs = os.path.join(self.store.saves_dir, m["id"], e["at"])
                    if vault._same_bytes(at, theirs if path == e["path"] else os.path.join(theirs, os.path.relpath(path, e["path"]))):
                        return True
        return False

    def report_commit(self, sha: str, shared: str) -> bool:
        """The same for a commit or a stash in the repository `shared` (see above). A command that throws work away itself
        always checks for itself: another one may have found the commit safe only because its files were still there.
        """
        if f"commit {sha} {shared}" in self.away and not self.meta.get("dangerous"):
            return True
        drops = self.meta.get("dangerous") and self.meta.get("git", True)  # `rm` deletes files, never commits
        for m in self.saves:
            if not m.get("pending"):
                if any(s.get("sha") == sha and _shared(s["root"]) == shared for s in m["steps"] if s["op"] in ("branch", "stash", "head")):
                    return True
            elif m.get("dangerous") and m.get("git") and not drops and not _silent(m):
                for s in m["steps"]:
                    refs = s["refs"] if s["op"] == "tree" else None
                    if refs and sha in (refs["head"], *refs["heads"].values(), *(x[0] for x in refs["stashes"])) \
                            and _shared(s["root"], refs["common"]) == shared:
                        return True
        return False


class Repo:
    """A repository before (the saved step) and after (now)."""

    def __init__(self, store: Store, step: dict[str, Any], meta: dict[str, Any], others: Others):
        self.store, self.step, self.meta, self.others = store, step, meta, others
        self.root = step["root"]
        self.there = os.path.exists(os.path.join(self.root, ".git"))
        common = step["refs"]["common"]
        self.git = self.root if self.there else common if common and os.path.isdir(common) else None
        self.now: RepoState | None = None
        # Commits git has cleaned up, or that were never fetched, may only be in the private store.
        self.env = {"GIT_ALTERNATE_OBJECT_DIRECTORIES": store.odb_path(step["odb"])}
        self.links = vault.Links(self.root)
        self.committed_since: set[str] = set()
        self.newer: dict[str, set[str]] = {}  # path -> versions committed or stashed while the command ran
        self.own_commits = 0                  # how many of the last dropped commits were made here
        self.touched = False                  # did any uncommitted file change?
        self._known: set[str] | None = None
        self._history: set[str] = set()       # contents that commits have for the paths in _asked
        self._asked: set[str] = set()

    def state(self) -> RepoState | None:
        if self.now is None and self.there:
            self.now = RepoState(self.root, self.store.odb(self.root)[1])
        return self.now

    def ask(self, args: list[str], **kw: Any) -> str | None:
        return git_out(self.git or self.root, args, env=self.env, **kw)

    def on_disk(self, p: str) -> bool:
        """Is there a file at `p`, itself and not something reached through a link that took a folder's place?"""
        full = os.path.join(self.root, p)
        return os.path.lexists(full) and not self.links.above(full)

    def known(self) -> set[str]:
        """Ids of the contents that exist now: working tree, index, HEAD, and anything committed or stashed since."""
        if self._known is not None:
            return self._known
        ids: set[str] = set()
        st = self.state()
        if st:
            ids |= {v[1] for v in ls_tree(self.root, st.tree, None, {"GIT_ALTERNATE_OBJECT_DIRECTORIES": st.odb}).values()}
            for line in (git_out(self.root, ["ls-files", "-s", "-z"], timeout=30) or "").split("\0"):
                ids.update(line.split()[1:2])
        if self.git:
            refs = self.step["refs"]
            if self.there and git_out(self.root, ["rev-parse", "-q", "--verify", "HEAD"]):
                ids |= {v[1] for v in ls_tree(self.root, "HEAD").values()}
            old = {*refs["heads"].values(), *(s[0] for s in refs["stashes"]), refs["head"]} - {None}
            have = self.ask(["cat-file", "--batch-check"], input_text="\n".join(sorted(old)) + "\n") or ""
            old = {x.split()[0] for x in have.splitlines() if not x.endswith("missing")}
            since = self._versions_in(["-n", "500", "--stdin"], "".join(f"^{x}\n" for x in sorted(old)))
            self.committed_since = {oid for _, oid in since}
            ids |= self.committed_since
            ids |= self._stash_blobs()
            before = {s[0] for s in refs["stashes"]}
            parked = self.parked()
            for sha in [s[0] for s in read_refs(self.git)["stashes"][:30] if s[0] not in before] + parked:
                since |= self.stash_files(sha)
            ids |= {oid for sha in parked for _, oid in self.stash_files(sha)}
            for p, oid in since:
                self.newer.setdefault(p, set()).add(oid)
        self._known = ids
        return ids

    def parked(self) -> list[str]:
        """Edits git put aside for a rebase or a merge that stopped at a conflict. It gives them back at the end."""
        out = []
        for name in ("rebase-merge/autostash", "rebase-apply/autostash", "MERGE_AUTOSTASH") if self.there else ():
            path = git_out(self.root, ["rev-parse", "--path-format=absolute", "--git-path", name])
            if path and os.path.isfile(path):
                with open(path, encoding="ascii", errors="replace") as f:
                    out.append(f.read().strip())
        return [x for x in out if re.fullmatch(r"[0-9a-f]{40,64}", x)]

    def _versions_in(self, args: list[str], text: str = "", deadline: float | None = None) -> set[tuple[str, str]]:
        """(path, content id) for every version of a file in the commits people can find."""
        head = ["HEAD"] if self.there and git_out(self.root, ["rev-parse", "-q", "--verify", "HEAD"]) else []
        stash = ["refs/stash"] if self.ask(["rev-parse", "-q", "--verify", "refs/stash"]) else []
        out = self.ask(["log", *VISIBLE, *stash, *head, "--raw", "--no-abbrev", "--no-renames", "-m", "--root", "--format=",
                        *args], input_text=text, timeout=5, deadline=deadline)
        rows = (line.partition("\t") for line in (out or "").splitlines() if line.startswith(":"))
        return {(path, info.split()[3]) for info, _, path in rows}

    def missing(self, shas: Iterable[str | None]) -> set[str]:
        """Which of these commits are in neither the repository nor the private store. None, if git is too slow to say."""
        wanted = sorted({x for x in shas if x})
        rows = self.ask(["cat-file", "--batch-check"], input_text="\n".join(wanted) + "\n") if wanted else ""
        return {x.split()[0] for x in (rows or "").splitlines() if x.endswith(" missing")}

    def blobs(self, oids: Iterable[str]) -> list[bytes]:
        """Contents by id, leaving out what isn't there (any more)."""
        return list(self.blobs_by_id(oids).values())

    def blobs_by_id(self, oids: Iterable[str]) -> dict[str, bytes]:
        wanted = sorted(set(oids) - {"", "0" * 40, "0" * 64})
        have = (self.ask(["cat-file", "--batch-check"], input_text="\n".join(wanted) + "\n") or "").splitlines() if wanted else []
        wanted = [x.split()[0] for x in have if x.split()[1:2] == ["blob"]]
        try:
            return read_blobs(self.git or self.root, wanted, self.env) if wanted else {}
        except (UndoError, OSError, subprocess.SubprocessError):
            return {}

    def base(self, p: str) -> bytes:
        """What the last commit had for this file before the command, or nothing."""
        head = self.step["refs"]["head"]
        rows = self.ask(["ls-tree", "--full-tree", head, "--", p], input_text=None) if head else None
        return (self.blobs([rows.split()[2]]) or [b""])[0] if rows else b""

    def lookalikes(self, p: str) -> list[bytes]:
        """Uncommitted files that `p` may have been renamed to earlier."""
        raw, ext = self.step["raw"], os.path.splitext(p)[1]
        paths = [q for q in raw if q != p and os.path.splitext(q)[1] == ext and raw[q][2] <= TOKEN_LIMIT]
        paths.sort(key=lambda q: os.path.basename(q) != os.path.basename(p))
        return list(self.old_contents(paths[:30]).values())

    def _stash_blobs(self) -> set[str]:
        """`git log` only sees the newest stash, so list the others too."""
        stashes = [s[0] for s in read_refs(self.git or self.root)["stashes"][:30]]
        rows = self.ask(["rev-list", "--no-walk", "--parents", *stashes]) if stashes else ""
        parts: list[str] = []
        for line in (rows or "").splitlines():
            sha, _, *more = line.split()  # what was staged and what was untracked are commits of their own
            parts += [sha, *more]
        out = self.ask(["log", "--no-walk", "--first-parent", "-m", "--root", "--raw", "--no-abbrev", "--no-renames", "--format=",
                        *parts]) if parts else ""
        return {x.split()[3] for x in (out or "").splitlines() if x.startswith(":")}

    def stash_files(self, sha: str) -> set[tuple[str, str]]:
        """(path, content id) of what a stash holds beyond the commit it was made on."""
        found: set[tuple[str, str]] = set()
        staged = [sha + "^2"] if self.ask(["rev-parse", "-q", "--verify", sha + "^2"]) else []
        for part in [sha, *staged]:  # a version that was only staged is in the second parent
            toks = (self.ask(["diff-tree", "-r", "-z", "--raw", "--no-abbrev", "--no-renames", sha + "^1", part]) or "").split("\0")
            found |= {(p, info.split()[3]) for info, p in zip(toks[::2], toks[1::2]) if info.startswith(":")}
        if self.ask(["rev-parse", "-q", "--verify", sha + "^3"]):  # untracked files live in a third parent
            found |= {(p, v[1]) for p, v in ls_tree(self.git or self.root, sha + "^3", None, self.env).items()}
        return {x for x in found if set(x[1]) != {"0"}}

    def stash_lost(self, sha: str, popped: bool) -> bool:
        """Is anything that was in this dropped stash gone?"""
        held = self.stash_files(sha)
        if not held:
            return bool(self.missing([sha]))
        files = {x for x in held if x[1] not in self.known()}
        present = self.in_worktrees(files) if files else set()
        files = {x for x in files if x[1] not in present}
        return bool(files) and not (popped and self.put_to_use(sha, files))

    def put_to_use(self, sha: str, files: set[tuple[str, str]]) -> bool:
        """Did a popped stash's changes make it into these files, merged with other edits or edited further since?"""
        try:
            was = {p: v[1] for p, v in ls_tree(self.git or self.root, sha + "^1", sorted({p for p, _ in files}), self.env).items()}
        except UndoError:
            return False
        later = {p: self.newer.get(p, set()) for p, _ in files}
        blobs = self.blobs_by_id([*was.values(), *(oid for _, oid in files), *(x for v in later.values() for x in v)])
        tops = self.worktrees()
        for p, oid in files:
            now = [blobs[x] for x in later[p] if x in blobs] + [read_file(os.path.join(top, p)) or b"" for top in tops]
            if oid not in blobs or not any(draft_of(blobs[oid], x, blobs.get(was.get(p, ""), b"")) for x in now):
                return False
        return True

    def worktrees(self) -> list[str]:
        rows = (self.ask(["worktree", "list", "--porcelain"]) or "").splitlines()
        return [x[len("worktree "):] for x in rows if x.startswith("worktree ")][:20]

    def in_worktrees(self, files: set[tuple[str, str]]) -> set[str]:
        """Which of these contents are on disk here (known() leaves out big and secret files) or in another worktree of
        this repository, where a stash can be popped too.
        """
        found: set[str] = set()
        for top in self.worktrees():
            here = [p for p, _ in files if os.path.isfile(os.path.join(top, p))]
            if here:
                now = vault._hashes(top, here, filters=True)
                found |= {oid for p, oid in files if now.get(p) == oid}
        return found

    def in_history(self, pairs: Iterable[tuple[str, str]]) -> set[str]:
        """Which of these (path, id) contents some commit already has. Slower, so only for what looks lost."""
        paths = [p for p in dict.fromkeys(x[0] for x in pairs) if p not in self._asked] if self.git else []
        stop = time.monotonic() + 5  # for all of them together: the hook has to finish in time
        for k in range(0, len(paths), 200):
            some = [f":(top,literal){p}" for p in paths[k:k + 200]]
            self._history |= {oid for _, oid in self._versions_in(["--", *some], deadline=stop)}
        self._asked.update(paths)
        return self._history

    def went_back(self, p: str) -> bool:
        """Does `p` hold a version now that git had before the command?"""
        now = vault._hashes(self.root, [p], filters=True)[p] if self.there else None
        self.known()  # fills in committed_since
        return bool(now) and now not in self.committed_since and now in self.in_history([(p, now)])

    def surviving(self, paths: list[str]) -> set[str]:
        """Which of these files' old contents still exist somewhere."""
        raw = self.step["raw"]
        found = {p for p in paths if raw[p][1] in self.known()}
        rest = [p for p in paths if p not in found]
        spots = {p: self.others.places(os.path.join(self.root, p)) for p in rest}
        hashed = vault._hashes(self.git or self.store.path, sorted({s for v in spots.values() for s in v}), filters=False) \
            if any(spots.values()) else {}
        found |= {p for p in rest if any(hashed.get(s) == raw[p][1] for s in spots[p])}
        rest = [p for p in rest if p not in found and p not in self.step["filtered"]]
        if rest and self.git:
            ids = self.in_history((p, raw[p][1]) for p in rest)
            found |= {p for p in rest if raw[p][1] in ids}
            rest = [p for p in rest if p not in found]
            if rest and (os.path.exists(os.path.join(self.root, ".gitattributes"))
                         or git_out(self.git, ["config", "core.autocrlf"]) in ("true", "input")):
                # Line-ending rules give committed text another id. That takes a git process per file, so not for ever.
                blobs, have, stop = self.old_contents(rest), self.known() | ids, time.monotonic() + 2

                def committed(p: str) -> bool:
                    return time.monotonic() < stop and _as_committed(self.git or "", p, blobs[p]) in have

                with ThreadPoolExecutor(4) as pool:
                    found |= {p for p, yes in zip(blobs, pool.map(committed, blobs)) if yes}
        # Moved and then edited: the file it became holds most of the text.
        for p in [p for p in rest if p not in found and spots.get(p)]:
            old = self.old_contents([p]).get(p)
            came = [s for s in spots[p] if os.stat(s).st_ctime >= self.meta["time"]]  # it wasn't there all along
            if old and is_text(old) and any(share_kept(old, read_file(s) or b"") >= 0.5 for s in came):
                found.add(p)
        return found

    def old_contents(self, paths: list[str]) -> dict[str, bytes]:
        raw = self.step["raw"]
        try:
            blobs = vault._saved_blobs(self.store, self.step, list({raw[p][1] for p in paths})) if paths else {}
        except (UndoError, OSError, subprocess.SubprocessError):
            return {}
        return {p: blobs[raw[p][1]] for p in paths}

    def only_gits_merge(self, p: str, old: bytes) -> bool:
        """Was this conflicted file just as git left it, with nothing resolved by hand?"""
        stages = self.step["unmerged"].get(p)
        if not stages or not self.git:
            return False

        def bare(data: bytes) -> list[bytes]:
            return [x for x in data.splitlines() if not re.match(rb"(<{7}|={7}|>{7}|\|{7})", x)]

        try:
            blobs = read_blobs(self.git, [x for x in stages if x], self.env)
            with tempfile.TemporaryDirectory() as d:
                names = []
                for k in (1, 0, 2):  # ours, base, theirs
                    names.append(os.path.join(d, str(k)))
                    with open(names[-1], "wb") as f:
                        f.write(blobs.get(stages[k], b"") if stages[k] else b"")
                for style in ([], ["--diff3"], ["--zdiff3"]):
                    r = subprocess.run(["git", "merge-file", "-p", *style, *names], capture_output=True, timeout=10)
                    if bare(r.stdout) == bare(old):
                        return True
        except (UndoError, OSError, subprocess.SubprocessError):
            pass
        return False

    def compare(self, lost: Losses, others: Others) -> tuple[list[str], list[str]]:
        """Fill in `lost`. Returns (paths really lost, paths merely worth keeping), relative to the root."""
        raw, quiet = self.step["raw"], []
        moved = [p for p in raw_changes(self.root, raw, raw)
                 if not others.report(os.path.join(self.root, p), raw[p][2], raw[p][1])]
        self.touched = bool(moved)
        if not moved:
            return [], []
        now = vault._hashes(self.root, [p for p in moved if self.on_disk(p)], filters=False)
        quiet += [p for p in moved if now.get(p) == raw[p][1]]  # only permissions changed
        rest = [p for p in moved if now.get(p) != raw[p][1]]
        alive = self.surviving(rest)
        for p in rest:
            full = os.path.join(self.root, p)
            there = p in alive or in_trash(self.meta, full, raw[p][2], raw[p][1]) and found_in_trash(
                self.meta, full, raw[p][2], raw[p][1])
            if now.get(p) is None and there is not False:
                others.moved[full] = raw[p][1], bool(there)
        rest = [p for p in rest if p not in alive]
        rest = [p for p in rest if now.get(p) is not None
                or not in_trash(self.meta, os.path.join(self.root, p), raw[p][2], raw[p][1])]
        st = self.state()
        mine = origin.own(self.store, self.meta, {os.path.join(self.root, p): raw[p][3] for p in rest if now.get(p) is None})
        old = self.old_contents([p for p in rest if now.get(p) is not None or p in self.step["unmerged"] or p in self.newer])
        really = []
        for p in rest:
            full = os.path.join(self.root, p)
            before = old.get(p)
            if before is not None and self.only_gits_merge(p, before):
                continue
            if others.moved_on(full) or before is not None and p in self.newer and now.get(p) not in self.newer[p] and any(
                    draft_of(before, x, self.base(p)) for x in self.blobs(self.newer[p])):
                quiet.append(p)  # edited further while the command ran, and that version is safe
                continue
            if now.get(p) is None:
                if is_log(p) or full in mine:
                    quiet.append(p)
                    lost.tidied += [full] if full in mine else []
                    continue
                lost.deleted.append(full)
            elif now[p] not in self.committed_since and (
                    (st and p not in st.raw) or now[p] in self.in_history([(p, now[p])])):
                if before is not None and is_text(before) and only_layout(before, read_file(full) or b""):
                    quiet.append(p)
                    continue
                if not self.meta.get("git", True) and not aims_at(self.meta, full):
                    quiet.append(p)  # only git does that, and this command can't have run it
                    continue
                lost.discarded.append(full)  # back to a version git already had
            else:
                v = verdict(full, before, read_file(full), age=self.meta["time"] - raw[p][3] / 1e9,
                            ignored=p in self.step["ignored"])
                if v == "quiet":
                    quiet.append(p)
                if v != "replaced":
                    continue
                lost.replaced.append(full)
            really.append(p)
        # Undo takes away a link that replaced a folder, so it has to bring back everything the folder held.
        swapped = {self.links.above(os.path.join(self.root, p)) for p in really} - {None}
        if swapped:
            really += [p for p in raw if p not in really and self.links.above(os.path.join(self.root, p)) in swapped]
        for group in (really, quiet):  # a file moved on top of another: undoing one has to put both back
            homes = {now.get(q) for q in group} - {None}
            group += [p for p in moved if p in alive and now.get(p) is None and raw[p][1] in homes]
        return really, quiet

    def compare_staged(self, lost: Losses, others: Others, gone_too: list[str]) -> tuple[list[str], list[str]]:
        """The same for versions that were only staged: `git add`, then the file was edited further or put back.

        `gone_too` are the files whose version on disk was lost.
        """
        step = self.step
        if not self.there or not step["index"] or not step["staged"] or not self.meta.get("git", True):
            return [], []
        was = {p: v[1] for p, v in ls_tree(self.root, step["index"], step["staged"], self.env).items() if v[0] != "160000"}
        rows = vault._index_now(self.root, step["staged"])
        if any(x.endswith(("1;", "2;", "3;")) for x in rows.values()):
            return [], []  # in the middle of a merge
        now = {p: x.split()[1] for p, x in rows.items()}
        gone = [p for p, oid in was.items() if now.get(p) != oid and step["raw"].get(p, [0, ""])[1] != oid and not is_log(p)]
        gone = [p for p in gone if p not in step["raw"]
                or not others.report(os.path.join(self.root, p), step["raw"][p][2], step["raw"][p][1], staged=True)]
        st = self.state() if gone else None  # reading the whole repository again is slow, so only when it matters
        gone = [p for p in gone if was[p] not in self.known()]
        if not gone or not st:
            return [], []
        env = {"GIT_ALTERNATE_OBJECT_DIRECTORIES": st.odb + os.pathsep + self.store.odb_path(step["odb"])}
        have = self.in_history([(p, x) for p in gone for x in (was[p], now.get(p)) if x])
        gone = [p for p in gone if was[p] not in have]
        # Staging a newer version over it is how work goes on. Going back to a committed one throws it away.
        back = {p for p in gone if p not in now or now[p] in have and now[p] not in self.committed_since}
        ids = sorted({was[p] for p in gone})
        rows = (git_out(self.root, ["cat-file", "--batch-check"], input_text="\n".join(ids) + "\n", env=env) or "") if ids else ""
        absent = {x.split()[0] for x in rows.splitlines() if x.endswith(" missing")}
        blobs = read_blobs(self.root, [x for x in ids if x not in absent], env) if ids else {}
        really, quiet = [], []
        for p in gone:
            full = os.path.join(self.root, p)
            if was[p] in absent:  # the command cleaned up git's storage, and nothing said it would: there's no copy
                lost.uncopied += [full] if p in back else []
                continue
            old = blobs[was[p]]
            new = read_file(full) if self.on_disk(p) else None
            if new is not None and is_text(old) and text_kept(old, new):
                continue  # part of the file was staged, and all of it is still there
            base, later = self.base(p), [new] if new is not None else []
            if p in step["raw"] and p not in gone_too:
                later += self.old_contents([p]).values()  # what was on disk, which wasn't lost
            if p not in back or any(draft_of(old, x, base) for x in later) or (
                    not self.touched and any(draft_of(old, x, base, 0.8) for x in self.lookalikes(p))):
                quiet.append(p)  # an earlier draft
                continue
            lost.unstaged.append(full)
            really.append(p)
        return really, quiet

    def scene(self) -> list[str]:
        """Every path the command changed, for undoing a reset or a checkout as a whole."""
        step, st = self.step, self.state()
        if not st:
            return [*step["raw"], *step["gone"]]
        env = {"GIT_ALTERNATE_OBJECT_DIRECTORIES": st.odb + os.pathsep + self.store.odb_path(step["odb"])}
        same_head = step["refs"]["head"] == git_out(self.root, ["rev-parse", "-q", "--verify", "HEAD"])

        def diff(a: str | None, b: str | None) -> list[tuple[str, str]]:
            if not a or not b or a == b:
                return []
            out = git_out(self.root, ["diff-tree", "-r", "-z", "--name-status", "--no-renames", a, b], env=env, timeout=30)
            toks = [t for t in (out or "").split("\0") if t]
            return list(zip(toks[::2], toks[1::2]))

        mine = {*step["raw"], *step["gone"], *step["staged"]}
        paths = [p for s, p in diff(step["tree"], st.tree) if s != "A" or p in mine]
        paths += [p for _, p in diff(step["index"], st.index)]
        return [p for p in paths if same_head or p in mine]  # the rest comes back with the old commit

    def missing_too(self) -> list[str]:
        """Committed files that disappeared alongside the lost ones: git has them, but undo can save a step."""
        step, st = self.step, self.state()
        return [p for p in st.gone if p not in step["gone"] and p not in step["raw"]] if st else []

    # --- commits, branches and stashes

    def refs(self, save: Save, lost: Losses, danger: bool, others: Others, skip: set[str] | None) -> bool:
        """Add steps that restore dropped commits and stashes. True if HEAD has to move back too.

        `skip` names branches another worktree in this save reports; None leaves them, and stashes, all to it.
        """
        if not self.git:
            return False
        old, git = self.step["refs"], self.git
        new = read_refs(git)
        if old == new:
            return False
        refs_before, shared = len(lost.refs), _shared(git, old["common"])
        uses_git = self.meta.get("git", True) and skip is not None
        on = vault._branch_name(old["on"])
        moved = self.there and (old["head"], old["on"]) != (new["head"], new["on"])
        # The branch's own log, if it's still checked out: HEAD's also has every `git switch`, even to the same branch.
        kinds = self._how_moved(old["on"] if old["on"] and old["on"] == new["on"] else "HEAD", old["head"]) if moved else []
        jumped = moved and _dropped_work(kinds)

        branches = {n: sha for n, sha in old["heads"].items() if new["heads"].get(n) != sha and n not in (skip or ())
                    and not others.report_commit(sha, shared) and not (n == on and old["on"] == new["on"] and new["heads"].get(n))} if uses_git else {}
        left = {s[0] for s in new["stashes"]}
        stashes = [s for s in old["stashes"] if s[0] not in left and not others.report_commit(s[0], shared)] if uses_git else []
        stashes = [s for k, s in enumerate(stashes) if self.stash_lost(s[0], popped=k < self.meta.get("popped", 0))]
        # Cleaned up already, and never copied. That can't be undone, so there's no point in offering it.
        nowhere = self.missing([old["head"], *branches.values(), *(s[0] for s in stashes)])
        dropped = set()

        def tell(sha: str, what: str) -> None:
            dropped.add(sha)
            (lost.vanished if sha in nowhere else lost.refs).append(what)

        drafts = False
        for name, sha in branches.items():
            fate = self.fate(sha) if name not in new["heads"] or _dropped_work(self._how_moved(name, sha)) else ""
            drafts = drafts or fate == "draft"
            if fate == "lost":
                tell(sha, f"the commits on branch {name}")
        fate = self.fate(old["head"], here=True) if old["head"] and jumped and on not in branches \
            and not others.report_commit(old["head"], shared) else ""
        drafts = drafts or fate == "draft"
        if fate == "lost":
            n = self.own_commits
            tell(old["head"], f"{n or 'some'} commit{'' if n == 1 else 's'}" + (f" on {on}" if on else ""))
        gone = not self.there and old["head"] and old["common"]
        if gone and not old["on"] and self.fate(old["head"], here=True) == "lost":
            tell(old["head"], f"the commits checked out in {self.root}")
        for sha, msg in stashes:
            tell(sha, f'stash "{msg}"')
        if uses_git:  # what this command dropped without losing anything
            kept = {s[0] for s in old["stashes"] if s[0] not in left} | {*branches.values()} | ({old["head"]} if jumped else set())
            others.moved.update({f"commit {sha} {shared}": (sha, True) for sha in kept - dropped if sha})

        if not (danger or len(lost.refs) > refs_before or drafts):
            return False
        for name, sha in branches.items():
            if sha not in nowhere:
                save.add_branch(git, name, sha, new["heads"].get(name))
        for sha, msg in stashes:
            if sha not in nowhere:
                save.add_stash(git, sha, msg)
        if old["head"] in nowhere:
            return False
        if gone:
            save.add_worktree(git, self.root, old["head"], old["on"])
        elif old["head"] and jumped:
            save.add_head_at(git, old["head"], old["on"], new["head"], new["on"])
            return True
        return False

    def _how_moved(self, ref: str, since: str | None) -> list[str]:
        """Reflog messages for each move of `ref` since it was at `since`, newest first."""
        out = git_out(self.git or self.root, ["reflog", "-n", "60", "--format=%H%x09%gs", ref, "--"]) or ""
        moves = []
        for line in out.splitlines():
            sha, _, what = line.partition("\t")
            if sha == since and moves:
                break
            moves.append(what)
        return moves

    def whose(self, sha: str, here: bool) -> str:
        """Whose work is in the commits that only `sha` leads to? "" if there are none, "theirs" if they came in as
        someone's pull request, were only checked out to have a look, or are merges git made without help. Else "ours".
        """
        refs = self.step["refs"]
        self.own_commits = 0
        rows = self.ask(["rev-list", "-n", "500", "--parents", sha, "--not", "--branches", "--remotes", "--tags",
                         *(["HEAD"] if self.there else []), *refs.get("pulls", [])])
        if rows is None:
            return "ours"
        every = commits = [x.split() for x in rows.splitlines()]
        if here and refs["on"] is None and refs.get("made") is not None:
            commits = [c for c in commits if c[0] in refs["made"]]
        plain = [c[0] for c in commits if len(c) < 3]
        self.own_commits = len(plain) or len(commits)
        if plain or len(commits) == 500:
            return "ours"
        # `merge-tree` stores what it makes, and that mustn't be in the user's repository.
        env = {"GIT_OBJECT_DIRECTORY": self.store.odb_path(self.step["odb"]), "GIT_ALTERNATE_OBJECT_DIRECTORIES":
               self.ask(["rev-parse", "--path-format=absolute", "--git-path", "objects"]) or ""}
        for merge, *parents in (c for c in commits if len(c) > 2):
            made = git_out(self.git or self.root, ["merge-tree", "--write-tree", "--no-messages", *parents], env=env) \
                if len(parents) == 2 else None
            if made is None or made != self.ask(["rev-parse", merge + "^{tree}"]):
                return "ours"  # conflicts were resolved, or this git is too old to tell
        return "theirs" if every else ""

    def fate(self, sha: str, *, here: bool = False) -> str:
        """What became of a dropped commit's own work: "" (all still there), "draft" (its changes live on in newer
        versions, as after a squash merge) or "lost". `here` means it was checked out.
        """
        git = self.git or self.root
        whose = self.whose(sha, here)
        if whose != "ours":
            return "draft" if whose else ""
        if self.ask(["for-each-ref", "--count=1", "--contains", sha, "refs/heads", "refs/remotes", "refs/tags"]):
            return ""
        base = None
        for tip in [x for x in (git_out(self.root, ["rev-parse", "-q", "--verify", "HEAD"]) if self.there else None,
                                *read_refs(git)["heads"].values()) if x][:20]:
            b = self.ask(["merge-base", sha, tip])
            if b and (not base or self.ask(["merge-base", base, b]) == base):
                base = b  # the closest point still on a branch
        # Unrelated to anything else? Then everything on it counts, not just its last commit: compare with an empty tree.
        base_tree = base or self.ask(["hash-object", "-t", "tree", "--stdin"], input_text="")
        out = self.ask(["diff-tree", "-r", "--raw", "--no-abbrev", "--no-renames", "-z",
                        *([base_tree, sha] if base_tree else ["--root", "--no-commit-id", sha])])
        if out is None:
            return "lost" if self.missing([sha]) else ""
        toks = out.split("\0")
        rows = [(p, *info.split()[2:4]) for info, p in zip(toks[::2], toks[1::2]) if info.startswith(":")]
        rows = [(p, was, oid) for p, was, oid in rows if set(oid) != {"0"} and oid not in self.known()]
        have = self.in_history([(p, oid) for p, _, oid in rows]) if rows else set()
        rows = [x for x in rows if x[2] not in have]
        if not rows:
            return ""
        # Not that exact version, then. Did its changes end up in a later one?
        soft = here and self.there and not self.touched  # a reset that left the files alone
        tips = self.ask(["rev-parse", "-q", "--verify", "HEAD"]) if self.there else None
        others = (self.ask(["for-each-ref", "--format=%(objectname)", "refs/remotes/origin/HEAD", "refs/remotes/origin/main",
                            "refs/remotes/origin/master", "refs/heads/main", "refs/heads/master"]) or "").split()
        paths = [p for p, _, _ in rows]
        places = [ls_tree(git, t, paths, self.env) for t in dict.fromkeys([tips, *others]) if t and t != sha]
        history: dict[str, list[str]] = {}  # among them, the commit a squash merge made
        for p, oid in self._versions_in(["-n", "300", *([f"^{base}"] if base else []), "--", *(f":(top,literal){p}" for p in paths[:200])]):
            history.setdefault(p, []).append(oid)
        for p, was, oid in rows[:200]:
            old, base_text = (self.blobs([oid]) or [b"\0"])[0], (self.blobs([was]) or [b""])[0]
            later = self.blobs([v[p][1] for v in places if p in v] + history.get(p, [])[:60])
            disk = read_file(os.path.join(self.root, p)) if self.there and self.on_disk(p) else None
            if soft and disk is not None and draft_of(old, disk, base_text):
                continue  # committed, then edited further
            later += [disk] if disk is not None else []
            if not any(draft_of(old, x, base_text, 0.9) for x in later) and not (
                    soft and any(draft_of(old, x, base_text, 0.8) for x in self.lookalikes(p))):
                return "lost"
        return "draft" if len(rows) <= 200 else "lost"


# ---------------------------------------------------------------- plain copies

def compare_copy(at: str, e: dict[str, Any], repos: list[Repo], meta: dict[str, Any], lost: Losses, others: Others,
                 unneeded: list[str]) -> bool:
    """Compare one copied file or folder with what's there now. True if the copy is still needed."""
    path, keep = e["path"], False
    after: dict[str, Any] = {}
    pairs = [("", at)] if not e["dir"] else [
        (os.path.relpath(os.path.join(t, f), at), os.path.join(t, f)) for t, _, fs in os.walk(at) for f in fs]
    pairs = _drop_spoiled(pairs, e, meta, lost, unneeded)
    missing = []
    links = vault.Links("")
    differ = [(copy, os.path.join(path, rel) if rel else path) for rel, copy in pairs]
    differ = [(copy, dst) for copy, dst in differ if not _untouched(copy, dst) and not vault._same(copy, dst)
              and not others.report(dst, os.lstat(copy).st_size, at=copy)]
    safe = _elsewhere(differ, repos, others)
    if any(m.get("pending") for m in others.saves):
        for copy, dst in differ:
            size = os.lstat(copy).st_size
            there = dst in safe or in_trash(meta, dst, size) and found_in_trash(meta, dst, size, content_id(copy))
            if not os.path.lexists(dst) and there is not False:
                others.moved[dst] = content_id(copy), bool(there)
    for copy, dst in differ:
        if dst in safe:
            continue
        if not os.path.lexists(dst) or os.path.isdir(dst) or links.above(dst):
            if not in_trash(meta, dst, os.lstat(copy).st_size, content_id(copy) if _unsure(meta) else None):
                if not is_log(dst) and not others.moved_on(dst):
                    missing.append(dst)
                keep = True
            continue
        old, new = read_file(copy), read_file(dst)
        inside = {r.root: r for r in repos if under(dst, r.root)}
        ignored = any(_ignored(r, os.path.relpath(dst, r.root)) for r in inside.values())
        if inside and not ignored and meta.get("git", True) and not (
                old is not None and new is not None and is_text(old) and only_layout(old, new)):
            root = max(inside, key=len)
            if inside[root].went_back(os.path.relpath(dst, root)):
                lost.discarded.append(dst)  # back to a version git already had
                keep = True
                continue
        v = verdict(dst, old, new, age=meta["time"] - os.lstat(copy).st_mtime, ignored=ignored)
        if v:
            if v == "replaced":
                lost.replaced.append(dst)
            keep = True
    mine = origin.own(others.store, meta, {dst: os.lstat(copy).st_mtime_ns for copy, dst in differ if dst in missing})
    lost.tidied += sorted(mine)
    missing = [p for p in missing if p not in mine]
    whole = e["dir"] and missing and (not os.path.isdir(path) or os.path.islink(path))
    lost.deleted += [path] if whole else missing
    for rel, _ in pairs:
        dst = os.path.join(path, rel) if rel else path
        if os.path.isfile(dst):
            st = os.lstat(dst)
            after[rel] = [st.st_size, st.st_mtime_ns]
    e["after"] = after
    return keep


def _ignored(r: Repo, rel: str) -> bool:
    return rel in r.step["ignored"] or any(under(rel, d) for d in r.step.get("whole", []))


def _drop_spoiled(pairs: list[tuple[str, str]], e: dict[str, Any], meta: dict[str, Any], lost: Losses,
                  unneeded: list[str]) -> list[tuple[str, str]]:
    """Leave out hard links whose file was written to in place: they no longer hold the old content."""
    linked, good = e.get("linked", {}), []
    for rel, copy in pairs:
        st = os.lstat(copy)
        if rel not in linked or [st.st_size, st.st_mtime_ns] == linked[rel]:
            good.append((rel, copy))
            continue
        dst = os.path.join(e["path"], rel) if rel else e["path"]
        size, mtime = linked[rel]
        if not os.path.lexists(dst):
            lost.uncopied.append(dst)
        elif st.st_size * 2 < size and meta["time"] - mtime / 1e9 > FRESH and not is_log(dst):
            with open(copy, "rb") as f:
                if is_text(f.read(8000)):
                    lost.cut.append(dst)
        unneeded.append(copy)
        del linked[rel]
    return good


def _untouched(copy: str, dst: str) -> bool:
    try:
        a, b = os.lstat(copy), os.lstat(dst)
        return (a.st_size, a.st_mtime_ns, a.st_mode) == (b.st_size, b.st_mtime_ns, b.st_mode)
    except OSError:
        return False


def _elsewhere(pairs: list[tuple[str, str]], repos: list[Repo], others: Others) -> set[str]:
    """Which files (copy, original path) still exist where the command could have put them, or in git."""
    safe: set[str] = set()
    for r in repos:
        mine = [(c, d) for c, d in pairs if under(d, r.root) and d not in safe]
        if not mine or not r.git:
            continue
        ids = vault._hashes(r.git, [c for c, _ in mine], filters=False)
        rels = {d: os.path.relpath(d, r.root) for _, d in mine}
        safe |= {d for c, d in mine if ids[c] in r.known()}
        left = [(rels[d], ids[c] or "") for c, d in mine if d not in safe]
        have = r.in_history(left) if left else set()
        safe |= {d for c, d in mine if ids[c] in have}
        st, common = r.state(), r.step["refs"]["common"]
        extra = [os.path.join(r.root, p) for p in st.secrets + st.left_out] if st else []
        for c, d in mine:
            spots = extra + ([os.path.join(os.path.dirname(common), rels[d])] if common else [])
            if d not in safe and any(s != d and vault._same_bytes(c, s) for s in spots):
                safe.add(d)
    for c, d in pairs:
        if d not in safe and any(vault._same_bytes(c, s) for s in others.places(d)):
            safe.add(d)
    return safe


def _uncopied(meta: dict[str, Any], others: Others) -> list[str]:
    """Files there was no copy of that are gone, and weren't moved or put in the Trash. One that was committed or stashed
    counts too: with nothing to compare it with, it could be something else that was written over it first.
    """
    was = meta.get("uncopied_meta", {})  # path -> [disk, inode, size], which stay the same when a file is moved
    return [p for p in meta.get("uncopied", []) if not os.path.lexists(p) and not (p in was and (
        any(vault.identity(s) == was[p] for s in others.places(p)) or in_trash(meta, p, was[p][2], was=was[p])))]


# ---------------------------------------------------------------- the whole command

def settle(store: Store, meta: dict[str, Any], *, peek: bool = False) -> tuple[dict[str, Any] | None, Losses]:
    """Compare with now. Keeps the save only if something was lost or overwritten.

    With `peek`, the command may still be running: only look, and leave everything as it is.
    """
    meta, lost, unneeded = copy.deepcopy(meta) if peek else meta, Losses(), []
    others = Others(store, meta)
    folder = os.path.join(store.saves_dir, meta["id"])
    repos = [Repo(store, s, meta, others) for s in meta["steps"] if s["op"] == "tree"]
    entries, behind = [], []
    for s in meta["steps"]:
        for e in s["entries"] if s["op"] == "files" else []:
            at = os.path.join(folder, e["at"])
            if compare_copy(at, e, repos, meta, lost, others, unneeded):
                entries.append(e)
            elif os.path.islink(e["path"]) or vault.Links("").above(e["path"]):
                behind.append(e)
            else:
                unneeded.append(at)
    keep: list[dict[str, Any]] = []
    lost.uncopied += _uncopied(meta, others)

    found = []
    for r in repos:
        really, quiet = r.compare(lost, others)
        for group, more in zip((really, quiet), r.compare_staged(lost, others, list(really))):
            group += [p for p in more if p not in really and p not in quiet]
        found.append((r, really, quiet))
    if entries or any(really for _, really, _ in found):  # needed too, if undo replaces the link they're behind
        entries += behind
    else:
        unneeded += [os.path.join(folder, e["at"]) for e in behind]
    if entries:
        keep.append({"op": "files", "entries": entries})
    lost.unstaged = [p for p in lost.unstaged if p not in lost.discarded + lost.deleted + lost.replaced]

    commits = Save(store, meta["label"], meta["cwd"], time.monotonic() + 6)  # only used to collect steps
    owners: dict[str, str] = {}  # worktrees share their branches and stashes: the first one in the list reports those
    for r, really, quiet in found:
        shared = os.path.realpath(r.step["refs"]["common"] or os.path.join(r.root, ".git"))
        first = owners.setdefault(shared, r.root) == r.root
        checked_out = {vault._branch_name(x.step["refs"]["on"]) or "" for x in repos if x is not r and x.there and x.git}
        discards = any(under(p, r.root) for p in lost.discarded)
        refs_before = len(lost.refs)
        commits.odb = r.step["odb"]
        head = r.refs(commits, lost, discards or (bool(really or quiet or entries) and not r.there), others, checked_out if first else None)
        whole = discards or head or len(lost.refs) > refs_before
        if really or (whole and r.there):
            if any(e["dir"] and under(r.root, e["path"]) for e in entries):
                continue  # the entire repository was copied
            if not r.there and r.step.get("gitfile"):  # a whole submodule is gone: its clean files are needed as well
                keep.append({**r.step, "scope": None})
                continue
            scope = {*really, *(r.scene() if whole else r.missing_too())}
            keep.append(vault.seal({**r.step, "scope": sorted(scope)}))
        elif quiet:
            keep.append(vault.seal({**r.step, "scope": quiet}))
        else:
            continue
        if r.there:
            try:
                store.hold_files(r.step, keep[-1]["scope"], commits.deadline)
            except (vault.SaveError, UndoError):
                pass  # git still has these for a while
    push.settle(meta, repos, commits, lost)
    whole_folders = {e["path"] for e in entries if e["dir"]} & set(lost.deleted)
    lost.deleted = [p for p in lost.deleted if not any(p != d and under(p, d) for d in whole_folders)]
    if peek:
        return None, lost
    others.note_moves()
    origin.after(store, meta)
    for p in unneeded:
        if os.path.isdir(p) and not os.path.islink(p):
            vault._rmtree(p)
        elif os.path.lexists(p):
            os.unlink(p)
    meta["steps"] = keep + commits.meta["steps"]
    meta["reported"] = lost.files()
    meta["pending"], meta["settled"] = False, time.time()
    meta["loud"] = lost.loud() and bool(meta["steps"])
    meta["bytes"] = sum(vault.tree_size(os.path.join(folder, e["at"])) for e in entries)
    meta.pop("uncopied", None)
    meta.pop("uncopied_meta", None)
    if not meta["steps"]:
        store.delete(meta)
        return None, lost
    store.write_meta(folder, meta)
    try:
        store.prune(keep_id=meta["id"], force=meta["bytes"] > 100 * vault.MIB)
    except OSError:
        pass  # tidying up can wait
    return meta, lost


def a_few(paths: list[str], show: Callable[[str], str]) -> str:
    paths = sorted(set(paths))
    return ", ".join(show(p) for p in paths[:3]) + (f" and {len(paths) - 3} more" if len(paths) > 3 else "")


def describe(lost: Losses, show: Callable[[str], str]) -> str:
    """One plain sentence about what was lost."""
    parts = [f"{what} {a_few(paths, show)}" for what, paths in (
        ("deleted", lost.deleted), ("threw away uncommitted edits to", lost.discarded),
        ("threw away staged edits to", lost.unstaged), ("overwrote", lost.replaced)) if paths]
    if lost.refs:
        parts.append("dropped " + ", ".join(lost.refs[:3]) + (" and more" if len(lost.refs) > 3 else ""))
    return "; ".join(parts)
