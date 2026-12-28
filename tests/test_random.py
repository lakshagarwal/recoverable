"""Random commands, one agent or several at once, checked against three rules.

1. If something exists nowhere any more, someone was told, and a save holds it.
2. Undo brings back everything a command lost, even after git has cleaned up, and never touches other folders.
3. Ordinary work (editing, committing, rebasing, stashing, renaming, squash merges) never leads to a note.

Every piece of work in the starting repository contains a word of its own, so it's easy to see what's left.
Run it for longer, with new seeds:  python3 -m tests.test_random 60
"""

from __future__ import annotations

import os
import random
import re
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ProcessPoolExecutor

import recoverable
import vault
from tests.test_undo import ENV

WORD = re.compile(rb"tok[a-z0-9]+x")
SETUP = r"""
git init -q -b main .; printf '.env\n' > .gitignore; mkdir d; mkdir -p ~/shared ~/.Trash
echo base-app > app.py; echo base-two > two.py
printf 'clean:\n\trm -f n1.txt d/n3.txt\n\tgit stash clear\n' > Makefile
printf 'import os,sys\nfor p in sys.argv[1:] or ["n2.txt"]:\n    os.path.exists(p) and os.remove(p)\n' > zap.py
git add -A; git commit -qm base
git switch -qc side; echo tokbranchx > side.txt; git add .; git commit -qm side; git switch -q main
echo tokstashx > two.py; git stash -q
echo tokstagedx > two.py; git add two.py; git show HEAD:two.py > two.py
echo tokeditx > app.py; echo tokn1x > n1.txt; echo tokn2x > n2.txt; echo tokn3x > d/n3.txt; echo tokenvx > .env
echo team > ~/shared/n3.txt
find . -name .git -prune -o -type f -exec touch -t 202001010000 {} +
"""
# Where each word starts out, and what a note about losing it may mention instead.
HOME_OF = {"tokbranchx": ("side", "commit", "stash"), "tokstashx": ("stash", "two.py"), "tokstagedx": ("two.py", "stash"),
           "tokeditx": ("app.py", "stash"), "tokn1x": ("n1.txt", "stash"), "tokn2x": ("n2.txt", "stash"),
           "tokn3x": ("d/n3.txt", "deleted d/", "stash"), "tokenvx": (".env", "stash")}
COMMANDS = [
    "rm -f n1.txt", "rm -f n2.txt .env", "rm -rf d", "git clean -fdq", "git clean -fdxq", "git checkout -q .", "git reset -q --hard",
    "git reset -q", "python3 zap.py", "python3 zap.py n1.txt app.py", "make -s clean", "mv n1.txt ../kept1", "mv d ../kept2",
    "trash n2.txt", "git stash -q -u", "git stash pop -q", "git stash clear", "git branch -D side", "bash -c true", "git add -A",
    "git commit -qam wip", "git add n1.txt && git commit -qm n1", "git restore --staged two.py", "bash -c 'rm -f .env d/n3.txt'",
    "git switch -q side", "find . -name 'n*.txt' -not -path './.git/*' -exec rm {} +"]
ALONE = [
    "rm -rf d && ln -s ../shared d", "git checkout -q -B side", "git reset -q --hard side", "git branch -f side main",
    "git switch -qC side main", "git rm -rqf .", "git stash -qa && git stash drop -q", "git commit -qam a && git reset -q --hard HEAD~1",
    "git add -A && git reset -q --hard", "rm -rf d n1.txt n2.txt .env", "git checkout -q side -- .; git clean -fdq", "git stash drop -q",
    "git worktree add -q ../wt side && git worktree remove -f ../wt && git branch -D side", "git read-tree --reset -u HEAD",
    "rm n1.txt && mkdir n1.txt && echo z > n1.txt/z", "rm -rf d; echo file > d", "git reset -q --soft HEAD~1; git reset -q --hard"]
# These put a newer version in place of a staged one, which is how work goes on. The old one is kept, but quietly.
MOVES_ON = re.compile(r"git add -A|git stash|-qam|git commit")


class World:
    def __init__(self, top: str, setup: str = SETUP):
        self.home, self.repo = os.path.join(top, "home"), os.path.join(top, "home", "p")
        os.makedirs(self.repo)
        os.makedirs(os.path.join(self.home, "bin"))
        trash = os.path.join(self.home, "bin", "trash")
        with open(trash, "w") as f:
            f.write('#!/bin/sh\nfor f; do mv "$f" ~/.Trash/; done\n')
        os.chmod(trash, 0o755)
        self.env = dict(ENV, HOME=self.home, PATH=os.path.join(self.home, "bin") + os.pathsep + ENV["PATH"])
        self.store = vault.Store(os.path.join(top, "store"))
        self.sh(setup, check=True)

    def sh(self, cmd: str, check: bool = False) -> int:
        return subprocess.run(["bash", "-ec" if check else "-c", cmd], cwd=self.repo, env=self.env, capture_output=True, check=check).returncode

    def before(self, cmd: str, key: str) -> bool:
        return recoverable.before(cmd, self.repo, key=key, session=key.split(".")[0], home=self.home, temp_roots=[],
                                  store=self.store).action == recoverable.PASS

    def after(self, key: str) -> str:
        return recoverable.after(key, home=self.home, store=self.store)

    def git(self, *args: str, text: bytes = b"", **env: str) -> bytes:
        return subprocess.run(["git", "-C", self.repo, *args], input=text, capture_output=True, env=dict(self.env, **env)).stdout

    def in_files(self, top: str) -> set[str]:
        found: set[bytes] = set()
        for folder, dirs, files in os.walk(top):
            dirs[:] = [d for d in dirs if d != ".git"]
            for name in files:
                path = os.path.join(folder, name)
                if not os.path.exists(path):
                    continue
                with open(path, "rb") as f:
                    found.update(WORD.findall(f.read()))
        return {x.decode() for x in found}

    def exists(self) -> set[str]:
        """Words that are in some file, staged, or in a branch or stash."""
        tips = self.git("for-each-ref", "--format=%(objectname)", "refs/heads") + self.git("stash", "list", "--format=%H") + self.git("rev-parse", "HEAD")
        ids = {x.split()[0] for x in self.git("rev-list", "--objects", "--stdin", text=tips).splitlines()}
        ids |= {x.split()[1] for x in self.git("ls-files", "-s").splitlines()}
        return self.in_files(self.home) | {x.decode() for x in WORD.findall(self.git("cat-file", "--batch", text=b"\n".join(ids) + b"\n"))}

    def held(self) -> set[str]:
        """Words that are in the private store, without any help from the repository."""
        found = self.in_files(self.store.saves_dir)
        for odb in {s["odb"] for m in self.store.all() for s in m["steps"] if s.get("odb")}:
            blobs = self.git("cat-file", "--batch-all-objects", "--batch", GIT_OBJECT_DIRECTORY=self.store.odb_path(odb))
            found |= {x.decode() for x in WORD.findall(blobs)}
        return found


def several_agents(seed: int) -> list[str]:
    rnd, log, said, bad = random.Random(seed), [], [], []
    with tempfile.TemporaryDirectory() as top:
        w = World(os.path.realpath(top))
        agents = [[(phase, f"{a}.{k}", cmd) for k in range(rnd.randint(1, 3)) for cmd in [rnd.choice(COMMANDS)]
                   for phase in ("before", "run", "after")] for a in range(rnd.randint(2, 3))]
        while any(agents):
            agent = rnd.choice([a for a in agents if a])
            phase, key, cmd = agent.pop(0)
            log.append(f"{phase}[{key}] {cmd}")
            if phase == "before":
                if not w.before(cmd, key):
                    del agent[:2]
            elif phase == "run":
                w.sh(cmd)
            else:
                said.append(w.after(key))
        notes, held, ran = "\n".join(said), w.held(), "\n".join(log)
        for word in sorted(set(HOME_OF) - w.exists()):
            if word == "tokstagedx" and MOVES_ON.search(ran):
                continue
            if word not in held:
                bad.append(f"no save holds {word}")
            quietly = MOVES_ON.search(ran) and any(p.endswith(HOME_OF[word][0]) for m in w.store.all() for p in vault.touched_paths(m))
            if not quietly and " more" not in notes and not any(x in notes for x in HOME_OF[word]):
                bad.append(f"nobody was told about {word}")
    return [f"seed {seed}: {b}\n{ran}\n{notes}" for b in bad]


def one_agent(seed: int) -> list[str]:
    rnd, log, bad = random.Random(seed), [], []
    with tempfile.TemporaryDirectory() as top:
        w = World(os.path.realpath(top))
        for k in range(rnd.randint(1, 4)):
            cmd, had = rnd.choice(COMMANDS + ALONE * 2), w.exists()
            log.append(cmd)
            if not w.before(cmd, str(k)):
                continue
            w.sh(cmd)
            note, lost = w.after(str(k)), had - w.exists()
            if "To get it back" not in note:
                bad += [f"silent about {x}" for x in lost - {"tokstagedx"}]
                continue
            w.sh("git reflog expire --expire=now --all; git gc -q --prune=now")
            done = vault.undo(w.store, w.store.find(note.split("undo ")[-1].split()[0]))
            bad += done.problems + [f"undo didn't bring back {x}" for x in lost - w.exists()]
            if w.sh("git fsck --connectivity-only"):
                bad.append("undo left the repository incomplete")
            if w.sh('[ "$(cat ~/shared/*)" = team ]'):
                bad.append("undo wrote into someone else's folder")
    return [f"seed {seed}: {b}\n" + "\n".join(log) for b in bad]


ORDINARY = """
git init -q -b main .; git config user.name T; git config user.email t@example.com; mkdir -p src/api src/ui docs
printf 'node_modules/\\ndist/\\n.env\\n*.log\\n' > .gitignore; echo K=1 > .env
for f in src/api/m1.py src/api/m2.py src/api/m3.py src/ui/a.js docs/r.md; do
  for k in $(seq 25); do echo "line $k of $f = $k"; done > $f; done
git add -A; git commit -qm base; git init -q --bare ../hub.git; git remote add origin ../hub.git; git push -qu origin main
"""


def ordinary_command(rnd: random.Random, n: int) -> str:
    f = f"src/api/m{rnd.randint(1, 3)}.py"
    return rnd.choice([
        f"echo 'x{n} = {n}' >> {f}", f"echo 'note {n}' > docs/n{n}.md", f"perl -pi -e 's/line 7/row {n}/' {f}", "sort -o docs/r.md docs/r.md",
        "perl -pi -e 's/ = /  =  /' src/api/*.py", "git add -A", "git add -A && git commit -qm c", f"git commit -qam c{n}",
        f"git switch -qc b{n}", "git switch -q main", "git stash -q -u", "git stash pop -q", "git stash -q && git stash apply -q",
        "git stash -q && git pull -q --rebase; git stash pop -q", "git add -A && git stash -q && git stash pop -q --index",
        "git push -q origin HEAD", "git push -qf origin HEAD", "git commit -q --amend --no-edit", "git reset -q --soft HEAD~1", "git reset -q",
        "git reset -q HEAD~1", "git restore --staged .", "git rebase -q main", "git rebase -q --autostash main", "git merge -q --no-edit main",
        "git switch -q main && git merge -q --no-edit -", f"git mv {f} src/ui/moved{n}.py", f"mv {f} src/ui/mv{n}.py",
        f"mv docs guide{n} && git add -A", f"mkdir -p new{n} && mv src/ui/*.js new{n}/", f"git worktree add -q ../wt{n} -b w{n}",
        "mkdir -p node_modules/x && echo m > node_modules/x/i.js && rm -rf node_modules", f"echo K{n}=2 >> .env", "npm test",
        "b=$(git branch --show-current); git switch -q main && git merge -q --squash $b && git commit -qm squash && git branch -D $b",
        "git add -A && git commit -qm a && git commit -q --allow-empty -m b && git reset -q --soft HEAD~2 && git commit -qm squashed"])


def ordinary_work(seed: int) -> list[str]:
    rnd, log, bad = random.Random(seed), [], []
    with tempfile.TemporaryDirectory() as top:
        w = World(os.path.realpath(top), ORDINARY)
        running: dict[int, str] = {}
        agents = rnd.choice([1, 1, 2, 3])

        def finish(agent: int) -> None:
            note = w.after(running.pop(agent))
            log.append(f"after[{agent}] {note}")
            if note:
                bad.append(note.split(". To get")[0])

        for n in range(rnd.randint(8, 18)):
            agent = rnd.randrange(agents)
            if agent in running:
                finish(agent)
            for _ in range(rnd.choice([0, 1, 1, 2])):  # the agent's own edit tool, which no hook sees
                files = [os.path.join(t, f) for t, _, fs in os.walk(w.repo) if ".git" not in t for f in fs if f.endswith((".py", ".md", ".js"))]
                new = os.path.join(w.repo, "docs", f"new{n}.py")
                path = rnd.choice(files) if files and rnd.random() < 0.75 else new
                lines = [f"new {n} line {k} is {rnd.randrange(999)}\n" for k in range(20)]
                if path != new:
                    with open(path) as f:
                        lines = f.readlines()
                    k = rnd.randrange(len(lines) + 1)
                    lines[k:k + rnd.choice([0, 1])] = [f"edit {n} says {rnd.randrange(999)}\n"]
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w") as f:
                    f.writelines(lines)
            if seed % 2:  # nothing was written just now, so there's no leniency for fresh files
                w.sh("find . -name .git -prune -o -type f -exec touch -t 202001010000 {} +")
            cmd, running[agent] = ordinary_command(rnd, n), f"{agent}.{n}"
            log.append(f"[{agent}] {cmd}")
            if not w.before(cmd, running[agent]):
                bad.append(f"stopped {cmd}")
            w.sh(cmd)
            if b"U" in b"".join(x[:2] for x in w.git("status", "--porcelain").splitlines()):
                break  # a conflict: not ordinary any more
            if rnd.random() < 0.6:
                finish(agent)
    return [f"seed {seed}: {b}\n" + "\n".join(log) for b in bad]


class TestRandom(unittest.TestCase):
    def check(self, scenario, seeds: list[int]) -> None:
        with ProcessPoolExecutor(min(3, os.cpu_count() or 2)) as ex:
            bad = [b for found in ex.map(scenario, seeds) for b in found]
        self.assertEqual(bad, [], "\n\n".join(bad[:3]))

    def test_several_agents(self) -> None:
        self.check(several_agents, [*range(10), 21, 34, 110])  # the last three found real bugs

    def test_ordinary_work(self) -> None:
        self.check(ordinary_work, [*range(6), 17, 18, 39, 40, 44, 46, 1798183485021])  # the last seven used to get a note

    def test_undo_after_git_cleaned_up(self) -> None:
        self.check(one_agent, [*range(12)])


if __name__ == "__main__":
    stop, seed, wrong = time.time() + float(sys.argv[1]), int(time.time()) * 1000, 0
    first = seed
    with ProcessPoolExecutor(min(3, os.cpu_count() or 2)) as ex:
        while time.time() < stop:
            for scenario in (several_agents, one_agent, ordinary_work):
                for problems in ex.map(scenario, range(seed, seed + 40)):
                    wrong += bool(problems)
                    print("\n\n".join(problems), end="\n\n" if problems else "")
            seed += 40
    print(f"{3 * (seed - first)} runs, {wrong} with a problem")
