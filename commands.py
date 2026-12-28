"""
Reads a shell command and lists what it could touch: which repositories it runs in, and
which existing files outside them it names. It doesn't try to work out what the command
will do; comparing before and after takes care of that.

The only judgements made up front are about deletes that no copy can make safe: the home
folder, credentials, whole repositories, and things too vague to locate.
"""

from __future__ import annotations

import glob
import os
import re
import sys
import time
from typing import Any

import vault
from gitstate import git_out, regen_parts, run_git, status_entries
from quick import reads_only, replaces_remote, snippet_only_reads
from shellparse import ParseError, heredoc_substs, tokenize
from vault import under

HANDED_OVER = ".t3/userdata/secrets"  # secrets T3 Code passes to an agent once: deleting them is the point
MAX_DEPTH = 5
MAX_CWDS = 6
MAX_VALUES = 200
MAX_NAMED = 2000
DIGITS = "\x01"  # stands in for $$ and friends inside a path

DELETERS = {"rm", "unlink", "rimraf", "del", "del-cli"}

BLOCK_OPEN = {"if", "for", "while", "until", "case", "select"}
BLOCK_CLOSE = {"fi", "done", "esac"}
RESERVED = {"then", "else", "elif", "do", "{", "}", "!", "function", "coproc"} | BLOCK_OPEN | BLOCK_CLOSE
WRAPPERS = {"sudo", "command", "builtin", "nohup", "time", "exec", "nice", "caffeinate", "doas", "noglob", "shx"}
WRAPPER_VALUES: dict[str, set[str]] = {
    "nice": {"-n", "--adjustment"},
    "sudo": {"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-T", "-U", "--user", "--group", "--chdir", "--host",
             "--prompt"},
    "doas": {"-u", "-C"},
    "env": {"-u", "-C", "-S", "--unset", "--chdir", "--split-string"},
    "timeout": {"-k", "-s", "--kill-after", "--signal"},
    "gtimeout": {"-k", "-s", "--kill-after", "--signal"},
}
RUNNERS = {"npx": "", "bunx": "", "pnpx": "", "uvx": "", "pnpm": "exec dlx", "yarn": "dlx exec", "npm": "exec",
           "bun": "x", "uv": "run", "poetry": "run", "bundle": "exec"}
SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
KNOWN = DELETERS | SHELLS | {"git", "find", "xargs", "rsync", "trash", "python", "python3", "node", "mv", "cp"}
GIT_REPO_ENV = {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"}
RUNS_RM = re.compile(r"(?:^|[;&|({`\n'\"]|\b(?:then|do|else|sudo|xargs)\s)\s*(?:rm|unlink|shred|srm)\s")


def _home_dir() -> str:
    return os.path.realpath(os.path.expanduser("~"))


def _temp_roots() -> list[str]:
    roots = {"/tmp"}
    if sys.platform == "darwin":
        roots.update({"/private/tmp", "/var/folders", "/private/var/folders"})
    tmpdir = os.environ.get("TMPDIR")
    if tmpdir and os.path.isdir(tmpdir):
        roots.add(tmpdir)
    return sorted({os.path.realpath(r) for r in roots})


def _protected_sets(home: str) -> tuple[set[str], list[str], list[str]]:
    def _h(*parts: str) -> str:
        return os.path.join(home, *parts)

    exact = {
        _h(x) for x in (
            "Desktop", "Documents", "Downloads", "Library", "Pictures", "Movies",
            "Music", "Public", "Applications", ".config", ".local",
            ".claude", ".agents", ".codex", ".gemini", ".recoverable",
        )
    }
    cred_trees = [
        _h(x) for x in (
            ".ssh", ".aws", ".gnupg", ".kube", ".docker", ".password-store",
            ".config/gcloud", "Library/Keychains",
        )
    ]
    agent_trees = (
        [_h(".claude", x) for x in (
            "settings.json", "settings.local.json", "CLAUDE.md", "hooks",
            "skills", "agents", "commands", "plugins", "keybindings.json",
        )]
        + [_h(".agents", x) for x in ("AGENTS.md", "skills", "hooks", "memory")]
        + [_h(".codex", x) for x in ("AGENTS.md", "config.toml", "hooks.json", "skills")]
        + [_h(".gemini", x) for x in ("GEMINI.md", "config")]
    )
    return exact, cred_trees, agent_trees


def canonical(p: str) -> str:
    """Resolve symlinks in parent directories BEFORE applying `..`, while
    keeping a symlink leaf unresolved (since `rm` removes a link, not its target)."""
    d, b = os.path.split(p)
    if b in ("", ".", ".."):
        return os.path.realpath(p)
    return os.path.join(os.path.realpath(d), b)


def display(p: str, home: str, cwd: str | None = None) -> str:
    if cwd and under(p, cwd) and p != cwd:
        s = os.path.relpath(p, cwd)
    elif under(p, home):
        s = "~" if p == home else "~/" + os.path.relpath(p, home)
    else:
        s = p
    if os.path.isdir(p) and not os.path.islink(p) and not s.endswith("/"):
        s += "/"
    return s


# ---------------------------------------------------------------- words

Word = dict  # {"segs": [(kind, text, in_double_quotes)], "glob", "tilde", "brace", "quoted"}
PARAM = re.compile(r"^\$\{(\w+)(?::?\?.*|:?-([^$`{}\"']*))\}$", re.S)


def raw(w: Word) -> str:
    out = []
    for seg in w["segs"]:
        k, v = seg[0], seg[1]
        out.append(v if k == "lit" else "$" + v if k == "var" else "$(...)" if k == "subst" else v)
    return "".join(out)


def _braces(t: str) -> list[str]:
    m = re.search(r"(?<!@)\{([^{}]*)\}", t)
    if not m or t in ("{}",):
        return [t]
    body = m.group(1)
    rng = re.fullmatch(r"(-?\d+|[A-Za-z])\.\.(-?\d+|[A-Za-z])(?:\.\.(-?\d+))?", body)
    if rng:
        x, y, step = rng.group(1), rng.group(2), abs(int(rng.group(3) or 1)) or 1
        if x.isalpha() != y.isalpha():
            return [t]
        a, b = (ord(x), ord(y)) if x.isalpha() else (int(x), int(y))
        if abs(a - b) // step > MAX_VALUES:
            return [t] * (MAX_VALUES + 1)  # signal overflow to values() without expanding the range
        span = range(a, b + (1 if b >= a else -1), step if b >= a else -step)
        wide = max(len(x), len(y)) if re.match(r"-?0\d", x) or re.match(r"-?0\d", y) else 0
        opts = [chr(k) for k in span] if x.isalpha() else [str(k).zfill(wide) for k in span]
    elif "," in body:
        opts = body.split(",")
    else:
        return [t]
    return [x for o in opts for x in _braces(t[:m.start()] + o + t[m.end():])][:MAX_VALUES + 1]


def lookup(name: str, look: Look) -> list[str] | None:
    if name in look.vars:
        return look.vars[name]
    if name == "PWD":
        return look.cwds or None
    if name in ("OLDPWD", "REPLY"):
        return None
    if name == "RANDOM":
        return [DIGITS]
    v = os.environ.get(name)
    return None if v is None else [v]


def substitute(src: str, look: Look) -> list[str] | None:
    """The few command substitutions whose output is known without running them."""
    s = " ".join(src.split())
    s = re.sub(r"\s+2>(?:/dev/null|&1)$", "", s)
    if s in ("pwd", "pwd -P"):
        return look.cwds or None
    m = re.fullmatch(r"seq (\d+)(?: (\d+))?", s)
    if m:
        a, b = (int(m.group(1)), int(m.group(2))) if m.group(2) else (1, int(m.group(1)))
        return [str(k) for k in range(a, b + 1)] if b - a < MAX_VALUES else None
    if s == "git rev-parse --show-toplevel":
        roots = [r for r in (look.git_root(c) for c in look.cwds) if r]
        return roots or None
    if re.match(r"(command )?mktemp\b[^;&|]*$", s):
        return [look.new_place()]
    return None


def values(w: Word, look: Look) -> list[str] | None:
    """Every value this word could have, or None if that can't be known."""
    acc = [""]
    globby = w["glob"]
    only = len([s for s in w["segs"] if s[1] != ""]) == 1
    for k, v, in_dq in w["segs"]:
        if k == "lit":
            opts: list[str] | None = [v if not (globby and in_dq) else glob.escape(v)]
        elif k == "var":
            opts = lookup(v, look)
        elif k == "subst":
            opts = substitute(v, look)
        elif v in ("$$", "$!", "$?", "$#"):
            opts = [DIGITS]
        else:
            m = PARAM.match(v)
            opts = lookup(m.group(1), look) if m else None
            if m and opts is None and m.group(2) is not None and m.group(1) not in look.vars:
                opts = [m.group(2)]
        if opts is None:
            return None
        if k != "lit" and not in_dq:
            wide: list[str] = []
            for o in opts:
                if any(c in o for c in "*?["):
                    return None
                if o == "" or re.search(r"\s", o):
                    if not only:
                        return None
                    wide += o.split() + ([o] if o.strip() else [])  # bash splits, zsh doesn't
                else:
                    wide.append(o)
            opts = wide
        acc = [a + o for a in acc for o in opts]
        if len(acc) > MAX_VALUES:
            return None
    if w["brace"]:
        acc = [x for a in acc for x in _braces(a)]
        if len(acc) > MAX_VALUES:
            return None
    if w["tilde"]:
        if any(a.startswith("~") and a != "~" and not a.startswith("~/") for a in acc):
            return None
        acc = [look.home + a[1:] if a.startswith("~") else a for a in acc]
    return list(dict.fromkeys(acc))


def resolve(w: Word, look: Look) -> str | None:
    """The word's value when there is exactly one possibility."""
    v = values(w, look)
    return v[0] if v is not None and len(v) == 1 and DIGITS not in v[0] else None


def locate(t: str, look: Look, *, is_glob: bool = False) -> list[str] | None:
    """Absolute paths `t` can refer to, across every folder the shell might be in."""
    if not os.path.isabs(t) and not look.cwds:
        return None
    out: list[str] = []
    for base in ([""] if os.path.isabs(t) else look.cwds):
        if DIGITS in t or is_glob:
            if "[:" in t:
                return None
            pat = (t if is_glob else glob.escape(t)).replace(DIGITS, "[0-9]*").replace("[^", "[!")
            pat = os.path.join(glob.escape(base), pat)
            hits = glob.glob(pat, recursive="**" in pat)
            if look.dotglob:
                d, b = os.path.split(pat)
                hits += glob.glob(os.path.join(d, "." + b)) if b[:1] in "*?" else []
            if hits:
                out += [canonical(h) for h in sorted(hits)]
                continue
        out.append(canonical(os.path.join(base, t)))
    return list(dict.fromkeys(out))


def expand(w: Word, look: Look) -> list[str] | None:
    vals = values(w, look)
    if vals is None:
        return None
    out: list[str] = []
    for t in vals:
        hits = locate(t, look, is_glob=w["glob"]) if t else []
        if hits is None:
            return None
        out += hits
    return list(dict.fromkeys(out))


def lit(t: str) -> Word:
    return {"segs": [("lit", t, True)], "glob": False, "tilde": False, "brace": False, "quoted": True}


def unknown(w: Word) -> Word:
    return {**w, "segs": [("unk", raw(w), False)]}


def _short(arg: str, flag: str) -> bool:
    return arg.startswith("-") and not arg.startswith("--") and flag in arg[1:]


# ---------------------------------------------------------------- walking the line

class Look:
    """What one command line could touch."""

    def __init__(self, cwd: str, home: str, temp_roots: list[str]):
        self.cwds: list[str] = [cwd]       # folders the shell could be in at this point
        self.fallback: list[str] = []      # where it would be if a `cd` in this && chain failed
        self.previous: list[str] = []
        self.last_known: list[str] = [cwd]  # save here after an unknown cd, but don't resolve paths here
        self.stack: list[list[str]] = []
        self.home, self.temp_roots = home, temp_roots
        self.protected_exact, self.cred_trees, self.agent_trees = _protected_sets(home)
        self.store = os.path.realpath(vault.default_dir(home))
        self.vars: dict[str, list[str] | None] = {}
        self.block = 0
        self.depth = 0
        self.dotglob = False
        self.roots: dict[str, None] = {}   # repositories to save
        self.files: dict[str, None] = {}   # files and folders outside them to copy
        self.named: dict[str, None] = {}   # every path mentioned, to recognise moves
        self.written: dict[str, None] = {}  # files it writes with `>`
        self.dangerous = False             # a delete or a git command that throws work away
        self.doomed: dict[str, None] = {}  # paths a delete names
        self.popped = 0                    # how many `git stash pop`s
        self.trashed: dict[str, None] = {}  # paths put in the Trash, where they can be found again
        self.trashes_unnamed = False       # ...or ones picked at run time, by a loop, find or xargs
        self.background = False            # a job started with & may still be running afterwards
        self.sweeping = False              # a delete that picks its own targets
        self.pushes: list[tuple[str, list[str]]] = []  # (repository, arguments) of pushes that replace commits
        self.pins = False                  # git is about to garbage-collect
        self.asks: list[str] = []
        self.denies: list[str] = []
        self.programs: dict[str, None] = {}
        self.fresh = 0
        self._git_roots: dict[str, str | None] = {}

    def state(self) -> tuple[Any, ...]:
        return (list(self.cwds), list(self.fallback), dict(self.vars), self.block,
                list(self.previous), list(self.last_known), list(self.stack))

    def restore(self, st: tuple[Any, ...]) -> None:
        self.cwds, self.fallback, self.vars, self.block, self.previous, self.last_known, self.stack = st

    def deny(self, msg: str) -> None:
        if msg not in self.denies:
            self.denies.append(msg)

    def ask(self, msg: str) -> None:
        if msg not in self.asks:
            self.asks.append(msg)

    def show(self, p: str) -> str:
        return display(p, self.home, self.cwds[0] if self.cwds else None)

    def new_place(self) -> str:
        """A path standing in for a brand-new temp folder: nothing in it exists yet."""
        self.fresh += 1
        return os.path.join(self.temp_roots[0] if self.temp_roots else "/tmp", f".recoverable-new-{self.fresh}")

    def git_root(self, path: str) -> str | None:
        d = path if os.path.isdir(path) and not os.path.islink(path) else os.path.dirname(path)
        while d and d != "/" and not os.path.isdir(d):
            d = os.path.dirname(d)
        start = d = os.path.realpath(d or "/")
        if start not in self._git_roots:
            found = None
            while True:
                g = os.path.join(d, ".git")
                if os.path.isfile(g) or os.path.exists(os.path.join(g, "HEAD")):
                    found = d
                    break
                if d == "/":
                    break
                d = os.path.dirname(d)
            self._git_roots[start] = found
        return self._git_roots[start]

    def is_temp(self, p: str) -> bool:
        return any(under(p, t) for t in self.temp_roots)

    def main_repo(self, p: str) -> bool:
        """A whole repository of the person's own: not a scratch clone, nor one inside another."""
        return (p == self.git_root(p) and os.path.isdir(os.path.join(p, ".git")) and not self.is_temp(p)
                and not self.git_root(os.path.dirname(p)))

    def our_own(self, p: str) -> str | None:
        # The tally and other bookkeeping next to the copies are fair game.
        if under(self.store, p) or any(under(p, os.path.join(self.store, x)) for x in ("saves", "git")):
            return "recoverable's own saved copies"
        if under(p, os.path.join(self.home, ".recoverable")):
            return "recoverable itself"
        return None

    def worth_asking_about_trash(self, p: str) -> str | None:
        """The Trash gives things back, so only ask about what would hurt while it's gone."""
        if p == "/" or under(self.home, p) or p in self.protected_exact or ".git" in p.split("/") or any(
                under(p, t) for t in self.cred_trees):
            return self.protected(p)
        if os.path.dirname(p) == "/":
            return "a system folder"
        return self.our_own(p) or ("a whole git repository" if self.main_repo(p) else None)

    def protected(self, p: str) -> str | None:
        if p == "/" or under(self.home, p):
            return "your home folder, or a folder above it"
        if self.our_own(p):
            return self.our_own(p)
        if p in self.protected_exact:
            return "a top-level folder in your home directory"
        if any(under(p, t) for t in self.cred_trees):
            return "your credentials"
        if any(under(p, t) for t in self.agent_trees):
            return "agent settings, skills or memory"
        if ".git" in p.split("/"):
            try:
                stale = time.time() - os.lstat(p).st_mtime > 10
            except OSError:
                stale = True
            return None if p.endswith(".lock") and stale else "git's internal data"
        if not under(p, self.home) and not self.is_temp(p):
            root = self.git_root(p)
            if not root or p == root:
                return "outside your home folder"
        return None

    # --- noting what a command touches

    def touch_here(self) -> None:
        for c in self.cwds or self.last_known:
            r = self.git_root(c)
            if r:
                self.roots[r] = None

    def touch(self, p: str, *, deleting: bool = False) -> None:
        """A path named by a command that may change things."""
        if not deleting and len(self.named) > MAX_NAMED:
            return
        self.named[p] = None
        real = os.path.realpath(p)
        root = self.git_root(real)
        if root and ".git" not in os.path.relpath(real, root).split("/"):
            if os.path.lexists(p) or os.path.isdir(os.path.dirname(real)):
                self.roots[root] = None
        elif not root and os.path.isfile(real) and not self.is_temp(real) and not under(real, os.path.join(self.home, HANDED_OVER)):
            self.files[real] = None

    def note_paths(self, words: list[Word], *, new: bool) -> None:
        """Paths among git's arguments. Unless they can be `new`, a word that isn't a file is a branch or a commit."""
        for w in words[:MAX_VALUES]:
            for p in expand(w, self) or []:
                if new or os.path.lexists(p):
                    self.touch(p)

    def delete(self, p: str, via: str) -> None:
        """A path named by a delete."""
        self.named[p] = None
        if not os.path.lexists(p):
            return
        self.dangerous = True
        why = self.protected(p)
        if why:
            self.ask(f"`{via}` would delete {self.show(p)}: {why}")
            return
        if os.path.islink(p):
            return  # the target is left alone
        self.touch(p, deleting=True)
        self.doomed[p] = None
        root = self.git_root(p)
        if p == root and os.path.isdir(os.path.join(p, ".git")):
            if self.main_repo(p):
                self.ask(f"`{via}` would delete {self.show(p)}: a whole git repository")
            elif not is_plain_clone(p) and not (self.is_temp(p) and not has_remote(p)):
                self.files[p] = None
        elif os.path.isdir(p):
            self._delete_nested(p)
            if not root and not self.is_temp(p) and not self._rebuildable(p):
                self.files[p] = None

    def _delete_nested(self, p: str) -> None:
        """Repositories inside a folder that's being deleted. With many of them, copy the folder in one go."""
        stop, linked, found = time.monotonic() + 1.5, [], []
        for r in nested_repos(p):
            if os.path.isfile(os.path.join(r, ".git")):
                if not (self.is_temp(r) and self.is_temp(linked_to(r))):
                    linked.append(r)  # a linked worktree or submodule: its repository lives elsewhere
            elif self.is_temp(r) and not has_remote(r):
                continue  # a throwaway `git init` in a temp folder, like any other temp file
            elif time.monotonic() > stop:
                found = [p]
                break
            elif not is_plain_clone(r):
                found.append(r)
        if len(linked) > 4 or len(found) > 20:
            linked, found = linked[:4], [p]
        self.roots.update(dict.fromkeys(linked))
        self.files.update(dict.fromkeys(found))

    def _rebuildable(self, p: str) -> bool:
        base, parent = os.path.basename(p), os.path.dirname(p)
        return (base == "__pycache__" or (base == "node_modules" and os.path.exists(os.path.join(parent, "package.json")))
                or any(under(p, os.path.join(self.home, x)) for x in CACHES))


CACHES = ("Library/Caches", "Library/Developer/Xcode/DerivedData", ".cache", ".npm/_cacache", ".gradle/caches")


def nested_repos(path: str, limit: int = 4000) -> list[str]:
    found, stop = [], time.monotonic() + 0.75
    for n, (top, dirs, files) in enumerate(os.walk(path)):
        if n > limit or time.monotonic() > stop:
            break
        if ".git" in dirs or ".git" in files:
            found.append(top)
            dirs[:] = []
        dirs[:] = [d for d in dirs if d != "node_modules"]
    return found


def linked_to(root: str) -> str:
    """Where the repository of a linked worktree or submodule lives."""
    try:
        with open(os.path.join(root, ".git"), encoding="utf-8", errors="replace") as f:
            return os.path.realpath(os.path.join(root, f.read().partition("gitdir:")[2].strip()))
    except OSError:
        return "/"


def has_remote(root: str) -> bool:
    try:
        with open(os.path.join(root, ".git", "config"), encoding="utf-8", errors="replace") as f:
            return "[remote " in f.read()
    except OSError:
        return False


def is_plain_clone(root: str) -> bool:
    """Nothing here that its remote doesn't have: no edits, new files, stashes or unpushed commits."""
    if not has_remote(root):
        return False
    entries = status_entries(root)
    if entries is None or any(xy != "!!" or not regen_parts(p) for xy, p in entries):
        return False
    r = run_git(root, ["log", "--branches", "HEAD", "--not", "--remotes", "-n", "1", "--format=%H"])
    return bool(r and r.returncode == 0 and not r.stdout.strip() and not git_out(root, ["stash", "list"]))


def read(src: str, look: Look) -> None:
    if look.depth >= MAX_DEPTH:
        look.touch_here()
        return
    try:
        cmds, heredocs = tokenize(src)
    except ParseError:
        look.touch_here()
        look.dangerous = look.dangerous or bool(RUNS_RM.search(src))
        if RUNS_RM.search(src) and not (look.cwds and look.roots):
            look.deny("couldn't read this command well enough to see what it deletes. Run the delete on its own.")
        return
    look.depth += 1
    if any("&" in r["seps"] or r["sep_after"] == "&" for r in cmds):
        look.background = not any(raw(w) == "wait" for r in cmds for w in r["words"][:1])
    # In a loop, a variable set more than once can't be pinned to one value.
    looping = re.search(r"\b(?:for|while|until)\b", src)
    firsts = [m.group(1) for r in cmds for w in r["words"][:2] if (m := ASSIGN.match(raw(w)))]
    shifty = {n for n in firsts if looping and firsts.count(n) > 1}
    shifty |= {n for m in re.finditer(r"\(\(([^()]*)\)\)", src) for n in re.findall(r"[A-Za-z_]\w*", m.group(1))}
    stack: list[tuple[Any, ...]] = []
    for idx, rec in enumerate(cmds):
        conn = ""
        for s in rec["seps"]:
            if s == "(":
                stack.append(look.state())
            elif s == ")":
                if stack:
                    look.restore(stack.pop())
            else:
                conn = s
        if conn != "&&" and look.fallback:
            look.cwds = list(dict.fromkeys(look.cwds + look.fallback))[:MAX_CWDS]
            look.fallback = []
        bodies = heredocs.get(idx, [])
        inner = list(rec["substs"])
        for body, quoted in bodies:
            if not quoted:
                inner += heredoc_substs(body)
        for sub in inner:  # $(...) runs in a subshell
            st = look.state()
            read(sub, look)
            look.restore(st)
        if rec["out_redirs"]:
            targets = [p for w in rec["out_redirs"] if raw(w) not in ("/dev/null", "/dev/stderr", "/dev/stdout")
                       for p in (expand(w, look) or [look.cwds[0] if look.cwds else "/"])]
            for p in targets:
                look.touch(p)
                look.written[p] = None
                root = look.git_root(p)
                if root:  # even if its folder doesn't exist yet
                    look.roots[root] = None
        if rec["words"]:
            read_one(rec, look, [b for b, _ in bodies], conn, src)
        for n in shifty:
            look.vars[n] = None
    look.depth -= 1


ASSIGN = re.compile(r"^([A-Za-z_]\w*)(\+?)=(.*)$", re.S)


def assign(w: Word, look: Look, cond: bool) -> None:
    """Remember `NAME=value` so later uses of $NAME can be resolved."""
    m = ASSIGN.match(raw(w))
    if not m:
        return
    name = m.group(1)
    vals = None
    if not m.group(2):
        segs = list(w["segs"])
        need = len(name) + 1
        while segs and need:  # drop the literal "NAME=" prefix
            k, v, q = segs[0]
            cut = min(need, len(v))
            need -= cut
            segs[0] = (k, v[cut:], q)
            if not segs[0][1]:
                segs.pop(0)
        # The right-hand side of an assignment is never split or globbed.
        rest = dict(w, segs=[(k, v, True) for k, v, _ in segs], brace=False)
        rest["tilde"] = bool(segs and segs[0][0] == "lit" and segs[0][1].startswith("~") and not w["quoted"])
        vals = values(rest, look)
    if cond:
        before = lookup(name, look) if name in look.vars or name in os.environ else []
        vals = None if vals is None or before is None else list(dict.fromkeys(before + vals))
    look.vars[name] = vals


def could_be(w: Word, look: Look) -> list[str] | None:
    """The folders a partly known path could mean, such as "$TMP/try$n" where n is a function's argument."""
    if w["glob"] or w["brace"]:
        return None
    pattern = ""
    for seg in w["segs"]:
        part = values({**w, "segs": [seg], "tilde": w["tilde"] and not pattern}, look)
        pattern += glob.escape(part[0]) if part and len(part) == 1 and DIGITS not in part[0] else "*"
    if "/" not in pattern.split("*")[0]:
        return None  # nothing says where to look
    hits = [d for c in look.cwds or ["/"] for d in glob.glob(os.path.join(glob.escape(c), pattern)) if os.path.isdir(d)]
    # The `cd` may also fail, so there has to be room for where we are now.
    return hits if 0 < len(hits) <= MAX_CWDS - len(look.cwds) else None


def change_dir(args: list[Word], look: Look, certain: bool) -> None:
    args = [w for w in args if raw(w) not in ("-P", "-L", "--", "-q")]
    before = look.cwds
    new: list[str] | None
    if not args:
        new = [look.home]
    elif raw(args[0]) == "-":
        new = look.previous or None
    else:
        vals = values(args[0], look)
        if vals is None:
            vals, certain = could_be(args[0], look), False
        new = None if vals is None or not look.cwds and not all(os.path.isabs(v) for v in vals) else []
        for t in vals or [] if new is not None else []:
            if args[0]["glob"]:
                new += locate(t, look, is_glob=True) or []
                continue
            for c in look.cwds or ["/"]:
                full = os.path.join(c, t)
                new.append(os.path.realpath(full))
                if ".." in t.split("/"):  # a shell resolves `..` by name, the disk by folder
                    new.append(os.path.realpath(os.path.normpath(full)))
    look.previous = before
    if new is None or len(set(new)) > MAX_CWDS:
        look.last_known = before or look.last_known
        look.cwds, look.fallback = [], []
        return
    look.cwds = list(dict.fromkeys(new))
    if not certain or not all(os.path.isdir(d) for d in new):
        look.fallback = list(dict.fromkeys(look.fallback + before))


def read_one(rec: dict[str, Any], look: Look, bodies: list[str], conn: str, src: str) -> None:
    words: list[Word] = rec["words"]
    cond = look.block > 0 or conn in ("&&", "||")
    piped = conn in ("|", "|&")
    in_pipe = piped or rec["sep_after"] in ("|", "|&", "&")
    i, n, repo_env = 0, len(words), False
    vague = False  # something in front of the command makes it less than certain which word is the program
    saved = None
    try:
        while i < n:  # strip assignments, keywords and wrappers down to the real command
            t = resolve(words[i], look)
            t = raw(words[i]) if t is None else t
            base = os.path.basename(t)
            if ASSIGN.match(t):
                repo_env = repo_env or t.split("=")[0] in GIT_REPO_ENV
                if all(ASSIGN.match(raw(w)) for w in words[i:]):
                    assign(words[i], look, cond)
                i += 1
            elif t in ("for", "select"):
                look.block += 1
                if i + 2 < n and raw(words[i + 2]) == "in":
                    got = [expand(w, look) if w["glob"] else values(w, look) for w in words[i + 3:]]
                    flat = [v for g in got for v in g or []]
                    look.vars[raw(words[i + 1])] = None if None in got or len(flat) > MAX_VALUES else flat
                return
            elif t == "case":
                look.block += 1
                return
            elif t in RESERVED:
                look.block = max(0, look.block + (t in BLOCK_OPEN) - (t in BLOCK_CLOSE))
                cond = cond or look.block > 0
                i += 2 if t == "function" else 1
            elif base in WRAPPERS or base in ("env", "timeout", "gtimeout"):
                i += 1
                vague = vague or (i < n and raw(words[i]).startswith("-"))
                while i < n:
                    f = raw(words[i])
                    if base == "env" and ASSIGN.match(f):
                        repo_env = repo_env or f.split("=")[0] in GIT_REPO_ENV
                    elif not f.startswith("-"):
                        break
                    elif base == "env" and f in ("-S", "--split-string") and i + 1 < n:
                        read(raw(words[i + 1]), look)
                        return
                    elif base in ("env", "sudo") and (f in ("--chdir", "-C" if base == "env" else "-D") or f.startswith("--chdir=")):
                        if saved is None:
                            saved = look.state()
                        if "=" in f:
                            full = resolve(words[i], look)
                            there = unknown(words[i]) if full is None else lit(full.split("=", 1)[1])
                        else:
                            i += 1
                            if i == n:
                                return
                            there = words[i]
                        change_dir([there], look, True)
                    elif f in WRAPPER_VALUES.get(base, ()):
                        i += 1
                    i += 1
                i += base in ("timeout", "gtimeout")
            elif base in RUNNERS and (not RUNNERS[base] or (i + 1 < n and raw(words[i + 1]) in RUNNERS[base].split())):
                i += 2 if RUNNERS[base] else 1
                vague = True
                while i < n and raw(words[i]).startswith("-"):
                    i += 1
                    if i + 1 < n and raw(words[i + 1]) in KNOWN and not raw(words[i]).startswith("-"):
                        i += 1  # `uv run --group test rm x`: the flag's value, not the program
            else:
                break
        words = words[i:]
        if not words:
            return
        texts = [resolve(w, look) for w in words]
        plain = [raw(w) if t is None else t for w, t in zip(words, texts)]
        name, args_w, args = os.path.basename(plain[0]), words[1:], plain[1:]

        if name in ("cd", "pushd", "popd"):
            if not in_pipe:
                if name == "popd":
                    if look.stack:
                        look.previous, look.cwds = look.cwds, look.stack.pop()
                else:
                    if name == "pushd":
                        look.stack.append(list(look.cwds))
                    change_dir(args_w, look, not cond)
            return
        if name in ("export", "local", "declare", "typeset", "readonly"):
            for w in args_w:
                assign(w, look, cond)
            return
        if name in ("read", "mapfile", "readarray", "unset", "let"):
            for a in args:
                look.vars[re.split(r"\W", a)[0]] = None
            return
        if name in ("shopt", "setopt"):
            look.dotglob = look.dotglob or any(re.fullmatch(r"dot_?glob|glob_?dots|extglob", a.lower()) for a in args)
            return
        if name == "trap" and args:
            read(args[0], look)
            return
        if not vague and (reads_only(name, args) or snippet_only_reads(name, args, bodies)):
            return

        look.programs[name if name != "git" else f"git {_git_sub(args)[0]}"] = None
        if name == "git":
            read_git(args_w, texts[1:], look, repo_env)
            return
        look.touch_here()
        if name in SHELLS or name in ("eval", "source", "."):
            st = look.state()
            c = next((k for k, a in enumerate(args) if _short(a, "c")), None)
            scripts = bodies + [raw(w) for w in rec["herestrings"]]
            if name == "eval":
                scripts.append(" ".join(args))
            elif name in SHELLS and c is not None and c + 1 < len(args):
                scripts.append(args[c + 1])
            elif args and not args[0].startswith("-"):
                look.programs[os.path.basename(args[0]) + ("" if args[0].endswith(".sh") else ".sh")] = None
            for text in scripts:
                read(text, look)
            look.restore(st)
            if piped and RUNS_RM.search(src) and not (look.cwds and look.roots):
                look.deny(f"this pipes a delete into `{name}`, so there's no way to see what it removes. Run it directly.")
        if name in DELETERS or (name == "gio" and args[:1] == ["remove"]):
            read_rm(name if name != "gio" else "gio remove", args_w[name == "gio":], look)
        elif name in ("trash", "trash-put") or (name == "gio" and args[:1] == ["trash"]):
            if any(a == "--empty" or _short(a, "e") for a in args):
                look.ask(f"`{name} --empty` permanently empties the Trash")
            for w in args_w[name == "gio":]:
                if raw(w).startswith("-"):
                    continue
                got = expand(w, look)
                look.trashes_unnamed = look.trashes_unnamed or got is None
                for p in got or []:
                    look.touch(p)
                    look.trashed[p] = None
                    why = look.worth_asking_about_trash(p) if os.path.lexists(p) else None
                    if why:
                        look.ask(f"`{name}` would move {look.show(p)} to the Trash: {why}")
        elif name in ("trash-empty", "trash-rm"):
            look.ask(f"`{name}` permanently removes files from the Trash")
        elif name in ("shred", "srm"):
            hits = [p for w in args_w if not raw(w).startswith("-") for p in expand(w, look) or [raw(w)]]
            if any(not look.is_temp(p) for p in hits):
                look.ask(f"`{name}` is meant to make files unrecoverable")
        elif name in ("find", "gfind", "fd", "fdfind", "xargs", "parallel"):
            read_bulk(name, args_w, args, look, src)
        elif name == "rsync":
            read_rsync(args_w, args, look)
        else:
            ops = [w for w in args_w if not raw(w).startswith("-")]
            if name in ("cp", "mv", "install", "ln") and len(ops) > 1:  # files landing inside a folder
                for d in expand(ops[-1], look) or []:
                    for s in ops[:-1] if os.path.isdir(d) else []:
                        for p in (expand(s, look) or [])[:MAX_VALUES]:
                            spot = os.path.join(d, os.path.basename(p))
                            look.touch(spot)
                            if name == "cp" and os.path.isdir(spot) and not look.git_root(spot) and not look.is_temp(spot):
                                look.files[spot] = None
            for w in args_w[:MAX_VALUES]:
                t = raw(w)
                if t.startswith("-") and "=" not in t:
                    continue
                if "=" in t and not os.path.lexists(t):  # --out=file, of=file
                    w = lit(t.split("=", 1)[1])
                for p in expand(w, look) or []:
                    look.touch(p)
    finally:
        if saved is not None:
            look.restore(saved)


def _safe_parents(w: Word, look: Look, folders: bool = True) -> list[str]:
    """Known folders enclosing a partly unknown delete, if we cover all of them. `folders`: it can delete those too."""
    prefix = ""
    for k, v, _ in w["segs"]:
        if k != "lit":
            break
        prefix += v
    if not prefix or ".." in raw(w).split("/"):
        return []
    if w["tilde"]:
        if not prefix.startswith("~/"):
            return []
        prefix = look.home + prefix[1:]
    bases = [""] if os.path.isabs(prefix) else look.cwds
    parents = [os.path.realpath(os.path.dirname(os.path.join(c, prefix))) for c in bases]
    # If ~/repo/$DIR turns out empty, it's the whole repository. (`rm` refuses ./ by itself.)
    if folders and prefix.endswith("/") and os.path.normpath(prefix) != "." and any(p == look.git_root(p) for p in parents):
        return []
    return parents if all(look.git_root(p) or look.is_temp(p) for p in parents) else []


def read_rm(via: str, args: list[Word], look: Look) -> None:
    end = False
    folders = via not in ("rm", "unlink", "gio remove") or any(_short(raw(w), x) or raw(w) == "--recursive" for w in args for x in "rR")
    for w in args:
        t = raw(w)
        if not end and t.startswith("-") and t != "-":
            end = t == "--"
            continue
        if via == "gio remove" and t.startswith("file:"):
            w = lit(re.sub(r"^file:(//(localhost)?)?", "", t))
        got = expand(w, look)
        if got is not None:
            for p in got:
                look.delete(p, via)
            continue
        look.dangerous = True
        # Can't be resolved. Fine if it clearly stays inside a repository, whose files are all saved.
        parents = _safe_parents(w, look, folders)
        if parents:
            look.roots.update((r, None) for p in parents if (r := look.git_root(p)))
        elif (".." not in t.split("/") and re.fullmatch(r"\(.*|[*?@!+]\(.*", t)
              and look.cwds and all(look.git_root(c) for c in look.cwds)):
            continue
        else:
            why = "it isn't clear which folder this runs in" if values(w, look) is not None else \
                "it depends on something only known at run time"
            look.deny(f"`{via} {t}` can't be protected: {why}. Write the full path out instead.")


def _xargs_command(args: list[str]) -> tuple[int, str]:
    """Index of the program and the placeholder replaced with each input."""
    i, placeholder = 0, "{}"
    while i < len(args) and args[i].startswith("-"):
        flag = re.sub(r"^-[0prtxo]+(?=[A-Za-z])", "-", args[i])  # -0I % is -0 -I %
        i += 1
        if flag == "--":
            break
        if flag == "-I" and i < len(args):
            placeholder = args[i]
            i += 1
        elif flag.startswith(("-I", "--replace=")):
            placeholder = flag[2:] if flag.startswith("-I") else flag.split("=", 1)[1]
        elif flag in ("-n", "-L", "-P", "-d", "-a", "-E", "-s", "-J", "-R", "-S", "-j", "--jobs",
                      "--max-args", "--max-lines", "--max-procs", "--delimiter", "--arg-file", "--max-chars"):
            i += 1
    return i, placeholder


def _find_paths(args: list[str], words: list[Word]) -> tuple[list[Word], int]:
    """Starting paths and the index where the find expression begins."""
    paths = []
    i = 0
    while i < len(args):
        t = args[i]
        if not paths and re.fullmatch(r"-(?:[HLPExXds]+|O[0-3])", t):
            i += 1
            continue
        if t == "-D":
            i += 2
            continue
        if t == "-f" and i + 1 < len(args):
            i += 1  # BSD find names a starting path with -f
        elif t.startswith(("-", "(", "!")):
            break
        paths.append(words[i])
        i += 1
    return paths, i


def read_bulk(name: str, args_w: list[Word], args: list[str], look: Look, src: str) -> None:
    """find, fd and xargs: they pick their own targets, so only the place matters."""
    placeholder = "{}"
    runs = []
    paths: list[Word] = []
    if name in ("xargs", "parallel"):
        i, placeholder = _xargs_command(args)
        if i < len(args):
            runs.append((i, len(args)))
    else:
        flags = ("-exec", "-execdir", "-ok", "-okdir", "-x", "-X", "--exec", "--exec-batch")
        k = 0
        if name in ("find", "gfind"):
            paths, k = _find_paths(args, args_w)
        while k + 1 < len(args):
            if args[k] not in flags:
                k += 1
                continue
            i = k + 1
            while k < len(args) and args[k] not in (";", "+"):
                k += 1
            if i < k:
                runs.append((i, k))
        if name in ("fd", "fdfind"):
            if not runs:
                return
            paths = [w for w in args_w[:runs[0][0] - 1] if not raw(w).startswith("-")]

    removes = "-delete" in args
    found = [expand(w, look) for w in paths]
    exec_roots = [] if None in found else [p for got in found for p in got or []] if paths else look.cwds
    for i, end in runs:
        program = os.path.basename(args[i])
        look.programs[program] = None
        if program == "git":
            words = [unknown(w) if placeholder in a else w for w, a in zip(args_w[i + 1:end], args[i + 1:end])]
            st = look.state()
            if args[i - 1] in ("-execdir", "-okdir"):  # it runs in the folder of each file, wherever that is
                look.cwds = exec_roots if all(look.git_root(c) for c in exec_roots) else []
            read_git(words, [resolve(w, look) for w in words], look, False)
            look.restore(st)
        elif not reads_only(program, args[i + 1:end]):
            line = " ".join(args[i:end])
            if RUNS_RM.search(line) or re.search(r"(?:^|\s|/)(?:rm|unlink|shred|srm)(?:\s|$)", line):
                removes = True

    starts: list[str] = []
    for w, got in zip(paths, found):
        if got is None and removes and name in ("find", "gfind"):
            got = _safe_parents(w, look)
            if not got:
                look.deny(f"`{name} {raw(w)}` can't be protected: it depends on something only known at run time. "
                          "Write the full path out instead.")
        starts += got or []
    starts = starts or look.cwds
    if removes and not starts:
        look.deny(f"`{name}` can't be protected: it isn't clear which folder this runs in. Write the full path out instead.")
    for s in starts:
        look.touch(s)
    if not removes:
        look.trashes_unnamed = look.trashes_unnamed or bool(re.search(r"(?:^|\s|/)(?:trash|trash-put)(?:\s|$)", " ".join(args)))
        return
    look.dangerous = look.sweeping = True
    others = []
    if name in ("xargs", "parallel"):  # names come down the pipe; look at the rest of the line for where they live
        for t in re.findall(r"(?<![\w/])(?:~|/)[\w./~-]*", src):
            others.append(os.path.realpath(os.path.expanduser(t.replace("~", look.home, 1) if t[0] == "~" else t)))
    for s in starts + [o for o in others if os.path.isdir(o) or os.path.isfile(o)]:
        why = look.protected(s)
        if os.path.isfile(s) and s in others:
            continue
        if why and why != "outside your home folder":
            look.ask(f"this deletes files found under {look.show(s)}: {why}")
        elif not look.git_root(s) and not look.is_temp(s):
            look.deny(f"a bulk delete under {look.show(s)}, outside a git repository, can't be undone. "
                      f"List the files first, then `rm` them by name so copies can be kept.")


def read_rsync(args_w: list[Word], args: list[str], look: Look) -> None:
    if "--dry-run" in args or any(_short(a, "n") for a in args):
        return
    ops = [w for w in args_w if not raw(w).startswith("-")]
    remote = [bool(re.match(r"^(rsync://|[^/]*:)", raw(w))) for w in ops]
    if any(a == "--del" or a.startswith("--delete") for a in args) and ops:
        look.dangerous = True
        dst = None if remote[-1] else expand(ops[-1], look)
        if dst is None:
            look.ask("`rsync --delete` removes files somewhere that can't be copied from here")
        for d in dst or []:
            if d == look.git_root(d) and not re.search(r"\.git\b", " ".join(args)):
                look.ask(f"`rsync --delete` would also remove {look.show(d)}/.git, the repository's whole history")
            elif os.path.isdir(d):
                look.delete(d, "rsync --delete")
    for w, r in zip(ops, remote):
        for p in [] if r else expand(w, look) or []:
            look.touch(p)


def _git_sub(args: list[str]) -> tuple[str, list[str], list[tuple[int, str]]]:
    """(subcommand, its arguments, [(index of a -C value, value)])."""
    i, moves = 0, []
    while i < len(args) and args[i].startswith("-"):
        if args[i] == "-C" and i + 1 < len(args):
            moves.append((i + 1, args[i + 1]))
        i += 2 if args[i] in ("-C", "-c", "--git-dir", "--work-tree", "--namespace") else 1
    return (args[i], args[i + 1:], moves) if i < len(args) else ("help", [], moves)


def read_git(args_w: list[Word], texts: list[str | None], look: Look, repo_env: bool) -> None:
    args = [raw(w) if t is None else t for w, t in zip(args_w, texts)]
    sub, rest, moves = _git_sub(args)
    if reads_only("git", args):
        return
    st = look.state()
    for k, _ in moves:
        change_dir([args_w[k]], look, True)
        look.fallback = []
    flags = [a for a in rest if a.startswith("-")]
    destroys = (
        (sub == "reset" and any(len(a) > 2 and ("--hard".startswith(a) or "--merge".startswith(a)) for a in flags))
        or (sub == "clean" and not any(a == "--dry-run" or _short(a, "n") for a in flags))
        or (sub == "checkout" and not any(a in ("-b", "--orphan") for a in rest))
        or (sub == "restore" and ("--staged" not in flags and "-S" not in flags or "--worktree" in flags))
        or (sub == "switch" and any(a in ("-f", "--force", "--discard-changes", "-C") for a in flags))
        or (sub == "branch" and any(_short(a, x) for a in flags for x in "DMCf"))
        or (sub == "stash" and rest[:1] in (["drop"], ["clear"]))
        or (sub == "worktree" and rest[:1] == ["remove"])
    )
    look.popped += sub == "stash" and rest[:1] == ["pop"]
    look.sweeping = look.sweeping or (sub == "clean" and destroys)
    look.pins = look.pins or sub in ("gc", "prune", "update-ref") or (sub == "reflog")
    look.dangerous = look.dangerous or destroys
    if destroys and (repo_env or any(a.startswith(("--git-dir", "--work-tree")) for a in args)):
        look.deny(f"`git {sub}` with --git-dir, --work-tree or GIT_DIR can't be protected. Use `git -C <repo path>`.")
    if destroys and not look.cwds:
        look.deny(f"can't tell which repository `git {sub}` runs in. Use `git -C <repo path>` with the path written out.")
    look.touch_here()
    if sub in ("mv", "rm", "checkout", "restore", "clean"):
        look.note_paths([w for w in args_w[len(args) - len(rest):] if not raw(w).startswith("-")], new=sub == "mv")
    if sub == "push" and replaces_remote(rest):
        look.pushes += [(r, rest) for r in dict.fromkeys(look.git_root(c) for c in look.cwds) if r][:1]
    if sub == "submodule" or any(a.startswith("--recurse-submodules") for a in rest):
        for root in list(look.roots):
            for line in (git_out(root, ["ls-files", "-s", "-z"]) or "").split("\0"):
                p = os.path.join(root, line.split("\t", 1)[-1])
                if line.startswith("160000") and os.path.exists(os.path.join(p, ".git")):
                    look.roots[p] = None
    if sub == "worktree" and rest[:1] == ["remove"]:
        for w in args_w:
            for p in expand(w, look) or []:
                if os.path.isfile(os.path.join(p, ".git")):
                    look.roots[p] = look.doomed[p] = None
    look.restore(st)
