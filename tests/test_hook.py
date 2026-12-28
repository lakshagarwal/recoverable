"""What people actually experience: silence on normal work, a clear note on real losses, and very few stops."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import recoverable
import vault
from adapters.common import Call
from recoverable import ASK, DENY, PASS

ENV = dict(os.environ, GIT_AUTHOR_NAME="T", GIT_AUTHOR_EMAIL="t@example.com", GIT_COMMITTER_NAME="T",
           GIT_COMMITTER_EMAIL="t@example.com", LC_ALL="C", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
           npm_config_update_notifier="false")


def git(cwd: str, *args: str) -> str:
    return subprocess.run(["git", "-C", cwd, *args], check=True, capture_output=True, text=True, env=ENV).stdout


def write(path: str, text: str = "x\n") -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    return path


def text(path: str) -> str:
    with open(path) as f:
        return f.read()


def new_repo(path: str) -> str:
    os.makedirs(path)
    git(path, "init", "-q", "-b", "main")
    write(os.path.join(path, "app.py"), "one\ntwo\nthree\nfour\n")
    write(os.path.join(path, ".gitignore"), "node_modules/\ndist/\n*.log\n*.db\n.env\n")
    git(path, "add", "-A")
    git(path, "commit", "-qm", "init")
    return os.path.realpath(path)


class Case(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = os.path.realpath(self.tmp.name)
        self.home, self.systmp = os.path.join(base, "home"), os.path.join(base, "systmp")
        os.makedirs(self.systmp)
        self.repo = new_repo(os.path.join(self.home, "proj"))
        self.store = vault.Store(os.path.join(base, "store"))
        self.n = 0

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def p(self, *parts: str) -> str:
        return os.path.join(self.repo, *parts)

    def before(self, cmd: str, cwd: str | None = None, **kw) -> recoverable.Decision:
        self.n += 1
        return recoverable.before(cmd, cwd or self.repo, key=str(self.n), home=self.home, temp_roots=[self.systmp],
                                  store=self.store, **kw)

    def run_it(self, cmd: str, cwd: str | None = None, *, check: bool = False) -> str:
        """The whole cycle: hook, the real command, hook. Returns what the person was told."""
        dec = self.before(cmd, cwd)
        self.assertEqual(dec.action, PASS, f"{cmd!r} was stopped: {dec.reason}")
        subprocess.run(["bash", "-c", cmd], cwd=cwd or self.repo, capture_output=True, check=check, env=dict(ENV, HOME=self.home))
        note = recoverable.after(str(self.n), home=self.home, store=self.store)
        return "\n".join(x for x in (dec.note, note) if x)

    def sh(self, cmd: str, cwd: str | None = None) -> str:
        r = subprocess.run(["bash", "-ec", cmd], cwd=cwd or self.repo, capture_output=True, text=True,
                           env=dict(ENV, HOME=self.home))
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout


class TestQuiet(Case):
    def test_normal_work_says_nothing_and_keeps_nothing(self) -> None:
        write(self.p("notes.txt"), "mine\n")
        write(self.p("app.py"), "one\ntwo\nEDIT\nfour\n")
        write(self.p(".env"), "KEY=1\n")
        write(self.p("node_modules", "a", "b.js"))
        write(self.p("dist", "o.js"))
        write(self.p("test.sh"), "echo ok\n")
        git(self.repo, "add", "test.sh")
        for cmd in (
            "ls -la", "cat app.py | head -3", "git status", "git diff > /dev/null 2>&1", "bash test.sh",
            "python3 -c 'print(1)'", "rm -rf node_modules dist", "mkdir -p out && echo built > out/x && rm -rf out",
            "git add app.py && git commit -qm wip", "echo more >> notes.txt && git add -A && git commit -qm two",
            "git switch -qc feature", "git switch -q main", "mv notes.txt renamed.txt", "git stash -u", "git stash pop",
            "git add -A && mkdir -p docs && git mv renamed.txt docs/", "rm app.py && git checkout app.py", "git commit --amend -qm three",
            "git branch tmp && git branch -D tmp", "T=$(mktemp -d); touch $T/x; rm -rf \"$T\"", "echo ANOTHER=2 >> .env",
            "echo log > run.log; echo again > run.log; rm run.log", "for i in 1 2; do echo $i; done",
            "git fetch 2>/dev/null; git log --oneline | cat", "cd docs && ls && cd - && pwd",
            "git worktree add -q ../wt -b side && git worktree remove ../wt",
        ):
            with self.subTest(cmd):
                self.assertEqual(self.run_it(cmd, check=True), "")
        left = [vault.touched_paths(m) for m in self.store.all()]
        self.assertEqual(left, [], "ordinary commands must not leave copies behind")
        self.assertEqual(git(self.repo, "for-each-ref", "refs/recoverable"), "")

    def test_reading_never_reaches_the_slow_path(self) -> None:
        from quick import harmless
        for cmd in ("ls", "git status && git diff", "grep -rn 'rm -rf' .", "cd src && cat x | head", "gh pr view 12", "git push", "git push -u origin feat", "git push origin HEAD:main",
                    "find . -name '*.py'", "sed -n 1,20p a.py", "git -C /x log", "git stash list", "npm ls"):
            self.assertTrue(harmless(cmd), cmd)
        for cmd in ("env rm x", "sort -o a b", "env CI=1 make clean", "uniq a b", "rm x", "ls; rm x", "echo x > a", "find . -delete", "sed -i s/a/b/ x", "git reset --hard", "npm test",
                    "ls $(rm x)", "cat a | xargs rm", "git stash drop", "git push -f", "git push origin +x", "git push origin :x", "git push -uf origin x", "cat <<E | sh\nrm x\nE", "git branch -D x", "./run"):
            self.assertFalse(harmless(cmd), cmd)

    def test_ordinary_edits_are_kept_but_not_announced(self) -> None:
        write(self.p("notes.txt"), "".join(f"line {k}\n" for k in range(20)))
        self.assertEqual(self.run_it("perl -pi -e 's/line 7$/seven/' notes.txt"), "")
        saves = self.store.all()
        self.assertEqual([m["loud"] for m in saves], [False])
        self.assertEqual(vault.touched_paths(saves[0]), [self.p("notes.txt")])

    def test_databases_do_not_pile_up(self) -> None:
        with open(self.p("dev.db"), "wb") as f:
            f.write(b"SQLite\0" + b"a" * 100)
        self.assertEqual(self.run_it("printf 'SQLite\\0bbbb' > dev.db"), "")
        self.assertEqual(self.store.ids(), [])


class TestFalseAlarms(Case):
    """Commands that move, rewrite or tidy up work without losing any of it."""

    def quiet(self, setup: str, cmd: str, cwd: str | None = None) -> None:
        with self.subTest(cmd):
            self.sh(setup)
            self.assertEqual(self.run_it(cmd, cwd), "")

    def test_rewriting_history(self) -> None:
        self.sh("git switch -qc feat; for i in 1 2 3; do echo $i >> f.txt; git add .; git commit -qm $i; done")
        self.quiet("", "git reset -q --soft HEAD~1 && git commit -qm again")
        self.quiet("", "git reset -q --soft HEAD~1")
        self.quiet("git commit -qm back", "git reset -q HEAD~1")
        self.quiet("git add -A; git commit -qm back", "git commit -q --amend -m better")
        self.quiet("git switch -q main; echo m > m.txt; git add .; git commit -qm m; git switch -q feat", "git rebase -q main")
        self.quiet("", "git switch -q main && git merge -q --squash feat && git commit -qm squashed")
        self.quiet("", "git branch -D feat")
        self.quiet("git switch -qc again; echo a > a.txt; git add .; git commit -qm a",
                   "git switch -q main && git cherry-pick again && git branch -D again")
        self.quiet("", "git revert --no-edit HEAD")

    def test_conflicts_nobody_touched(self) -> None:
        self.sh("git switch -qc other; echo theirs > app.py; echo o > o.py; git add .; git commit -qm t; git switch -q main; "
                "echo ours > app.py; git commit -qam o")
        self.quiet("git merge other || true", "git merge --abort")
        self.quiet("git merge other || true", "git reset -q --hard")
        self.quiet("git merge other || true", "git checkout -q --theirs app.py")
        self.sh("git reset -q --hard; git merge other || true; echo 'resolved by hand' > app.py")
        self.assertIn("app.py", self.run_it("git merge --abort"))

    def test_stashes_and_big_or_secret_files(self) -> None:
        self.sh("echo K=1 > server.key; head -c 11000000 /dev/zero > big.bin; echo e >> app.py")
        self.quiet("", "git stash -q -u")
        self.quiet("", "git stash pop -q")
        self.quiet("", "git switch -qc b && git add -A && git commit -qm all && git switch -q main")
        self.quiet("git worktree add -q ../wt; echo S=1 > .env; cp .env ../wt/.env", "git worktree remove --force ../wt")
        self.quiet("echo one >> app.py; git stash -q; echo two >> app.py; git stash -q", "git stash pop -q")
        self.assertIn("dropped stash", self.run_it("git checkout -q . && git stash clear"))

    def test_moves(self) -> None:
        self.sh("mkdir -p data/deep ../archive; echo 1 > data/a.csv; echo 2 > data/deep/b.csv; printf 'a b c d e f\\n' > draft.md")
        self.quiet("", "mv data ../archive/")
        self.quiet("", "mv ../archive/data renamed")
        self.quiet("", "mv renamed ../backup")
        self.quiet("", "mv draft.md final.md && perl -pi -e 's/a/z/' final.md")
        self.quiet("", "cp final.md copy.md && rm copy.md")
        self.quiet("mkdir -p ~/.Trash ~/bin; printf '#!/bin/sh\\nmv \"$@\" ~/.Trash/\\n' > ~/bin/trash; chmod +x ~/bin/trash",
                   "PATH=~/bin:$PATH; trash final.md")

    def test_the_trash(self) -> None:
        bin_dir = os.path.join(self.home, "bin")
        tool = write(os.path.join(bin_dir, "trash"), "#!/bin/sh\nmkdir -p ~/.Trash\nfor f; do mv \"$f\" ~/.Trash/; done\n")
        os.chmod(tool, 0o755)
        go = f"export PATH={bin_dir}:$PATH; "
        for cmd in ("trash a.txt b.txt", "trash [ab].txt", 'for f in a.txt b.txt; do trash "$f"; done',
                    'ls [ab].txt | while read f; do trash "$f"; done', "find . -name '?.txt' -exec trash {} +",
                    "ls [ab].txt | xargs trash"):
            write(self.p("a.txt"), "a text\n")
            write(self.p("b.txt"), "b text\n")
            with self.subTest(cmd):
                self.assertEqual(self.run_it(go + cmd), "")
                self.assertFalse(os.path.exists(self.p("a.txt")))
        # Deleting one file isn't excused by trashing another on the same line.
        for cmd, gone in (("trash a.txt; rm b.txt", "deleted b.txt"), ("rm b.txt && trash a.txt", "deleted b.txt"),
                          ("trash nope a.txt 2>/dev/null; rm -f a.txt b.txt", "b.txt"),
                          ('rm b.txt; for f in $(ls a.txt); do trash "$f"; done', "b.txt")):
            write(self.p("a.txt"), "a text\n")
            write(self.p("b.txt"), "b text\n")
            with self.subTest(cmd):
                self.assertIn(gone, self.run_it(go + cmd))

    def test_formatting_and_output(self) -> None:
        self.sh("printf \"const a = 'x'\\nconst b = [1,2]\\n\" > new.js; echo first > out.txt; echo '{\"n\": 1}' > state.json; "
                "echo log > dev.log; echo test-results >> .git/info/exclude; mkdir -p test-results; echo r > test-results/r.txt")
        old = "import re; p='new.js'; s=open(p).read(); open(p,'w').write(s.replace(\"'\", '\"').replace(',', ', ') + ';')"
        self.quiet("", f"python3 -c {json.dumps(old)}")
        self.quiet("", "echo second > out.txt")
        self.quiet("", "echo '{\"m\": 2}' > state.json")
        self.quiet("", "echo x > dev.log; rm dev.log")
        self.quiet("", "rm -rf test-results && mkdir test-results && echo q > test-results/q.txt")

    def test_other_agents_and_worktrees(self) -> None:
        self.sh("git worktree add -q -b w1 ../w1; git worktree add -q -b w2 ../w2; cd ../w2; echo x >> app.py; git stash -q")
        w1, w2 = os.path.join(self.home, "w1"), os.path.join(self.home, "w2")
        dec = self.before("bash -c 'npm test'", w1)
        self.sh(f"cd {w2}; git stash pop -q")
        self.assertEqual((dec.action, recoverable.after(str(self.n), home=self.home, store=self.store)), (PASS, ""))


class TestTells(Case):
    def test_says_exactly_what_was_lost(self) -> None:
        def check(cmd: str, *want: str, cwd: str | None = None) -> None:
            with self.subTest(cmd):
                write(self.p("app.py"), "one\ntwo\nEDIT\nfour\n")
                write(self.p("notes.txt"), "mine\n")
                write(self.p(".env"), "KEY=1\nOTHER=2\n")
                note = self.run_it(cmd, cwd)
                for w in want:
                    self.assertIn(w, note)
                self.assertEqual(note.count("To get it back:"), 1, note)
        check("rm notes.txt", "deleted notes.txt")
        check("git checkout .", "threw away uncommitted edits to app.py")
        check("git reset --hard && git clean -fd", "deleted notes.txt", "threw away uncommitted edits to app.py")
        check("python3 -c \"import os; os.remove('.env')\"", "deleted .env")
        check("echo KEY= > .env", "overwrote .env")
        write(self.p("notes.txt"), "mine\n")
        os.utime(self.p("notes.txt"), (1, 1))
        self.assertIn("overwrote notes.txt", self.run_it("echo different > notes.txt"))

    def test_dropped_commits_and_stashes(self) -> None:
        git(self.repo, "switch", "-qc", "ahead")
        for name in "ab":
            write(self.p(name), name)
            git(self.repo, "add", name)
            git(self.repo, "commit", "-qm", name)
        self.assertIn("dropped 2 commits on ahead", self.run_it("git reset -q --hard HEAD~2"))
        write(self.p("c"), "c")
        git(self.repo, "add", "c")
        git(self.repo, "commit", "-qm", "c")
        git(self.repo, "switch", "-q", "main")
        self.assertIn("the commits on branch ahead", self.run_it("git branch -D ahead"))
        write(self.p("app.py"), "edit\n")
        git(self.repo, "stash")
        self.assertIn("dropped stash", self.run_it("git stash drop"))

    def test_losses_that_are_easy_to_miss(self) -> None:
        def told(setup: str, cmd: str, want: str) -> None:
            with self.subTest(cmd):
                subprocess.run(["bash", "-ec", setup], cwd=self.repo, check=True, capture_output=True, env=ENV)
                self.assertIn(want, self.run_it(cmd))
        told("echo n > notes.txt", "env CI=1 rm notes.txt", "deleted notes.txt")
        told("mkdir -p d; echo n > d/x", "node -e \"require('fs').rmSync('d',{recursive:true})\" || rm -rf d", "deleted d/x")
        told("echo c > c.txt; git add c.txt; git commit -qm c",
             "git reset -q --hard HEAD~1 && echo z > z.py && git add z.py && git commit -qm redo", "dropped 1 commit")
        told("echo 1 >> app.py; git stash -q; echo 2 >> app.py; git stash -q", "git stash pop -q && git stash clear",
             "dropped stash")
        told("git checkout -q app.py; echo S=1 > .env; echo 1 >> app.py; git stash -q; echo 2 >> app.py; git stash -q",
             "git reflog expire --expire=now --all && git gc -q --prune=now", "dropped stash")
        told("git checkout -q .; seq 1 400000 > big.csv; touch -t 202001010000 big.csv",
             "head -n 100 big.csv > t && mv t big.csv", "overwrote big.csv")

    def test_hidden_snapshots_by_other_tools_do_not_count(self) -> None:
        snapshot = ("export GIT_INDEX_FILE=$(mktemp -u); git add -A; "
                    "git update-ref refs/t3/checkpoints/x $(git commit-tree $(git write-tree) -m snap)")
        write(self.p("notes.txt"), "".join(f"line {k}\n" for k in range(30)))
        subprocess.run(["bash", "-ec", snapshot], cwd=self.repo, check=True, capture_output=True, env=ENV)
        self.assertIn("deleted notes.txt", self.run_it("rm notes.txt"))
        write(self.p("notes.txt"), "".join(f"line {k}\n" for k in range(30)))
        self.assertEqual(self.run_it(f"perl -pi -e 's/line 7$/seven/' notes.txt; ({snapshot})"), "")

    def test_two_commands_naming_the_same_file_never_both_stay_quiet(self) -> None:
        self.before("codex exec 'fix app.py' app.py", session="outer")
        write(self.p("app.py"), "edit\n")
        dec = self.before("git checkout app.py", session="inner")
        git(self.repo, "checkout", "app.py")
        self.assertIn("app.py", recoverable.after(str(self.n), home=self.home, store=self.store), dec.reason)

    def test_an_outer_command_that_never_saved_the_edit_is_not_blamed(self) -> None:
        # One agent starts another: the outer command names app.py, but never saved the edit.
        self.before("codex exec 'fix app.py' app.py", session="outer")
        write(self.p("app.py"), "edit\n")
        dec = self.before("make undo", session="inner")
        git(self.repo, "checkout", "app.py")
        self.assertIn("app.py", recoverable.after(str(self.n), home=self.home, store=self.store), dec.reason)

    def test_denied_command_does_not_hide_the_next_loss(self) -> None:
        write(self.p("app.py"), "edit\n")
        self.before("rm app.py")
        self.assertIn("app.py", self.run_it("python3 -c \"import os; os.remove('app' + '.py')\""))

    def test_thousands_of_ignored_files(self) -> None:
        write(self.p(".git", "info", "exclude"), "data/\n")
        for k in range(12000):
            path = self.p("data", str(k % 20), f"{k}.json")
            if k < 20:
                os.makedirs(os.path.dirname(path))
            with open(path, "w") as f:
                f.write(str(k))
        write(self.p("notes.txt"), "mine\n")
        t = time.monotonic()
        self.assertEqual(self.run_it("bash ./x.sh"), "")
        self.assertLess(time.monotonic() - t, 5)
        self.assertIn("notes.txt", self.run_it("bash -c 'rm notes.txt'"))
        self.assertIn("deleted", self.run_it("rm -rf data"))
        done = vault.undo(self.store, self.store.all()[0])
        self.assertEqual((done.problems, len(os.listdir(self.p("data", "3")))), ([], 600))

    def test_overwriting_inside_folders_outside_a_repository(self) -> None:
        old = write(os.path.join(self.home, ".config", "app", "config.json"), "one two three four\n")
        os.utime(old, (1, 1))
        write(os.path.join(self.home, "config.json"), "completely different\n")
        self.assertIn("overwrote", self.run_it("cp config.json ~/.config/app/", self.home))

    def test_deleted_worktree(self) -> None:
        wt = os.path.join(self.home, "wt")
        git(self.repo, "worktree", "add", "-q", "-b", "side", wt)
        write(os.path.join(wt, "draft.md"), "draft\n")
        for cmd in (f"git worktree remove --force {wt}", f"rm -rf {wt}"):
            with self.subTest(cmd):
                self.assertIn("draft.md", self.run_it(cmd))
                self.assertFalse(os.path.exists(wt))
                done = vault.undo(self.store, self.store.all()[0])
                self.assertEqual(done.problems, [])
                self.assertEqual(text(os.path.join(wt, "draft.md")), "draft\n")
                self.assertEqual(git(wt, "branch", "--show-current").strip(), "side")

    def test_files_outside_any_repository(self) -> None:
        rc = write(os.path.join(self.home, ".zshrc"), "export A=1\nexport B=2\nexport C=3\n")
        os.utime(rc, (1, 1))
        old = write(os.path.join(self.home, "plain", "sub", "old.txt"), "old\n")
        self.assertIn("overwrote ~/.zshrc", self.run_it(f"echo hi > {rc}"))
        self.assertIn("deleted", self.run_it("rm -rf plain", self.home))
        done = vault.undo(self.store, self.store.all()[0])
        self.assertEqual((done.problems, text(old)), ([], "old\n"))
        self.assertEqual(self.run_it(f"mv {old} {self.home}/moved.txt"), "")

    def test_a_command_that_never_ran_leaves_nothing(self) -> None:
        write(self.p("notes.txt"), "mine\n")
        self.before("rm notes.txt")
        self.assertEqual(recoverable.after(str(self.n), home=self.home, store=self.store), "")
        self.assertEqual(self.store.ids(), [])


class TestForcePush(Case):
    """A bare repository stands in for GitHub; "Ana" pushes to it from her own clone."""

    def setUp(self) -> None:
        super().setUp()
        self.hub, self.ana = os.path.join(self.home, "hub.git"), os.path.join(self.home, "ana")
        self.sh(f"git init -q --bare -b main {self.hub}; git remote add origin {self.hub}; git push -qu origin main; "
                f"git clone -q {self.hub} {self.ana}")

    def commit(self, name: str) -> str:
        return f"echo {name} > {name}; git add {name}; git commit -qm {name}; "

    def ana_pushes(self, *names: str) -> str:
        env = "export GIT_AUTHOR_NAME=Ana; "
        self.sh(env + "git pull -q; " + "".join(self.commit(n) for n in names) + "git push -q", self.ana)
        return git(self.hub, "rev-parse", "main").strip()

    def test_replacing_commits_never_seen_here(self) -> None:
        theirs = self.ana_pushes("a1", "a2")
        tracking = git(self.repo, "rev-parse", "origin/main")
        self.sh(self.commit("mine"))
        for flags in ("--force origin main", "-f", "origin +main", "origin +HEAD:main"):
            with self.subTest(flags):
                note = self.run_it(f"git push -q {flags}")
                self.assertIn("dropped 2 commits (by Ana) from origin/main", note)
                self.assertNotEqual(git(self.hub, "rev-parse", "main").strip(), theirs)
                done = vault.undo(self.store, self.store.all()[0])
                self.assertEqual(done.problems, [])
                fix = done.messages[0].splitlines()[-1].strip()
                self.assertTrue(fix.startswith("git push --force-with-lease=main:"), fix)
                self.assertNotEqual(git(self.hub, "rev-parse", "main").strip(), theirs, "undo never pushes by itself")
                self.sh(fix)
                self.assertEqual(git(self.hub, "rev-parse", "main").strip(), theirs)
                self.sh(f"git branch | grep before-push | xargs git branch -qD; git update-ref refs/remotes/origin/main {tracking}")

    def test_looking_never_weakens_a_lease(self) -> None:
        self.ana_pushes("a1")
        tracking = git(self.repo, "rev-parse", "origin/main")
        self.sh(self.commit("mine"))
        self.before("git push --force-with-lease")
        self.assertEqual(git(self.repo, "rev-parse", "origin/main"), tracking)
        r = subprocess.run(["git", "push", "--force-with-lease"], cwd=self.repo, capture_output=True, text=True, env=ENV)
        self.assertNotEqual(r.returncode, 0, "the lease must still protect Ana's commit")
        self.assertEqual(recoverable.after(str(self.n), home=self.home, store=self.store), "")
        self.assertEqual(git(self.repo, "for-each-ref", "refs/recoverable"), "")

    def test_a_rejected_push_is_never_blamed_for_what_others_pushed(self) -> None:
        self.ana_pushes("b")
        self.sh(self.commit("mine"))
        for cmd in ("git push --force-with-lease origin main", "git push --force --dry-run origin main"):
            self.assertEqual(self.before(cmd).action, PASS)
            self.ana_pushes("c" + str(self.n))
            self.assertEqual(recoverable.after(str(self.n), home=self.home, store=self.store), "", cmd)

    def test_a_separate_push_address(self) -> None:
        self.sh(f"git clone -q --bare {self.hub} ../read.git; git remote set-url origin ../read.git; git remote set-url --push origin {self.hub}")
        self.ana_pushes("b")
        self.sh(self.commit("mine"))
        self.assertIn("dropped 1 commit (by Ana) from origin/main", self.run_it("git push -q --force origin main"))
        self.assertEqual(vault.undo(self.store, self.store.all()[0]).problems, [])
        self.assertIn("before-push", self.sh("git branch"))

    def test_deleting_a_remote_branch(self) -> None:
        self.sh("git switch -qc feat; " + self.commit("f1") + self.commit("f2") + "git push -qu origin feat; git switch -q main")
        self.assertEqual(self.run_it("git push -q origin --delete feat"), "", "the branch is still here")
        self.sh("git push -q origin feat; git branch -qD feat")
        self.assertIn("dropped origin/feat, with 2 commits", self.run_it("git push -q origin :feat"))

    def test_a_reset_then_a_force_push(self) -> None:
        self.sh(self.commit("a1") + self.commit("a2") + "git push -q")
        self.assertIn("2 commits", self.run_it("git reset -q --hard HEAD~2 && git push -qf"))

    def test_ordinary_pushes_stay_quiet(self) -> None:
        self.sh("git switch -qc feat; " + self.commit("f1") + "git push -qu origin feat")
        for setup, cmd in (
            ("echo more >> f1; git commit -qa --amend -m better", "git push -qf"),
            (self.commit("f2") + self.commit("f3") + "git push -q; git reset -q --soft HEAD~2; git commit -qm squashed",
             "git push -q --force-with-lease"),
            ("git switch -q main; " + self.commit("m1") + "git push -q; git switch -q feat; git rebase -q main", "git push -qf"),
            ("true", "git push -qf"), ("git switch -q main; git merge -q feat; git push -q", "git push -q origin --delete feat"),
            ("true", "git push -qf origin nothere || true"), ("git remote set-url origin /nowhere", "git push -qf || true"),
        ):
            with self.subTest(setup=setup, cmd=cmd):
                self.sh(setup)
                self.assertEqual(self.run_it(cmd), "")
        self.assertEqual(self.store.ids(), [])


class TestPlainDisks(Case):
    """Most Linux disks can't copy instantly. Big files are kept there as hard links, which cost nothing."""

    def setUp(self) -> None:
        super().setUp()
        plain = mock.patch.multiple(vault, _make_cloner=lambda: None, MAX_COPY_BYTES=1024 * 1024)
        plain.start()
        self.addCleanup(plain.stop)
        self.big = write(self.p("big.csv"), "".join(f"row {k},some text\n" for k in range(700000)))
        os.utime(self.big, (1, 1))
        os.chmod(self.big, 0o640)

    def test_deleting_a_big_file_can_be_undone(self) -> None:
        with open(self.big, "rb") as f:
            old = f.read()
        write(self.p("tidy.sh"), "rm -f big.csv\n")
        for cmd in ("rm big.csv", "bash tidy.sh", "git clean -fdq -e tidy.sh", "echo short > new && mv new big.csv"):
            with self.subTest(cmd):
                self.assertIn("big.csv", self.run_it(cmd))
                self.assertEqual(vault.undo(self.store, self.store.all()[0]).problems, [])
                with open(self.big, "rb") as f:
                    self.assertTrue(f.read() == old)
                self.assertEqual(stat.S_IMODE(os.stat(self.big).st_mode), 0o640)
                os.utime(self.big, (1, 1))

    def test_ordinary_commands_leave_the_file_exactly_as_it_was(self) -> None:
        self.assertEqual(self.run_it("npm test; true"), "")
        self.assertEqual(self.run_it("echo one more row >> big.csv"), "")
        st = os.stat(self.big)
        self.assertEqual((st.st_nlink, stat.S_IMODE(st.st_mode)), (1, 0o640))
        self.assertEqual(self.store.ids(), [])

    def test_says_so_when_a_big_file_is_cut_in_place(self) -> None:
        note = self.run_it("python3 -c \"import os; os.truncate('big.csv', 100)\"")
        self.assertIn("overwrote big.csv. There was no copy", note)
        self.assertEqual(self.store.ids(), [])

    def test_folders_and_secrets(self) -> None:
        for k in range(5):
            write(os.path.join(self.home, "plain", "in", f"{k}.bin"), "x" * 700000)
        write(os.path.join(self.home, "plain", ".env"), "K=1\n")
        dec = self.before("rm -rf plain", self.home)
        self.assertEqual(dec.action, PASS, dec.reason)
        links = {os.path.basename(p): os.stat(os.path.join(t, p)).st_nlink
                 for t, _, fs in os.walk(self.store.saves_dir) for p in fs if p in ("0.bin", ".env")}
        self.assertEqual(links, {"0.bin": 2, ".env": 1}, "a secret gets its own copy, so it can be forgotten")
        subprocess.run(["rm", "-rf", "plain"], cwd=self.home, check=True)
        self.assertIn("deleted", recoverable.after(str(self.n), home=self.home, store=self.store))
        vault.undo(self.store, self.store.all()[0])
        self.assertEqual(len(os.listdir(os.path.join(self.home, "plain", "in"))), 5)

    def test_a_restored_file_never_shares_storage_with_the_save(self) -> None:
        old = text(self.big)
        self.run_it("git clean -fdq")
        first = self.store.all()[0]
        self.assertEqual(vault.undo(self.store, first).problems, [])
        write(self.big, "abcd")
        self.run_it("git clean -fdq")
        self.assertEqual(vault.undo(self.store, first).problems, [])
        self.assertTrue(text(self.big) == old)

    def test_clearing_saves_never_changes_the_real_file(self) -> None:
        os.chmod(self.big, 0o400)
        save = self.before("rm big.csv").save
        real_file = os.stat(self.big)
        self.assertEqual(real_file.st_nlink, 2)
        unlink = os.unlink
        failed = False

        def fail_once(path, **kwargs):
            nonlocal failed
            if not failed and os.path.samestat(real_file, os.stat(path, **kwargs)):
                failed = True
                raise PermissionError(path)
            unlink(path, **kwargs)

        with mock.patch("os.unlink", fail_once):
            self.store.delete(save)
        self.assertTrue(failed)
        self.assertEqual(os.stat(self.big).st_nlink, 1)
        self.assertEqual(stat.S_IMODE(os.stat(self.big).st_mode), 0o400)


class TestStops(Case):
    def stops(self, action: str, cmd: str, cwd: str | None = None) -> None:
        with self.subTest(cmd):
            dec = self.before(cmd, cwd)
            self.assertEqual(dec.action, action, dec.reason or "allowed")

    def test_asks_only_about_what_no_copy_can_fix(self) -> None:
        write(os.path.join(self.home, ".ssh", "id_rsa"))
        write(os.path.join(self.home, "Documents", "x"))
        write(os.path.join(self.home, ".claude", "settings.json"))
        for cmd in ("rm -rf ~", "rm -rf ~/Documents", "rm ~/.ssh/id_rsa", "rm ~/.claude/settings.json", "rm -rf .git",
                    "rm -rf * .[^.]*", "rm -rf ../proj", "rm -rf /etc/hosts", "trash --empty", "trash-empty",
                    "gio trash --empty", "shred app.py", "rsync -a --delete a/ host:b/", "trash ~/.ssh",
                    f"mkdir -p in && rsync -a --delete in/ {self.repo}/"):
            self.stops(ASK, cmd)

    def test_the_trash_is_questioned_only_for_big_things(self) -> None:
        own = os.path.join(self.home, ".local", "state", "recoverable")
        for path in ("saves/1/f0", "stats.log"):
            write(os.path.join(own, path))
        for path in (".ssh/id_rsa", ".claude/skills/x/SKILL.md", ".claude/settings.json", "Documents/a.txt"):
            write(os.path.join(self.home, path))
        nested = new_repo(self.p("vendor", "lib"))
        for cmd, why in (("trash ~", "home folder"), ("trash ~/Documents", "top-level folder"),
                         ("trash ~/.claude", "top-level folder"), ("trash ~/.ssh/id_rsa", "your credentials"),
                         (f"trash {self.repo}", "whole git repository"), ("trash .git", "git's internal data"),
                         ("trash ~/.local/state/recoverable", "recoverable's own saved copies"),
                         ("trash ~/.local/state", "recoverable's own saved copies"),
                         ("trash ~/.local/state/recoverable/saves/1", "recoverable's own saved copies"),
                         ("rm -rf ~/.local/state/recoverable/saves", "recoverable's own saved copies"),
                         ("trash /usr", "system folder")):
            with self.subTest(cmd):
                dec = self.before(cmd)
                self.assertEqual(dec.action, ASK)
                self.assertIn(why, dec.reason)
        for cmd in ("trash app.py", "trash ~/Documents/a.txt", "trash ~/.claude/skills/x", "trash ~/.claude/settings.json",
                    "trash ~/.local/state/recoverable/stats.log", f"trash {nested}", 'trash "$f"', "trash missing"):
            self.stops(PASS, cmd)

    def test_blocks_only_what_it_cannot_see(self) -> None:
        plain = os.path.join(self.home, "plain")
        write(os.path.join(plain, "x"))
        for cmd in ('rm "$UNSET_VAR"', "rm -rf $(cat list)", 'cd "$W" && rm notes.txt', 'cd "$W" && git reset --hard',
                    "git --git-dir=/x/.git reset --hard", "while read f; do rm \"$f\"; done < list"):
            self.stops(DENY, cmd)
        for cmd in ("find . -name '*.txt' -delete", "find . -type f | xargs rm"):
            self.stops(DENY, cmd, plain)

    def test_ordinary_deletes_are_never_stopped(self) -> None:
        write(self.p("a[1].txt"))
        for cmd in ("rm -rf build", "rm part$i.txt", "find . -name '*.pyc' -delete", "git clean -fdx", "rm -f *.@(a|b)",
                    "git ls-files -o | xargs rm", "rm -f /tmp/result_$$.json", "rm 'a[1].txt'", "rm -rf ./x/$NAME",
                    'cd "$(mktemp -d)" && git init && git reset --hard && rm -rf *', "for i in $(seq 1 5); do rm t$i; done",
                    "git checkout -f main", "git worktree remove --force /tmp/nope", "docker rm -f web", "npm run clean",
                    f"cd {self.repo} && true && cd . && git checkout ."):
            self.stops(PASS, cmd)

    def test_when_no_copy_can_be_kept_the_person_decides(self) -> None:
        write(os.path.join(self.home, "plain", "x"))
        with mock.patch.object(vault, "MAX_FILES", 0):
            dec = self.before("rm -rf plain", self.home)
        self.assertEqual(dec.action, ASK)
        self.assertIn("for good", dec.reason)
        self.assertNotIn("install", dec.reason.lower())

    def test_when_saving_fails_dangerous_commands_ask_and_others_run(self) -> None:
        write(self.p("app.py"), "edit\n")
        self.store = vault.Store(write(os.path.join(self.systmp, "a-file")))
        self.assertEqual(self.before("git reset --hard").action, ASK)
        self.assertEqual(self.before("npm test").action, PASS)
        self.assertEqual(self.before("rm -rf ~/plain2 || true").action, PASS)

    def test_folders_full_of_repositories(self) -> None:
        def fill(top: str, n: int, extra: str = "") -> None:
            subprocess.run(["bash", "-ec", f"mkdir -p {top}/seed; cd {top}/seed; git init -q; echo x > x; {extra} "
                            f"cd ..; for i in $(seq {n}); do cp -R seed r$i; done"], check=True, env=ENV)
        scratch = os.path.join(self.systmp, "scratch")
        fill(scratch, 150)
        t = time.monotonic()
        self.assertEqual(self.run_it(f"rm -rf {scratch}"), "", "throwaway repositories in a temp folder are temp files")
        self.assertLess(time.monotonic() - t, 5)
        fill(scratch, 1, "git remote add origin /nowhere;")
        self.assertIn("deleted", self.run_it(f"rm -rf {scratch}"), "a clone with unpushed work isn't")
        work = os.path.join(self.home, "work")
        fill(work, 60, "git remote add origin /nowhere;")
        t = time.monotonic()
        self.assertIn("deleted ~/work", self.run_it(f"rm -rf {work}"))
        self.assertLess(time.monotonic() - t, 12)
        vault.undo(self.store, self.store.all()[0])
        self.assertTrue(os.path.exists(os.path.join(work, "r60", ".git", "HEAD")))

    def test_a_folder_that_no_longer_exists(self) -> None:
        self.stops(PASS, "cd ~ && npm test", self.p("gone"))


class TestStore(Case):
    def cli(self, *args: str, cwd: str | None = None) -> tuple[int, str]:
        r = subprocess.run([sys.executable, recoverable.__file__, *args], cwd=cwd or self.repo, capture_output=True,
                           text=True, env=dict(ENV, RECOVERABLE_HOME=self.store.path))
        return r.returncode, r.stdout + r.stderr

    def test_folder_permissions_come_back(self) -> None:
        for name, extra in (("whole", None), ("piecemeal", "node_modules")):
            top = os.path.join(self.home, name)
            write(os.path.join(top, "in", "f"))
            if extra:
                write(os.path.join(top, extra, "x"))  # left out, so the folder is copied file by file
            os.chmod(top, 0o755)
            os.chmod(os.path.join(top, "in"), 0o750)
            self.run_it(f"rm -rf {name}", self.home)
            vault.undo(self.store, self.store.all()[0])
            modes = [stat.S_IMODE(os.stat(p).st_mode) for p in (top, os.path.join(top, "in"))]
            self.assertEqual(modes, [0o755, 0o750], name)

    def test_undo_a_single_file_walks_back_through_versions(self) -> None:
        for when, v in enumerate(("one", "two"), 1):
            write(self.p("notes.txt"), v)
            before = set(self.store.ids())
            self.run_it("echo x > notes.txt")
            sid, = set(self.store.ids()) - before
            os.utime(os.path.join(self.store.saves_dir, sid, "meta.json"), (when, when))
        self.assertEqual(self.cli("undo", "notes.txt")[0], 0)
        self.assertEqual(text(self.p("notes.txt")), "two")
        self.assertEqual(self.cli("undo", "notes.txt")[0], 0)
        self.assertEqual(text(self.p("notes.txt")), "one")

    def test_undo_one_file_out_of_a_reset(self) -> None:
        write(self.p("app.py"), "edit\n")
        write(self.p("b.txt"), "b\n")
        git(self.repo, "add", "-A")
        self.run_it("git reset -q --hard")
        code, out = self.cli("undo", "b.txt")
        self.assertEqual((code, text(self.p("b.txt"))), (0, "b\n"), out)
        self.assertEqual(text(self.p("app.py")), "one\ntwo\nthree\nfour\n")

    def test_demo(self) -> None:
        bare = {"PATH": ENV["PATH"], "HOME": self.home, "TMPDIR": self.systmp, "RECOVERABLE_HOME": self.store.path}
        r = subprocess.run([sys.executable, recoverable.__file__, "demo"], cwd=self.home, env=bare, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("deleted notes.txt; threw away uncommitted edits to app.py", r.stdout)
        self.assertIn("a real undo", r.stdout)
        self.assertEqual(os.listdir(self.systmp), [], "it cleans up after itself")
        self.assertFalse(os.path.exists(self.store.path), "it isn't counted or kept")

    def test_plain_undo_stays_in_this_repository(self) -> None:
        other = new_repo(os.path.join(self.home, "other"))
        write(self.p("notes.txt"), "mine\n")
        self.run_it("rm notes.txt")
        write(os.path.join(other, "theirs.txt"))
        self.run_it("rm theirs.txt", other)
        code, out = self.cli("undo")
        self.assertEqual((code, text(self.p("notes.txt"))), (0, "mine\n"), out)
        self.assertFalse(os.path.exists(os.path.join(other, "theirs.txt")))
        self.assertEqual(self.cli("undo")[0], 1)

    def test_undo_leaves_later_work_alone(self) -> None:
        write(self.p("app.py"), "edit\n")
        write(self.p("other.txt"), "before\n")
        self.run_it("git checkout -q app.py")
        write(self.p("other.txt"), "written since\n")
        self.assertEqual(self.cli("undo")[0], 0)
        self.assertEqual((text(self.p("app.py")), text(self.p("other.txt"))), ("edit\n", "written since\n"))

    def test_undo_leaves_files_changed_since_alone(self) -> None:
        write(self.p("app.py"), "edit\n")
        write(self.p("notes.txt"), "mine\n")
        self.run_it("git add app.py && git commit -qm feature && rm notes.txt")
        write(self.p("app.py"), "newer\n")
        self.assertEqual(self.cli("undo")[0], 0)
        self.assertEqual((text(self.p("app.py")), text(self.p("notes.txt"))), ("newer\n", "mine\n"))
        self.assertIn("feature", git(self.repo, "log", "--oneline"))

    def test_undo_keeps_new_commits_but_still_returns_the_edits(self) -> None:
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "n")
        write(self.p("app.py"), "edit\n")
        self.run_it("git reset -q --hard HEAD~1")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "newer work")
        tip = git(self.repo, "rev-parse", "HEAD")
        code, out = self.cli("undo")
        self.assertEqual(code, 1)
        self.assertIn("HEAD has moved", out)
        self.assertEqual((git(self.repo, "rev-parse", "HEAD"), text(self.p("app.py"))), (tip, "edit\n"))

    def test_undo_never_touches_nested_repositories(self) -> None:
        nested = new_repo(self.p("vendor", "lib"))
        write(self.p("notes.txt"), "mine\n")
        self.run_it("python3 -c \"import os; os.remove('notes.txt')\"")
        git(nested, "commit", "-q", "--allow-empty", "-m", "later")
        self.assertEqual(self.cli("undo")[0], 0)
        self.assertIn("later", git(nested, "log", "--oneline"))
        self.assertEqual(text(self.p("notes.txt")), "mine\n")

    def test_uncommitted_files_survive_the_repository_itself(self) -> None:
        write(self.p("notes.txt"), "mine\n")
        self.run_it("python3 -c \"import shutil; shutil.rmtree('.git'); shutil.rmtree('.')\"")
        save = self.store.all()[0]
        os.makedirs(self.repo, exist_ok=True)
        done = vault.undo(self.store, save)
        self.assertEqual(text(self.p("notes.txt")), "mine\n", done.problems)

    def test_nothing_is_written_into_the_repository(self) -> None:
        write(self.p("notes.txt"), "private words\n")
        blob = git(self.repo, "hash-object", "notes.txt").strip()
        self.run_it("rm notes.txt")
        r = subprocess.run(["git", "-C", self.repo, "cat-file", "-e", blob], capture_output=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(git(self.repo, "for-each-ref", "refs/recoverable"), "")

    def test_secrets_are_forgotten_after_a_day(self) -> None:
        write(self.p(".env"), "SECRET=1\n")
        write(self.p("notes.txt"), "mine\n")
        self.run_it("rm .env notes.txt")
        m = self.store.all()[0]
        m["time"] -= 2 * 86400
        self.store.write_meta(os.path.join(self.store.saves_dir, m["id"]), m)
        self.store.prune(force=True)
        found = subprocess.run(["grep", "-r", "SECRET=1", self.store.path], capture_output=True, text=True).stdout
        self.assertEqual(found, "")
        vault.undo(self.store, self.store.find(m["id"]))
        self.assertEqual(text(self.p("notes.txt")), "mine\n")

    def test_skip_secrets_env_never_copies_secret_files(self) -> None:
        write(self.p(".env"), "TOP_SECRET_VALUE=999\n")
        write(self.p("notes.txt"), "mine\n")
        outside = write(os.path.join(self.home, "outside.key"), "OUTSIDE_SECRET=888\n")
        with mock.patch.dict(os.environ, {"RECOVERABLE_SKIP_SECRETS": "1"}):
            self.run_it(f"rm .env notes.txt {outside}")
        found = subprocess.run(
            ["grep", "-r", "-E", "TOP_SECRET_VALUE|OUTSIDE_SECRET", self.store.path],
            capture_output=True, text=True,
        ).stdout
        self.assertEqual(found, "")
        self.assertEqual(self.cli("undo")[0], 0)
        self.assertEqual(text(self.p("notes.txt")), "mine\n")
        self.assertFalse(os.path.exists(self.p(".env")))

    def test_store_is_private_and_clears_completely(self) -> None:
        write(self.p("notes.txt"), "mine\n")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "n")
        self.run_it("rm notes.txt; git reset -q --hard HEAD~1")
        self.assertEqual(stat.S_IMODE(os.stat(self.store.path).st_mode), 0o700)
        self.assertIn("deleted notes.txt", self.cli("list")[1])
        self.assertIn("can't be undone any more", self.cli("clear", vault.short_id(self.store.all()[0]))[1])
        self.assertEqual(self.store.ids(), [])
        write(self.p("notes.txt"), "mine\n")
        self.run_it("rm notes.txt")
        self.assertIn("Deleted 1 save", self.cli("clear")[1])
        left = [f for _, _, fs in os.walk(self.store.path) for f in fs if f not in (".pruned", "stats.log")]
        self.assertEqual(left, [])
        self.assertEqual(git(self.repo, "for-each-ref", "refs/recoverable"), "")

    def test_size_limit_drops_big_old_saves_and_keeps_small_new_ones(self) -> None:
        ids = []
        for k, size in enumerate((3, 3, 0)):
            name = write(self.p(f"f{k}.txt"), "z" * (size * 1024 * 1024 + 5))
            os.rename(name, self.p(f"secret{k}.key"))  # plain copies, so they count towards the limit
            self.run_it(f"rm secret{k}.key")
            sid, = set(self.store.ids()) - set(ids)
            ids.append(sid)
        with mock.patch.dict(os.environ, {"RECOVERABLE_MAX_MB": "4"}):
            with mock.patch("shutil.disk_usage", return_value=mock.Mock(total=8 << 30, free=2 << 30)):
                self.store.prune(force=True)
            self.assertEqual(len(self.store.ids()), 3, "nothing from the last day goes while there's disk space")
            for sid in ids:
                m = self.store.load(sid)
                m["time"] -= 2 * 86400
                self.store.write_meta(os.path.join(self.store.saves_dir, sid), m)
            self.store.prune(force=True)
        self.assertEqual(len(self.store.ids()), 2)
        self.assertIn(ids[2], self.store.ids())

    def test_parallel_agents(self) -> None:
        procs = []
        for k in range(8):
            write(self.p(f"n{k}.txt"), f"{k}\n")
        for k in range(8):
            code = (f"import sys; sys.path.insert(0, {os.path.dirname(recoverable.__file__)!r}); import os, recoverable, vault\n"
                    f"s = vault.Store({self.store.path!r}); a = dict(home={self.home!r}, store=s)\n"
                    f"d = recoverable.before('rm n{k}.txt', {self.repo!r}, key='k{k}', session='s{k}', temp_roots=[], **a); assert d.save, d.reason\n"
                    f"os.unlink({self.p(f'n{k}.txt')!r}); print(recoverable.after('k{k}', **a))")
            procs.append(subprocess.Popen([sys.executable, "-B", "-c", code], stdout=subprocess.PIPE, text=True))
        for k, pr in enumerate(procs):
            self.assertIn(f"n{k}.txt", pr.communicate(timeout=60)[0])
        for k in range(8):
            self.assertEqual(self.cli("undo", f"n{k}.txt")[0], 0)
            self.assertEqual(text(self.p(f"n{k}.txt")), f"{k}\n")

    def test_many_files_stay_fast(self) -> None:
        for k in range(1500):
            write(self.p("many", f"u{k}.txt"), f"{k}\n")
        t = time.monotonic()
        self.assertIn("deleted", self.run_it("rm -rf many"))
        self.assertLess(time.monotonic() - t, 6)
        vault.undo(self.store, self.store.all()[0])
        self.assertEqual(len(os.listdir(self.p("many"))), 1500)


class TestAdapters(Case):
    def hook(self, harness: str, cmd: str, *flags: str, tool: str | None = None) -> tuple[str, str]:
        here = os.path.dirname(os.path.abspath(recoverable.__file__))
        if harness == "antigravity":
            data = {"cwd": self.repo, "conversationId": "c", "result": "out",
                    "toolCall": {"id": "1", "name": tool or "run_command", "args": {"CommandLine": cmd}}}
        else:
            data = {"cwd": self.repo, "session_id": "s", "tool_use_id": "1", "tool_name": tool or "Bash",
                    "tool_input": {"command": cmd}}
        return self.raw(os.path.join(here, "adapters", harness + ".py"), json.dumps(data), *flags)

    def raw(self, script: str, stdin: str, *flags: str) -> tuple[str, str]:
        r = subprocess.run([sys.executable, script, *flags], input=stdin, capture_output=True, text=True,
                           env=dict(ENV, HOME=self.home, RECOVERABLE_HOME=self.store.path))
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout, r.stderr

    def test_full_cycle_with_the_printed_undo_command(self) -> None:
        for harness in ("claude", "codex", "antigravity"):
            with self.subTest(harness):
                write(self.p("notes.txt"), harness)
                self.assertEqual(self.hook(harness, "rm notes.txt"), ("", ""), "nothing is said, or approved, up front")
                os.unlink(self.p("notes.txt"))
                out = json.loads(self.hook(harness, "rm notes.txt", "--after")[0])
                if harness == "antigravity":
                    self.assertTrue(out["overwriteResult"].startswith("out\n"))
                    note = out["overwriteResult"]
                else:
                    self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "PostToolUse")
                    note = out["systemMessage"]
                undo = note.split("To get it back: ")[1].strip()
                subprocess.run(["bash", "-c", undo], cwd=self.repo, check=True, capture_output=True,
                               env=dict(os.environ, RECOVERABLE_HOME=self.store.path))
                self.assertEqual(text(self.p("notes.txt")), harness)

    def test_asking_uses_what_each_harness_supports(self) -> None:
        cmd = "rm -rf .git"
        self.assertEqual(json.loads(self.hook("claude", cmd)[0])["hookSpecificOutput"]["permissionDecision"], "ask")
        codex = json.loads(self.hook("codex", cmd)[0])["hookSpecificOutput"]
        self.assertEqual(codex["permissionDecision"], "deny")
        self.assertIn("Ask the user to run this themselves", codex["permissionDecisionReason"])
        self.assertEqual(json.loads(self.hook("antigravity", cmd)[0])["decision"], "force_ask")

    def test_running_out_of_time_asks_about_deletes_and_lets_the_rest_run(self) -> None:
        slow = write(os.path.join(self.home, "slow", "git"), "#!/bin/sh\nsleep 30\n")
        os.chmod(slow, 0o755)
        here = os.path.join(os.path.dirname(os.path.abspath(recoverable.__file__)), "adapters", "claude.py")
        procs = []
        for cmd in ("npm test", "git reset --hard"):
            data = json.dumps({"cwd": self.repo, "session_id": "s", "tool_name": "Bash", "tool_input": {"command": cmd}})
            pr = subprocess.Popen([sys.executable, here], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                  env=dict(ENV, HOME=self.home, RECOVERABLE_HOME=self.store.path,
                                           PATH=os.path.dirname(slow) + os.pathsep + ENV["PATH"]))
            pr.stdin.write(data)
            pr.stdin.close()
            pr.stdin = None
            procs.append(pr)
        t = time.monotonic()
        outs = [json.loads(pr.communicate(timeout=40)[0] or "{}").get("hookSpecificOutput", {}) for pr in procs]
        self.assertLess(time.monotonic() - t, 14.5)
        self.assertNotIn("permissionDecision", outs[0])
        self.assertEqual(outs[1].get("permissionDecision"), "ask")

    def test_payload_cwd_survives_a_deleted_process_directory(self) -> None:
        data = {"cwd": self.repo, "tool_name": "Bash", "tool_input": {"command": "rm app.py"}}
        with mock.patch("os.getcwd", side_effect=FileNotFoundError):
            self.assertEqual(Call(data, "claude").cwd, self.repo)

    def test_other_tools_are_ignored(self) -> None:
        for harness in ("claude", "codex", "antigravity"):
            self.assertEqual(self.hook(harness, "rm -rf .git", tool="Read"), ("", ""))

    def test_when_the_hook_breaks_ordinary_work_goes_on(self) -> None:
        here = os.path.join(os.path.dirname(os.path.abspath(recoverable.__file__)), "adapters")
        for harness in ("claude", "codex", "antigravity"):
            script = os.path.join(here, harness + ".py")
            for bad in ("", "{bad", "[]", "{}", '{"tool_name": "Bash", "tool_input": {}}',
                        '{"toolCall": {"name": "run_command", "args": {}}}'):
                out, err = self.raw(script, bad)
                self.assertIn("without a safety copy", out + err, f"{harness} said nothing about {bad!r}")
                self.assertNotIn("permissionDecision", out)
                self.assertNotIn('"decision"', out)
                self.assertEqual(self.raw(script, bad, "--after")[0], "")
        # A crash inside: unreadable git metadata, a full disk, a bug of ours.
        broken = os.path.join(self.systmp, "broken")
        subprocess.run(["cp", "-R", os.path.dirname(here), broken], check=True)
        for module in ("vault.py", "quick.py"):
            write(os.path.join(broken, module), "raise RuntimeError('boom')\n")
            for cmd, asks in (("npm test", False), ("rm notes.txt", True), ("git reset --hard", True)):
                data = json.dumps({"cwd": self.repo, "tool_name": "Bash", "tool_input": {"command": cmd}})
                out = json.loads(self.raw(os.path.join(broken, "adapters", "claude.py"), data)[0])["hookSpecificOutput"]
                self.assertEqual(out.get("permissionDecision"), "ask" if asks else None, (module, cmd))
            out, err = self.raw(os.path.join(broken, "adapters", "claude.py"), data, "--after")
            self.assertEqual(out, "")
            self.assertIn("couldn't check what that command changed", err)

    def test_a_separate_store_keeps_its_own_tally(self) -> None:
        elsewhere = os.path.join(self.systmp, "real")
        with mock.patch.dict(os.environ, {"RECOVERABLE_HOME": elsewhere}):
            write(self.p("notes.txt"), "mine\n")
            self.assertIn("deleted", self.run_it("rm notes.txt"))
        self.assertFalse(os.path.exists(elsewhere))
        self.assertIn(" lost 1 1", text(os.path.join(self.store.path, "stats.log")))

    def test_stats_count_without_recording_commands(self) -> None:
        write(self.p("secretname.txt"), "mine\n")
        self.hook("claude", "ls secretname.txt")
        self.hook("codex", "rm secretname.txt")
        os.unlink(self.p("secretname.txt"))
        self.hook("codex", "rm secretname.txt", "--after")
        self.hook("antigravity", "rm -rf .git")
        here = os.path.dirname(os.path.abspath(recoverable.__file__))
        env = dict(ENV, RECOVERABLE_HOME=self.store.path)
        tool = [sys.executable, os.path.join(here, "recoverable.py")]
        subprocess.run([*tool, "undo"], cwd=self.repo, env=env, check=True, capture_output=True)
        out = subprocess.run([*tool, "stats"], env=env, check=True, capture_output=True, text=True).stdout
        for want in ("3  shell commands (Claude Code 1, Codex 1, Antigravity 1)", "2  could change files",
                     "1  loss reported (1 file, commit or stash in all)", "1  undo (1 file, commit or stash put back)", "1  command stopped"):
            self.assertIn(want, out)
        log = os.path.join(self.store.path, "stats.log")
        self.assertNotIn("secretname", text(log))
        self.assertEqual(stat.S_IMODE(os.stat(log).st_mode), 0o600)
        with open(log, "a") as f:
            f.write("2026-01-01 claude read 1 0\n" * 50000)
        subprocess.run([*tool, "stats"], env=env, check=True, capture_output=True)
        self.assertLess(os.path.getsize(log), 1000, "a long tally gets folded")
        self.assertIn("50,003", subprocess.run([*tool, "stats"], env=env, capture_output=True, text=True).stdout)


if __name__ == "__main__":
    unittest.main()
