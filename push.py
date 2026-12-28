"""
Force pushes: remember what the remote had, and say when a push dropped commits nobody has any more.

Rewriting your own branch and pushing it again is ordinary work, so that stays quiet. What gets
reported is a push that replaced commits this machine never had, or ones a reset had thrown away.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from typing import TYPE_CHECKING, Any

from gitstate import git_out, is_secret_name, run_git, skip_secrets
from vault import copy_objects

if TYPE_CHECKING:
    from compare import Losses, Repo
    from vault import Save

TAKES_VALUE = ("-o", "--push-option", "--receive-pack", "--exec", "--repo")


def _network(root: str) -> dict[str, str]:
    """Never prompt: a password or passphrase question would hang the hook."""
    env = {"GCM_INTERACTIVE": "never", "SSH_ASKPASS_REQUIRE": "never"}
    if os.environ.get("GIT_SSH_COMMAND"):
        env["GIT_SSH_COMMAND"] = os.environ["GIT_SSH_COMMAND"]
    elif not git_out(root, ["config", "core.sshCommand"]):
        env["GIT_SSH_COMMAND"] = "ssh -oBatchMode=yes -oConnectTimeout=3"
    return env


def where_to(root: str, args: list[str]) -> tuple[str, list[str] | None]:
    """(remote, branch names on it). None means every branch, [] means no branches."""
    pos, i = [], 0
    while i < len(args):
        if args[i] in TAKES_VALUE:
            i += 1
        elif not args[i].startswith("-"):
            pos.append(args[i])
        i += 1
    here = git_out(root, ["symbolic-ref", "-q", "--short", "HEAD"]) or ""
    remote = pos[0] if pos else next((v for v in (
        git_out(root, ["config", f"branch.{here}.pushRemote"]), git_out(root, ["config", "remote.pushDefault"]),
        git_out(root, ["config", f"branch.{here}.remote"])) if v), "origin")
    if any(a in ("--mirror", "--prune", "--all", "--branches") for a in args):
        return remote, None
    names = []
    for spec in pos[1:]:
        if re.search(r"\$[\w({@*#?$!-]", spec):
            return remote, None
        src, colon, dst = spec.lstrip("+").partition(":")
        name = dst if colon else src
        name = here if name in ("HEAD", "@") else name
        if name.startswith("refs/") and not name.startswith("refs/heads/"):
            continue
        name = name.removeprefix("refs/heads/")
        if not name or "*" in spec:
            return remote, None
        names.append(name)
    if len(pos) < 2:
        there = git_out(root, ["rev-parse", "--symbolic-full-name", "@{push}"]) or ""
        prefix = f"refs/remotes/{remote}/"
        name = there[len(prefix):] if there.startswith(prefix) else here
        return remote, [name] if name else None
    return remote, names


def addresses(root: str, remote: str) -> list[str]:
    """What a push really talks to: the remote itself, unless it has separate push addresses."""
    push = (git_out(root, ["remote", "get-url", "--push", "--all", remote]) or "").splitlines()
    return push[:2] if push and push != [git_out(root, ["remote", "get-url", remote])] else [remote]


def tips(root: str, address: str, names: list[str] | None) -> dict[str, str] | None:
    """{branch: commit} as the remote has them now, or None if it can't be asked."""
    r = run_git(root, ["ls-remote", "--heads", address, *(f"refs/heads/{n}" for n in names or [])],
                env=_network(root), timeout=3)
    if r is None or r.returncode != 0:
        return None
    rows = (line.split("\t", 1) for line in r.stdout.splitlines() if "\trefs/heads/" in line)
    return {ref[len("refs/heads/"):]: sha for sha, ref in rows}


def remember(save: "Save", root: str, args: list[str]) -> None:
    """Before a push that replaces commits: note what's there, and make sure we hold it."""
    remote, names = where_to(root, args)
    if names == []:
        return
    step = next((s for s in save.meta["steps"] if s["op"] == "tree" and s["root"] == root), None)
    objects = git_out(root, ["rev-parse", "--path-format=absolute", "--git-path", "objects"])
    if not step or not objects:
        return
    odb = {"GIT_ALTERNATE_OBJECT_DIRECTORIES": save.store.odb_path(step["odb"])}
    for n, address in enumerate(addresses(root, remote)):
        there = tips(root, address, names)
        if there is None and address == remote:  # offline, or it wants a password: go by what was last fetched
            out = git_out(root, ["for-each-ref", "--format=%(objectname) %(refname)", f"refs/remotes/{remote}/"]) or ""
            known = {ref.split("/", 3)[3]: sha for sha, _, ref in (x.partition(" ") for x in out.splitlines())}
            there = {n: s for n, s in known.items() if n != "HEAD" and (names is None or n in names)}
        for name, sha in list((there or {}).items())[:50]:
            if git_out(root, ["cat-file", "-e", sha + "^{commit}"], env=odb) is None:
                if not _fetch(save, root, address, name, sha, save.store.odb_path(step["odb"]), objects):
                    del there[name]  # type: ignore[union-attr]
        if there:
            save.meta.setdefault("pushes", []).append({"root": root, "remote": remote, "address": n, "tips": there})


def _fetch(save: "Save", root: str, address: str, name: str, sha: str, odb: str, objects: str) -> bool:
    """Get someone else's commits that were never fetched. They go into the private store, and no ref moves: updating
    origin/* would make --force-with-lease believe they had been seen.
    """
    into = tempfile.mkdtemp(prefix=".tmp-", dir=save.store.path) if skip_secrets() else odb
    try:
        run_git(root, ["fetch", "-q", "--no-tags", "--no-auto-gc", "--no-write-fetch-head", "--refmap=", address,
                       f"refs/heads/{name}"], locks=True, timeout=4,
                env={**_network(root), "GIT_OBJECT_DIRECTORY": into, "GIT_ALTERNATE_OBJECT_DIRECTORIES": objects})
        there = {"GIT_ALTERNATE_OBJECT_DIRECTORIES": into}
        if git_out(root, ["cat-file", "-e", sha + "^{commit}"], env=there) is None:
            return False
        if into == odb:
            return True
        rows = git_out(root, ["rev-list", "--objects", sha, "--not", "--branches", "--remotes", "--tags"], env=there) or ""
        if any(is_secret_name(x.partition(" ")[2].rsplit("/", 1)[-1]) for x in rows.splitlines()):
            save.meta["info"] = (f"{name} on the remote has commits you've never fetched, with secret files in them. "
                                 "RECOVERABLE_SKIP_SECRETS is set, so there's no copy: if this push replaces them, it's for good")
            return False
        return copy_objects(root, [sha], into, odb)
    finally:
        if into != odb:
            shutil.rmtree(into, ignore_errors=True)


def settle(meta: dict[str, Any], repos: "list[Repo]", save: "Save", lost: "Losses") -> None:
    """After the push: which commits did the remote have that nothing leads to any more?"""
    told: set[tuple[str, str, str]] = set()
    for p in meta.pop("pushes", []):
        root, remote, before = p["root"], p["remote"], p["tips"]
        repo = next((r for r in repos if r.root == root and r.there), None)
        now = tips(root, (addresses(root, remote) + [remote])[p["address"]], list(before)) if repo else None
        if repo is None or now is None:
            continue
        for name, sha in before.items():
            cur = now.get(name)
            if cur == sha or (remote, name, sha) in told:
                continue
            if cur and git_out(root, ["cat-file", "-e", cur + "^{commit}"]) is None:
                continue  # this repository doesn't have what's there now, so someone else pushed it
            gone = repo.ask(["log", "--format=%an", "--cherry-pick", "--right-only", "--no-merges", f"{cur}...{sha}"] if cur else
                            ["log", "--format=%an", "--no-merges", sha, "--not", "--branches", "--remotes", "--tags"])
            if not gone or repo.fate(sha) != "lost":
                continue  # the same changes are in the new commits
            if cur and any(_mine_and_rewritten(repo, ref, sha) for ref in ("HEAD", name)):
                continue  # amended or rebased here, then pushed again
            who = gone.splitlines()
            others = sorted(set(who) - {git_out(root, ["config", "user.name"]) or ""})
            by = f" (by {', '.join(others[:3])}{' and others' if len(others) > 3 else ''})" if others else ""
            what = f"{len(who)} commit{'' if len(who) == 1 else 's'}{by} from {remote}/{name}"
            lost.refs.append(what if cur else f"{remote}/{name}, with {what.partition(' from ')[0]}")
            told.add((remote, name, sha))
            save.odb = repo.step["odb"]
            save.add_push(root, remote, name, sha, cur)


def _mine_and_rewritten(repo: "Repo", ref: str, sha: str) -> bool:
    from compare import REWRITES
    log = git_out(repo.root, ["reflog", "-n", "200", "--format=%H", ref, "--"]) or ""
    if sha not in log.split():
        return False
    moves = repo._how_moved(ref, sha)
    return bool(moves) and all(m.startswith(REWRITES) for m in moves)
