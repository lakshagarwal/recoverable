"""Run real destructive commands, undo them, and require everything back exactly.

Each scenario builds a throwaway repository, asks recoverable about the command,
runs the command in a real shell, runs undo, and compares the complete state:
every file's bytes and mode, the index, HEAD, all branches and the stash list.
Then it undoes the undo and compares again.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor

import recoverable
import vault

ENV = dict(os.environ, GIT_AUTHOR_NAME="T", GIT_AUTHOR_EMAIL="t@example.com", GIT_COMMITTER_NAME="T",
           GIT_COMMITTER_EMAIL="t@example.com", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", LC_ALL="C")
ENV.pop("RECOVERABLE_HOME", None)


def sh(cmd: str, cwd: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    r = subprocess.run(["bash", "-c", cmd], cwd=cwd, env=ENV, capture_output=True, text=True, timeout=60)
    if check and r.returncode != 0:
        raise RuntimeError(f"{cmd!r} failed: {r.stderr}")
    return r


BASE = """
git init -q -b main .
printf 'node_modules/\\nbuild/\\n*.pyc\\n.env\\ndata/\\nlocal.cfg\\n' > .gitignore
mkdir -p src docs; echo a1 > a.py; echo b1 > b.py; echo c1 > src/c.py; echo d1 > src/d.py; echo r > docs/r.md
git add -A; git commit -qm one
git branch other; git branch merged
echo a2 > a.py; git commit -qam two
git switch -q other; echo onlyother > o.py; echo aO > a.py; git add -A; git commit -qm other; git switch -q main
"""
DIRTY = BASE + """
echo EDIT-a > a.py; echo STAGED-b > b.py; git add b.py; echo EDIT-b > b.py
echo EDIT-c > src/c.py; echo EDIT-d > src/d.py
echo new > notes.txt; echo new2 > src/draft.md; echo SECRET=1 > .env; chmod 600 .env
mkdir -p data node_modules/x build; echo rows > data/rows.csv; echo m > node_modules/x/i.js; echo o > build/o.js
"""
CONFLICT = BASE + "git merge other >/dev/null 2>&1 || true; echo HALF-RESOLVED > a.py"

# (name, setup, folder to run in, command). Each must be allowed without a prompt and be fully undoable.
SCENARIOS = [
    # checkout / restore of files, in every spelling
    ("checkout HEAD file", DIRTY, "", "git checkout HEAD a.py"),
    ("checkout branch file", DIRTY, "", "git checkout other a.py"),
    ("checkout HEAD .", DIRTY, "", "git checkout HEAD ."),
    ("checkout two files", DIRTY, "", "git checkout a.py b.py"),
    ("checkout .", DIRTY, "", "git checkout ."),
    ("checkout -- file", DIRTY, "", "git checkout -- a.py"),
    ("checkout tree -- dir", DIRTY, "", "git checkout HEAD~1 -- src"),
    ("checkout -- file in subfolder", DIRTY, "src", "git checkout -- c.py"),
    ("checkout glob", DIRTY, "", "git checkout -- '*.py'"),
    ("restore file", DIRTY, "", "git restore a.py"),
    ("restore file in subfolder", DIRTY, "src", "git restore c.py"),
    ("restore . in subfolder", DIRTY, "src", "git restore ."),
    ("restore from -C", DIRTY, "", "git -C src restore c.py"),
    ("restore staged and worktree", DIRTY, "", "git restore -SW b.py"),
    ("restore --source", DIRTY, "", "git restore --source=other a.py"),
    ("restore root pathspec", DIRTY, "src", "git restore :/a.py"),
    ("checkout of a file over an untracked one", DIRTY + "echo mine > o.py", "", "git checkout other -- o.py"),
    # reset
    ("reset --hard", DIRTY, "", "git reset --hard"),
    ("reset --hard HEAD~1", DIRTY, "", "git reset --hard HEAD~1"),
    ("reset --hard HEAD~1 clean", BASE, "", "git reset --hard HEAD~1"),
    ("reset --hard other branch", DIRTY + "echo mine > o.py", "", "git reset --hard other"),
    ("reset --hard after fetch-like step", DIRTY, "", "git status -s >/dev/null; git reset -q --hard HEAD~1"),
    ("reset --hard with new staged file", DIRTY + "git add notes.txt", "", "git reset --hard"),
    ("reset --hard with staged deletion", DIRTY + "git rm -q docs/r.md", "", "git reset --hard"),
    ("reset --hard with unstaged deletion", DIRTY + "rm docs/r.md", "", "git reset --hard"),
    ("reset --hard with mode change", BASE + "chmod +x a.py", "", "git reset --hard"),
    ("reset --hard, folder where a file was", BASE + "rm a.py; mkdir a.py; echo z > a.py/z", "", "git reset --hard"),
    ("reset during a merge conflict", CONFLICT, "", "git reset -q --hard"),
    ("add -A then reset --hard", DIRTY, "", "git add -A && git reset --hard"),
    ("reset --hard with odd names", BASE + "echo x > 'sp ace é.txt'; git add -A; echo y > 'sp ace é.txt'", "",
     "git reset --hard"),
    # switching
    ("checkout -f other", DIRTY, "", "git checkout -f other"),
    ("switch --discard-changes", DIRTY, "", "git switch --discard-changes other"),
    ("checkout -f same branch", DIRTY, "", "git checkout -f"),
    ("checkout -f detached", DIRTY, "", "git checkout -q -f HEAD~1"),
    ("switch over an ignored file", BASE + "git switch -q other; echo TRACKED > local.cfg; git add -f local.cfg; "
     "git commit -qm l; git switch -q main; echo MINE > local.cfg", "", "git switch other"),
    ("checkout -B existing", BASE, "", "git checkout -q -B other"),
    ("switch -C existing", BASE, "", "git switch -q -C other main"),
    # branches and stashes
    ("branch -D", BASE, "", "git branch -D other"),
    ("branch -D several", BASE, "", "git branch -D other merged"),
    ("branch -f", BASE, "", "git branch -f other main"),
    ("branch -M over existing", BASE, "", "git branch -M merged other"),
    ("stash drop", DIRTY + "git stash -q; echo again > a.py; git stash -q", "", "git stash drop"),
    ("stash drop older", DIRTY + "git stash -q; echo again > a.py; git stash -q", "", "git stash drop stash@{1}"),
    ("stash clear", DIRTY + "git stash -q; echo again > a.py; git stash -q", "", "git stash clear"),
    ("stash then drop", DIRTY, "", "git stash -u && git stash drop"),
    # removing files
    ("rm untracked", DIRTY, "", "rm notes.txt"),
    ("rm edited", DIRTY, "", "rm a.py"),
    ("rm .env", DIRTY, "", "rm .env"),
    ("rm folder", DIRTY, "", "rm -rf src"),
    ("rm ignored data", DIRTY, "", "rm -rf data"),
    ("rm glob", DIRTY, "", "rm -f *.txt *.py"),
    ("rm braces", DIRTY, "", "rm -rf {data,src}"),
    ("rm in a loop", DIRTY, "", "for f in notes.txt a.py; do rm \"$f\"; done"),
    ("rm with a reused loop variable", DIRTY, "", "F=docs/r.md; for F in notes.txt; do rm \"$F\"; done"),
    ("rm in if", DIRTY, "", "if [ -f notes.txt ]; then rm notes.txt; fi"),
    ("rm in a function", DIRTY, "", "f() { rm notes.txt; }; f"),
    ("rm in a subshell", DIRTY, "", "(cd src && rm draft.md)"),
    ("rm after a cd chain", DIRTY, "", "true && cd src && rm draft.md"),
    ("rm after a failed cd", DIRTY, "", "cd nope; rm notes.txt"),
    ("rm in bash -c", DIRTY, "", "bash -c 'cd src && rm draft.md'"),
    ("rm in $()", DIRTY, "", "echo $(rm -v notes.txt)"),
    ("rm after moving", DIRTY, "", "mv notes.txt moved.txt && rm moved.txt"),
    ("rm symlink's folder contents", DIRTY + "ln -s src link", "", "rm -rf link/"),
    ("rm odd names", DIRTY + "echo q > '-odd name.txt'", "", "rm -- '-odd name.txt'"),
    ("rm read-only folder", DIRTY + "mkdir ro; echo z > ro/z; chmod 500 ro", "", "chmod 700 ro; rm -rf ro"),
    ("rm nested clone", DIRTY + "git init -q nested; echo n > nested/n", "", "rm -rf nested"),
    ("create, overwrite and rm", DIRTY, "", "echo scratch > notes.txt; rm notes.txt"),
    ("git rm -f", DIRTY, "", "git rm -qf a.py"),
    ("git rm -rf folder", DIRTY, "", "git rm -rqf src"),
    ("git clean", DIRTY, "", "git clean -fd"),
    ("git clean ignored", DIRTY, "", "git clean -fdx"),
    ("git clean one folder", DIRTY, "", "git clean -fd src"),
    ("find -delete", DIRTY, "", "find . -name '*.md' -not -path './docs/*' -delete"),
    ("find -exec rm", DIRTY, "", "find src -type f -exec rm {} +"),
    ("find | xargs rm", DIRTY, "", "find . -name '*.txt' -print0 | xargs -0 rm"),
    ("git ls-files | xargs rm", DIRTY, "", "git ls-files -o --exclude-standard | xargs rm"),
    ("rsync --del", DIRTY + "mkdir ../empty", "", "rsync -a --del ../empty/ src/"),
    ("python script that deletes", DIRTY + "echo 'import os; os.remove(\"notes.txt\"); os.remove(\"a.py\")' > ../x.py",
     "", "python3 ../x.py"),
    ("python -c that deletes", DIRTY, "", "python3 -c \"import shutil; shutil.rmtree('src')\""),
    ("shell script that deletes", DIRTY + "printf '#!/bin/sh\\nrm -f notes.txt a.py .env\\n' > ../c.sh; chmod +x ../c.sh",
     "", "../c.sh"),
    ("cleanup script with reset --hard and clean -fdx",
     DIRTY + "mkdir -p scripts; printf '#!/bin/sh\\ngit reset -q --hard\\ngit clean -q -fdx\\n' > scripts/reset-dev.sh; chmod +x scripts/reset-dev.sh; git add scripts/reset-dev.sh; git commit -qm script -- scripts/reset-dev.sh",
     "", "./scripts/reset-dev.sh"),
    ("make clean", DIRTY + "printf 'clean:\\n\\trm -f notes.txt a.py\\n' > Makefile", "", "make clean"),
    # overwriting
    ("redirect over .env", DIRTY, "", "echo X=2 > .env"),
    ("redirect over an edited file", DIRTY, "", "echo gone > a.py"),
    ("tee", DIRTY, "", "echo gone | tee notes.txt"),
    ("mv over", DIRTY, "", "mv notes.txt a.py"),
    ("cp over", DIRTY, "", "cp docs/r.md notes.txt"),
    ("cp -r over", DIRTY + "mkdir -p ../in/src; echo z > ../in/src/c.py", "", "cp -r ../in/src ."),
    ("edit in place", DIRTY, "", "perl -pi -e s/EDIT/gone/ a.py src/c.py"),
    ("truncate", DIRTY, "", "python3 -c 1; : > notes.txt"),
    ("heredoc over a file", DIRTY, "", "cat > notes.txt <<'EOF'\nit's gone (\nEOF"),
    # aborts
    ("merge --abort", CONFLICT, "", "git merge --abort"),
    # hidden from git status
    ("assume-unchanged edits", BASE + "git update-index --assume-unchanged a.py; echo HIDDEN > a.py", "",
     "git checkout HEAD -- a.py && git reset --hard"),
    # commands whose effect can't be read off the command line
    ("negated glob", DIRTY, "", "rm -f [^a]*.txt"),
    ("extglob", DIRTY, "", "shopt -s extglob\nrm -rf !(src|node_modules|build)"),
    ("brace ranges", DIRTY + "echo 1 > part_a.txt; echo 2 > part_b.txt", "", "rm part_{a..b}.txt"),
    ("glob in a folder with brackets", DIRTY + "mkdir -p 'app/[slug]'; echo x > 'app/[slug]/page.tsx'", "app/[slug]",
     "rm -f *.tsx"),
    ("script written and run at once", DIRTY, "",
     "cat > ../clean.sh <<'EOF'\nrm -rf data notes.txt a.py\nEOF\nbash ../clean.sh"),
    ("git -C in a loop", DIRTY, "", "for d in . src; do git -C \"$d\" checkout .; done"),
    ("reset then clean", BASE + "git rm -q --cached .gitignore; git commit -qm x; git reset -q --hard HEAD~1; echo new > n.txt; "
     "echo DB > local.cfg", "", "git checkout -q HEAD~1 && git clean -fdx"),
    ("unstage then clean", DIRTY + "git add notes.txt", "", "git reset -q && git clean -fd"),
    ("untracked but committed before", BASE + "echo k1 > conf.ini; git add conf.ini; git commit -qm c; "
     "git rm -q --cached conf.ini; echo k2 > conf.ini", "", "git reset -q --hard"),
    ("secret in a build folder", DIRTY + "mkdir -p src/build; echo K=1 > src/build/.env.production", "", "rm -rf src"),
    ("loop with a counter", DIRTY + "for k in 0 1 2; do echo $k > part$k.txt; done", "",
     "i=0; while [ $i -lt 3 ]; do rm part$i.txt; i=$((i+1)); done"),
    ("names rewritten in a pipe", DIRTY + "echo j > src/c.js", "",
     "find src -name 'c.py' | sed 's/py$/js/' | xargs rm"),
    ("trap", DIRTY, "", "bash -c \"trap 'rm -f notes.txt' EXIT; true\""),
    ("git mv -f", DIRTY, "", "git add notes.txt && git mv -f notes.txt a.py"),
    ("checkout-index -f", DIRTY, "", "git checkout-index -f -a"),
    ("apply -R", DIRTY, "", "git diff | git apply -R"),
    ("make target with any name", DIRTY + "printf 'fresh:\\n\\trm -f notes.txt a.py\\n' > Makefile", "", "make fresh"),
    ("sed on files found by grep", DIRTY, "", "perl -pi -e s/EDIT/x/ $(grep -rl EDIT src)"),
    ("moving over in a loop", DIRTY + "echo keep > notes.md", "",
     "for f in *.txt; do mv \"$f\" \"${f%.txt}.md\"; done"),
    ("strip-output filter", BASE + "git config filter.strip.clean 'grep -v OUTPUT'; git config filter.strip.smudge cat; "
     "echo '*.nb filter=strip' > .gitattributes; printf 'code\\nOUTPUT 1\\n' > n.nb; git add -A; git commit -qm nb", "",
     "rm n.nb"),
    ("CRLF", BASE + "echo '* text=auto' > .gitattributes; git add -A; git commit -qm e; printf 'x\\r\\ny\\r\\n' > a.py", "",
     "git reset -q --hard"),
    ("private file mode", BASE + "echo tok > token.txt; chmod 600 token.txt", "", "python3 -c \"import os; os.remove('token.txt')\""),
    ("clean, committed file removed along with a new one", DIRTY, "",
     "python3 -c \"import os; os.remove('docs/r.md'); os.remove('notes.txt')\""),
    ("big untracked file", DIRTY + "head -c 12000000 /dev/zero > big.bin", "", "git clean -fd"),
    ("big untracked file, staged first", DIRTY + "head -c 12000000 /dev/zero > big.bin", "", "git add -A && git reset -q --hard"),
    ("branch deleted by update-ref", BASE, "", "git update-ref -d refs/heads/other"),
    ("stash expired", DIRTY + "git stash -q", "", "git reflog expire --expire=now --all && git gc -q --prune=now"),
    ("read-tree --reset", DIRTY, "", "git read-tree --reset -u HEAD"),
    ("alias", DIRTY + "git config alias.nuke 'reset --hard'", "", "git nuke"),
]

# Kept, and undoable, but not worth announcing: an ordinary edit, or nothing that lost its last name.
QUIET = {
    "reset --hard with mode change",
    # these files were written moments earlier, so a command rewriting them is business as usual
    "redirect over an edited file", "tee", "mv over", "cp over", "cp -r over", "edit in place", "truncate",
    "heredoc over a file", "git mv -f", "sed on files found by grep", "moving over in a loop",
}

# State that undo legitimately doesn't bring back.
EXCEPT = {
    "reset during a merge conflict": {"index"},       # the file is back; the "merging" state isn't
    "merge --abort": {"index"},
    # only deleted files were lost here, so undo returns those and leaves the branch where it is
    "reset then clean": {"index", "head", "committed files"},
    "unstage then clean": {"index"},
}


def snapshot(repo: str) -> dict[str, object]:
    files: dict[str, tuple[str, int]] = {}
    for top, dirs, names in os.walk(repo):
        if ".git" in dirs:
            if top == repo:
                dirs.remove(".git")
        dirs[:] = [d for d in dirs if d not in ("node_modules", "build")]
        for d in list(dirs):
            p = os.path.join(top, d)
            if os.path.islink(p):
                files[os.path.relpath(p, repo)] = ("-> " + os.readlink(p), 0)
        for f in names:
            p = os.path.join(top, f)
            rel = os.path.relpath(p, repo)
            if os.path.islink(p):
                files[rel] = ("-> " + os.readlink(p), 0)
            else:
                with open(p, "rb") as fh:
                    files[rel] = (fh.read().decode("latin-1"), stat.S_IMODE(os.stat(p).st_mode))
    return {
        "files": files,
        "index": sh("git ls-files -s", repo).stdout,
        "head": sh("git symbolic-ref -q HEAD || git rev-parse HEAD; git rev-parse HEAD", repo).stdout,
        "branches": sh("git for-each-ref refs/heads", repo).stdout,
        "stash": sorted(sh("git stash list --format='%H %gs'", repo).stdout.splitlines()),
    }


def differences(a: dict[str, object], b: dict[str, object], skip: set[str]) -> list[str]:
    out = []
    for k in a:
        if k in skip or a[k] == b[k]:
            continue
        if k == "files":
            fa, fb = a[k], b[k]
            if "committed files" in skip:
                fa = {p: v for p, v in fa.items() if f"\t{p}\n" not in a["index"]}
                fb = {p: v for p, v in fb.items() if p in fa}
            out += [f"{p}: {fa.get(p)} != {fb.get(p)}" for p in sorted(set(fa) | set(fb)) if fa.get(p) != fb.get(p)]
        else:
            out.append(f"{k}:\n{a[k]}---\n{b[k]}")
    return out


def run_scenario(base: str, k: int) -> tuple[str, list[str]]:
    name, setup, sub, cmd = SCENARIOS[k]
    home = os.path.join(base, str(k))
    repo = os.path.join(home, "repo")
    os.makedirs(repo)
    sh(setup, repo)
    cwd = os.path.join(repo, sub)
    store = vault.Store(os.path.join(home, "store"))
    start = snapshot(repo)
    dec = recoverable.before(cmd, cwd, key="k", home=home, temp_roots=[os.path.join(base, "tmp")], store=store)
    if dec.action != recoverable.PASS:
        return name, [f"was stopped: {dec.reason}"]
    if snapshot(repo) != start:
        return name, ["looking at the command changed the repository"]
    sh(cmd, cwd, check=False)
    end = snapshot(repo)
    if end == start:
        return name, ["the scenario changed nothing, so it proves nothing"]
    note = recoverable.after("k", home=home, store=store)
    if snapshot(repo) != end:
        return name, ["comparing changed the repository"]
    saves = store.all()
    if len(saves) != 1:
        return name, [f"kept {len(saves)} saves"]
    if bool(note) == (name in QUIET):
        return name, [f"said {note!r}"]
    done = vault.undo(store, saves[0])
    if done.problems:
        return name, [f"undo had problems: {done.problems}"]
    now = snapshot(repo)
    for p in {p for p in now["files"] if p not in start["files"]}:  # undo leaves files the command created
        now["files"].pop(p)
    bad = differences(start, now, EXCEPT.get(name, set()))
    if bad:
        return name, [f"after undo (note: {note}):"] + bad
    if vault.would_change(store, saves[0]):
        return name, ["undo isn't stable: it would still change something"]
    if done.back and name not in EXCEPT:
        vault.undo(store, store.find(done.back))
        again = snapshot(repo)
        for p in {p for p in again["files"] if p not in end["files"]}:
            again["files"].pop(p)
        bad = differences({"files": end["files"]}, again, set())
        if bad:
            return name, ["after undoing the undo:"] + bad
    return name, []


class TestUndo(unittest.TestCase):
    def test_every_scenario_comes_back_exactly(self) -> None:
        self.assertEqual(len({s[0] for s in SCENARIOS}), len(SCENARIOS))
        with tempfile.TemporaryDirectory() as d:
            base = os.path.realpath(d)
            with ThreadPoolExecutor(min(8, (os.cpu_count() or 2))) as ex:
                todo = [k for k, s in enumerate(SCENARIOS) if not s[3].startswith("make ") or shutil.which("make")]
                results = list(ex.map(lambda k: run_scenario(base, k), todo))
            subprocess.run(["chmod", "-R", "u+rwx", base], check=False)
        for name, problems in results:
            with self.subTest(name):
                self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()
