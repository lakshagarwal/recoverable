"""
Reads a repository's uncommitted work without changing the repository.
"""

from __future__ import annotations

import fnmatch
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

MIB = 1024 * 1024
GIT_TIMEOUT = 4
TREE_FILE_BYTES = 10 * MIB     # in a repository save, bigger files are kept as plain copies or hard links instead
TREE_BYTES = 60 * MIB
TREE_FILES = 10000
FOLDER_FILES = 500             # an ignored folder with more files than this is copied whole instead

STRIPPED_GIT_ENV = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_PREFIX",
    "GIT_EXTERNAL_DIFF", "GIT_SSH", "GIT_SSH_COMMAND", "GIT_PAGER", "GIT_LITERAL_PATHSPECS",
)

SECRET_GLOBS = (
    ".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "id_rsa*", "id_ed25519*",
    "id_ecdsa*", "*.keystore", "*.jks", "credentials*.json", "service-account*.json",
    "*.kdbx", ".npmrc", ".pypirc", ".netrc",
)
SECRET_OK = (
    ".env.example", ".env.sample", ".env.template", ".env.dist", ".env.defaults",
    "cacert.pem", "ca-certificates.pem", "ca-bundle.pem", "roots.pem", "cert.pem",
)

# Rebuildable folders and files. Only trusted when git also ignores them.
REGEN_DIRS = {
    "node_modules", ".next", ".nuxt", ".svelte-kit", ".turbo", ".parcel-cache",
    ".vite", ".angular", ".expo", ".wrangler", ".vercel", "dist", "build", "out",
    ".output", "target", "coverage", ".nyc_output", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", ".tox", ".nox", ".venv", "venv", ".gradle",
    "DerivedData", ".cache", ".eggs", "cdk.out", "htmlcov", "test-results", "playwright-report", "blob-report", "allure-results",
    "storybook-static", "obj", ".terraform", ".pnpm-store", ".ipynb_checkpoints", "vendor", ".build", ".dart_tool",
    ".nx", ".serverless", ".aws-sam", "elm-stuff", "bower_components", "Pods",
}
# The ones nobody keeps work in, skipped even in a new folder that git doesn't ignore: they can be huge.
UNTRACKED_SKIP_DIRS = {
    "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".cache", ".next",
    ".nuxt", ".svelte-kit", ".turbo", ".parcel-cache", ".vite", ".tox", ".nox", ".gradle", "DerivedData", ".terraform",
    ".pnpm-store", ".ipynb_checkpoints", ".eggs", ".nyc_output",
}
REGEN_DIR_GLOBS = ("*.egg-info",)
REGEN_FILE_GLOBS = (".DS_Store", "Thumbs.db", "*.pyc", "*.pyo", "*.tsbuildinfo", ".eslintcache", "*.o", "*.obj", "*.class")


class SaveError(Exception):
    """A copy could not be made (too big, unreadable, git failure...)."""


def is_secret_name(base: str) -> bool:
    return base not in SECRET_OK and any(fnmatch.fnmatch(base, g) for g in SECRET_GLOBS)


def skip_secrets() -> bool:
    return os.environ.get("RECOVERABLE_SKIP_SECRETS", "").strip().lower() in ("1", "true", "yes")


def regen_parts(rel: str) -> bool:
    parts = [x for x in rel.split("/") if x and x != "."]
    if not parts:
        return False
    base = parts[-1]
    if is_secret_name(base):
        return False
    for x in parts:
        if x in REGEN_DIRS or any(fnmatch.fnmatch(x, g) for g in REGEN_DIR_GLOBS):
            return True
    return any(fnmatch.fnmatch(base, g) for g in REGEN_FILE_GLOBS)


# ---------------------------------------------------------------- git

def run_git(
    cwd: str,
    args: list[str],
    *,
    locks: bool = False,
    deadline: float | None = None,
    input_text: str | None = None,
    env: dict[str, str] | None = None,
    timeout: float = GIT_TIMEOUT,
) -> subprocess.CompletedProcess[str] | None:
    if deadline is not None:
        left = deadline - time.monotonic()
        if left <= 0.05:
            return None
        timeout = min(timeout, left)
    full_env = {k: v for k, v in os.environ.items() if k not in STRIPPED_GIT_ENV}
    full_env.update({"GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"})
    if not locks:
        full_env["GIT_OPTIONAL_LOCKS"] = "0"
    if env:
        full_env.update(env)
    cmd = [
        "git", "-C", cwd, "-c", "core.quotepath=off", "-c", "core.fsmonitor=false",
        "-c", "core.untrackedCache=false", "-c", "core.safecrlf=false", "-c", "log.showSignature=false",
    ] + args
    try:
        return subprocess.run(
            cmd, input=input_text, capture_output=True, text=True, timeout=timeout, env=full_env,
            encoding="utf-8", errors="surrogateescape",
        )
    except Exception:
        return None


def git_out(cwd: str, args: list[str], **kw: Any) -> str | None:
    """stdout without the trailing newline, or None if git failed."""
    r = run_git(cwd, args, **kw)
    return r.stdout.rstrip("\n") if r is not None and r.returncode == 0 else None


def _why(r: subprocess.CompletedProcess[str] | None) -> str:
    if r is None:
        return "git timed out"
    lines = [x for x in r.stderr.strip().splitlines() if x.strip()]
    return lines[0] if lines else "git failed"


def status_entries(cwd: str, *, ignored: bool = True, untracked: bool = True,
                   deadline: float | None = None) -> list[tuple[str, str]] | None:
    """[(XY, repo-relative path)]. A rename yields both of its paths."""
    args = ["status", "--porcelain", "-z", "--ignore-submodules=none",
            "--untracked-files=" + ("normal" if untracked else "no")]
    if ignored:
        args.append("--ignored")
    r = run_git(cwd, args, deadline=deadline)
    if r is None or r.returncode != 0:
        return None
    toks, out, k = r.stdout.split("\0"), [], 0
    while k < len(toks):
        e = toks[k]
        k += 1
        if len(e) < 4:
            continue
        xy, path = e[:2], e[3:]
        out.append((xy, path))
        if ("R" in xy or "C" in xy) and k < len(toks):
            out.append((xy, toks[k]))
            k += 1
    return out


def hidden_files(root: str, deadline: float | None = None) -> list[str]:
    """Tracked files whose edits git was told to ignore (assume-unchanged / skip-worktree)."""
    out = git_out(root, ["ls-files", "-v", "-z", "--full-name"], deadline=deadline) or ""
    return [e[2:] for e in out.split("\0")
            if e and (e[0] == "S" or e[0].islower()) and os.path.lexists(os.path.join(root, e[2:]))]


def filtered_files(root: str, deadline: float | None = None) -> list[str]:
    """Tracked files git stores differently from what's on disk (nbstripout and friends).

    Git calls these clean while they hold content it doesn't have. Git LFS is fine: it keeps the original.
    """
    out = git_out(root, ["config", "--name-only", "--get-regexp", r"^filter\..*\.clean$"], deadline=deadline) or ""
    found: list[str] = []
    for key in out.splitlines():
        name = key[len("filter."):-len(".clean")]
        if name != "lfs" and re.fullmatch(r"[\w.-]+", name):
            got = git_out(root, ["ls-files", "-z", f":(top,attr:filter={name})"], deadline=deadline) or ""
            found += [p for p in got.split("\0") if p and os.path.lexists(os.path.join(root, p))]
    return found


class RepoState:
    """The uncommitted work in one repository, read without touching the repository."""

    def __init__(self, root: str, odb: str, deadline: float | None = None, *, light: bool = False):
        self.light = light                 # leave out ignored files, for repositories where they make this slow
        self.root, self.odb, self.deadline = root, odb, deadline
        # path -> [permissions (0 for a symlink), object id, size, mtime] of files whose exact bytes were stored
        self.raw: dict[str, list[Any]] = {}
        self.gone: list[str] = []          # tracked files that were already deleted on disk
        self.left_out: list[str] = []      # bigger files, for the caller to copy
        self.overflow: list[str] = []      # more small files than is worth storing every time
        self.ignored: list[str] = []       # which of the stored files git ignores
        self.whole: list[str] = []         # ignored folders with too many files to store one by one
        self.unmerged: dict[str, list[str | None]] = {}  # conflicted path -> [base, ours, theirs]
        self.secrets: list[str] = []
        self.wanted: set[str] = set()      # everything looked at that git doesn't ignore
        with ThreadPoolExecutor(4) as pool:  # independent reads, so ask git all at once
            where = pool.submit(git_out, root, ["rev-parse", "--path-format=absolute", "--git-path", "objects",
                                                "--git-path", "index"], deadline=deadline)
            status = pool.submit(status_entries, root, deadline=deadline)
            hidden = pool.submit(hidden_files, root, deadline)
            filtered = pool.submit(filtered_files, root, deadline)
            paths, entries = where.result(), status.result()
            self.hidden, self.filtered = hidden.result(), filtered.result()
        if paths is None or entries is None or paths.count("\n") != 1:
            raise SaveError("couldn't read the repository's state")
        objects, index = paths.split("\n")
        self.env = {"GIT_OBJECT_DIRECTORY": odb, "GIT_ALTERNATE_OBJECT_DIRECTORIES": objects}
        self.staged = [p for xy, p in entries if xy not in ("??", "!!") and xy[0] != " "]
        if any(xy in ("DD", "AU", "UD", "UA", "DU", "AA", "UU") for xy, _ in entries):
            for line in (git_out(root, ["ls-files", "-u", "-z"], deadline=deadline) or "").split("\0"):
                if "\t" in line:
                    info, p = line.split("\t", 1)
                    self.unmerged.setdefault(p, [None, None, None])[int(info.split()[2]) - 1] = info.split()[1]
        wanted = self._choose(entries)
        tmp = tempfile.mkdtemp(prefix="recoverable-index-")
        try:
            self.env["GIT_INDEX_FILE"] = os.path.join(tmp, "index")
            if os.path.exists(index):
                shutil.copy2(index, self.env["GIT_INDEX_FILE"])
            self.index = self._git(["write-tree"])  # None while there are unresolved conflicts
            info = self._store(wanted)
            if info:
                r = run_git(root, ["update-index", "-z", "--replace", "--index-info"], env=self.env, locks=True,
                            input_text=info, deadline=deadline)
                if r is None or r.returncode != 0:
                    raise SaveError(_why(r))
            self.tree = (self._git(["write-tree"]) if info or not self.index else self.index) or ""
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        if not self.tree:
            raise SaveError("git couldn't record the working tree")
        self.env.pop("GIT_INDEX_FILE")

    def _git(self, args: list[str], text: str | None = None) -> str | None:
        return git_out(self.root, args, env=self.env, locks=True, deadline=self.deadline, input_text=text)

    def _choose(self, entries: list[tuple[str, str]]) -> list[str]:
        root = self.root
        self._look_until = time.monotonic() + 0.7
        ignored = {p.rstrip("/") for xy, p in entries if xy == "!!"}
        first: list[str] = []
        later: list[str] = []
        for xy, p in entries:
            full = os.path.join(root, p)
            if xy not in ("??", "!!"):
                if os.path.isdir(full) and not os.path.islink(full):
                    if not os.path.exists(os.path.join(full, ".git")):  # a folder now sits where the file was
                        self.gone.append(p)
                        first += self._walk(p + "/", ignored)
                elif os.path.lexists(full):
                    first.append(p)
                else:
                    self.gone.append(p)
            elif xy == "??":
                first += self._walk(p, ignored)
            elif regen_parts(p):
                continue
            elif self.light:
                later += self._secrets_in(p)
            else:
                files = self._walk(p, set(), FOLDER_FILES)
                if len(files) > FOLDER_FILES:
                    self.whole.append(p.rstrip("/"))
                    self.left_out.append(p.rstrip("/"))
                else:
                    later += files
        first += self.hidden + self.filtered
        self.wanted = {*first, *self.overflow}
        sizes: dict[str, int] = {}
        for p in dict.fromkeys(first + later):
            try:
                st = os.lstat(os.path.join(root, p))
            except OSError:
                continue
            if is_secret_name(os.path.basename(p)):
                if not skip_secrets():
                    self.secrets.append(p)
            elif stat.S_ISLNK(st.st_mode) or (stat.S_ISREG(st.st_mode) and st.st_size <= TREE_FILE_BYTES
                                              and os.access(os.path.join(root, p), os.R_OK)):
                sizes[p] = st.st_size
            elif stat.S_ISREG(st.st_mode):
                self.left_out.append(p)
        picked, total = [], 0
        for p in sorted(sizes, key=lambda x: (x not in self.wanted, sizes[x])):
            total += sizes[p]
            if total > TREE_BYTES or len(picked) >= TREE_FILES:
                self.overflow.append(p)
            else:
                picked.append(p)
        self.ignored = [p for p in picked if p not in self.wanted]
        return picked

    def _secrets_in(self, rel: str) -> list[str]:
        """Git names an ignored folder without its contents, so look inside, though not for long."""
        if not rel.endswith("/"):
            return [rel] if is_secret_name(os.path.basename(rel)) else []
        out: list[str] = []
        for top, dirs, files in os.walk(os.path.join(self.root, rel)):
            if ".git" in dirs or ".git" in files or time.monotonic() > self._look_until:
                dirs[:] = []
                continue
            dirs[:] = [d for d in dirs if d not in REGEN_DIRS]
            out += [os.path.relpath(os.path.join(top, f), self.root) for f in files if is_secret_name(f)]
        return out

    def _walk(self, rel: str, ignored: set[str], enough: int | None = None) -> list[str]:
        """The files in a folder. `enough` is for ones git ignores: stop once there are more files than that."""
        full = os.path.join(self.root, rel)
        if not rel.endswith("/"):
            return [rel]
        out: list[str] = []
        skip = UNTRACKED_SKIP_DIRS if enough is None else REGEN_DIRS - {"build", "out", "target", "obj", "dist"}
        for top, dirs, files in os.walk(full):
            here = os.path.relpath(top, self.root)
            if ".git" in dirs or ".git" in files:
                dirs[:] = []
                continue
            keep = []
            for d in dirs:
                r = f"{here}/{d}"
                if r in ignored or d in skip:
                    continue
                if os.path.islink(os.path.join(top, d)):
                    out.append(r)
                else:
                    keep.append(d)
            dirs[:] = keep
            out += [f"{here}/{f}" for f in files if f"{here}/{f}" not in ignored]
            if enough is not None and len(out) > enough:
                break
            if len(out) > TREE_FILES * 2:
                self.overflow.append(here)
                break
        return out

    def _store(self, wanted: list[str]) -> str:
        """Write file contents as they are on disk (no line-ending or filter changes)."""
        easy, ids = [], {}
        for p in wanted:
            full = os.path.join(self.root, p)
            if os.path.islink(full):
                ids[p] = self._git(["hash-object", "-w", "--no-filters", "--stdin"], os.readlink(full))
            elif "\n" in p or p.startswith('"'):
                ids[p] = self._git(["hash-object", "-w", "--no-filters", "--", full])
            else:
                easy.append(p)
        if easy:
            out = self._git(["hash-object", "-w", "--no-filters", "--stdin-paths"], "\n".join(easy) + "\n")
            got = (out or "").splitlines()
            if len(got) == len(easy):
                ids.update(zip(easy, got))
            else:  # a file vanished or changed under us: go one by one
                for p in easy[:300]:
                    ids[p] = self._git(["hash-object", "-w", "--no-filters", "--", os.path.join(self.root, p)])
                self.overflow += easy[300:]
        known = [*ids.values(), self.index, *(x for stages in self.unmerged.values() for x in stages)]
        zero = "0" * next((len(x) for x in known if x), 40)
        # Conflicted files too, even ones that aren't stored here: git can't write a tree while any are left.
        lines = [f"0 {zero}\t{p}\0" for p in dict.fromkeys([*self.gone, *self.unmerged, *ids])]
        for p, oid in ids.items():
            try:
                st = os.lstat(os.path.join(self.root, p))
            except OSError:
                continue
            if not oid:
                self.left_out.append(p)
                continue
            link = stat.S_ISLNK(st.st_mode)
            self.raw[p] = [0 if link else stat.S_IMODE(st.st_mode), oid, st.st_size, st.st_mtime_ns]
            mode = "120000" if link else "100755" if st.st_mode & 0o100 else "100644"
            lines.append(f"{mode} {oid} 0\t{p}\0")
        return "".join(lines)
