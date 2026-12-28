"""Edge cases in undo safety, privacy, loss detection, and multi-agent coordination."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

import recoverable
import vault
from quick import harmless
from recoverable import PASS
from tests.test_hook import ENV, Case, text, write

HERE = os.path.dirname(os.path.abspath(recoverable.__file__))
FORGET = "git reflog expire --expire=now --all; git gc -q --prune=now"


class Edges(Case):
    def undo(self, meta: dict | None = None) -> vault.Undone:
        done = vault.undo(self.store, meta or self.store.all()[0])
        self.assertEqual(done.problems, [])
        return done

    def cli(self, *args: str, cwd: str | None = None) -> str:
        return subprocess.run([sys.executable, os.path.join(HERE, "recoverable.py"), *args], cwd=cwd or self.repo,
                              capture_output=True, text=True, env=dict(ENV, HOME=self.home, RECOVERABLE_HOME=self.store.path)).stdout

    def stored(self, words: str) -> str:
        return subprocess.run(["grep", "-rl", words, self.store.path], capture_output=True, text=True).stdout

    def start(self, cmd: str, session: str, cwd: str | None = None) -> str:
        self.assertEqual(self.before(cmd, cwd, session=session).action, PASS)
        return str(self.n)

    def finish(self, key: str, **kw) -> str:
        return recoverable.after(key, home=self.home, store=self.store, **kw)

    def age(self, when: float = 1) -> None:
        folder = os.path.join(self.store.path, "pending")
        for f in os.listdir(folder):
            os.utime(os.path.join(folder, f), (when, when))


class TestUndoIsSafe(Edges):
    def test_never_writes_through_a_link_that_replaced_a_folder(self) -> None:
        for name, theirs in (("app.ini", "team\n"), (".env", "KEY=team\n"), ("app.ini", "mine\n"), (".env", "mine\n")):
            for cmd in ("rm -rf config && ln -s ../shared config", "bash swap.sh"):
                with self.subTest(name=name, theirs=theirs, cmd=cmd):
                    self.sh("rm -rf config ../shared")
                    write(self.p("swap.sh"), "rm -rf config\nln -s ../shared config\n")
                    write(self.p("config", name), "mine\n")
                    write(self.p("config", "only-here.txt"), "only here\n")
                    shared = write(os.path.join(self.home, "shared", name), theirs)
                    self.assertIn("deleted config", self.run_it(cmd))
                    done = self.undo()
                    self.assertEqual((text(shared), os.listdir(os.path.dirname(shared))), (theirs, [name]))
                    self.assertFalse(os.path.islink(self.p("config")))
                    self.assertEqual((text(self.p("config", name)), text(self.p("config", "only-here.txt"))),
                                     ("mine\n", "only here\n"))
                    self.undo(self.store.find(done.back))
                    self.assertTrue(os.path.islink(self.p("config")), "undoing the undo brings the link back")
                    self.assertEqual((text(shared), os.listdir(os.path.dirname(shared))), (theirs, [name]))

    def test_refuses_when_a_folder_outside_the_project_became_a_link(self) -> None:
        mine = write(os.path.join(self.home, "plain", "conf", "a.txt"), "mine\n")
        theirs = write(os.path.join(self.home, "other", "a.txt"), "team\n")
        self.assertIn("a.txt", self.run_it(f"rm {mine}; rmdir ~/plain/conf; ln -s ../other ~/plain/conf"))
        done = vault.undo(self.store, self.store.all()[0])
        self.assertEqual((text(theirs), done.paths), ("team\n", []))
        self.assertIn("is a link to somewhere else now", done.problems[0])

    def test_a_project_that_moved_and_left_a_link_behind(self) -> None:
        write(self.p("n.txt"), "note\n")
        write(self.p(".env"), "K=1\n")
        self.run_it("rm n.txt .env")
        self.sh("mv proj moved; ln -s moved proj", self.home)
        self.undo()
        self.assertEqual(self.sh("cat moved/n.txt moved/.env", self.home), "note\nK=1\n")

    def test_repositories_with_longer_ids(self) -> None:
        self.sh("git init -q --object-format=sha256 -b main ../new; cd ../new; echo a > a; git add a; git commit -qm a; git switch -qc x; "
                "echo x > x; git add x; git commit -qm x; git switch -q main; echo staged > a; git add a; echo a > a; echo n > n")
        new = os.path.join(self.home, "new")
        note = self.run_it("git reset -q --hard; rm n; git branch -D x", new)
        for want in ("deleted n", "staged edits to a", "branch x"):
            self.assertIn(want, note)
        self.undo()
        self.assertEqual(self.sh("git show :a; cat n; git show x:x", new), "staged\nn\nx\n")

    def test_never_deletes_through_a_link_either(self) -> None:
        self.sh("mkdir lib; echo 1 > lib/old.py; echo 2 > lib/b.py; git add -A; git commit -qm lib; rm lib/old.py; echo EDIT > lib/b.py")
        theirs = write(os.path.join(self.home, "shared", "old.py"), "team\n")
        self.assertIn("lib/b.py", self.run_it("rm -rf lib && ln -s ../shared lib && git reset -q"))
        self.undo()
        self.assertEqual((text(theirs), text(self.p("lib", "b.py"))), ("team\n", "EDIT\n"))
        self.assertFalse(os.path.exists(self.p("lib", "old.py")))

    def test_a_folder_moved_away_and_linked_back_is_not_a_loss(self) -> None:
        write(self.p("config", "app.ini"), "mine\n")
        self.sh("mkdir ../dotfiles")
        self.assertEqual(self.run_it("mv config ../dotfiles/ && ln -s ../dotfiles/config config"), "")
        write(self.p("other", "app.ini"), "mine too\n")
        write(self.p("move.sh"), "mv other ../dotfiles/\nln -s ../dotfiles/other other\n")
        self.assertEqual(self.run_it("bash move.sh"), "")

    def test_a_worktree_comes_back_on_its_branch(self) -> None:
        self.sh("git worktree add -q -b side ../wt; cd ../wt; echo s > s.txt; git add .; git commit -qm s; echo d > draft.md")
        note = self.run_it("git worktree remove --force ../wt && git branch -D side")
        self.assertEqual(note.count("branch side"), 1, note)
        self.undo()
        self.assertEqual(self.sh("git branch --show-current; cat draft.md s.txt", os.path.join(self.home, "wt")), "side\nd\ns\n")

    def test_says_why_a_plain_undo_does_nothing(self) -> None:
        write(self.p("app.py"), "my edit\n")
        self.run_it("git checkout .")
        write(self.p("app.py"), "a newer edit\n")
        out = self.cli("undo")
        self.assertIn("app.py", out)
        self.assertIn("changed since", out)
        self.assertEqual(text(self.p("app.py")), "a newer edit\n")
        self.cli("undo", "app.py")
        self.assertEqual(text(self.p("app.py")), "my edit\n")
        write(self.p(".env"), "K=1\n")
        self.run_it("rm .env")
        write(self.p(".env"), "K=2\n")
        self.assertIn("changed since", self.cli("undo"))
        self.assertEqual(text(self.p(".env")), "K=2\n")


class TestPrivacy(Edges):
    def test_nothing_is_added_to_the_repository(self) -> None:
        write(self.p(".env"), "TOKEN=abc\n")
        write(self.p("n.txt"), "note\n")
        self.sh("git stash -qa; git switch -qc gone; echo g > g; git add g; git commit -qm g; git switch -q main")
        self.assertIn("dropped stash", self.run_it("git stash drop"))
        self.assertIn("branch gone", self.run_it("git branch -D gone"))
        self.assertEqual(self.sh("git for-each-ref --format='%(refname)'"), "refs/heads/main\n")
        self.sh(FORGET)
        for meta in self.store.all():
            self.undo(meta)
        self.sh("git stash pop -q; git fsck --strict; git show gone:g")
        self.assertEqual((text(self.p(".env")), text(self.p("n.txt"))), ("TOKEN=abc\n", "note\n"))

    def test_the_secret_opt_out_covers_every_way_of_copying(self) -> None:
        os.environ["RECOVERABLE_SKIP_SECRETS"] = "1"
        try:
            for k in range(501):
                write(self.p("data", f"{k}.txt"), str(k))
            write(self.p("data", "deep", ".env"), "TOP_SECRET=1\n")
            write(self.p("n.txt"), "note\n")
            self.sh("echo data/ >> .git/info/exclude")
            plain = os.path.join(self.home, "plain")
            self.sh(f"cp -R data {plain}")
            dec = self.before("git clean -fdxq")
            self.assertEqual((dec.action, self.stored("TOP_SECRET")), (PASS, ""))
            for cmd in ("git clean -fdxq", f"rm -rf {plain}"):
                self.assertIn("deleted", self.run_it(cmd))
                self.assertEqual(self.stored("TOP_SECRET"), "", cmd)
            write(self.p(".env"), "TOP_SECRET=2\n")
            write(self.p("n.txt"), "note\n")
            self.sh("git stash -qa")
            self.run_it("git stash drop")
            self.sh("for p in $(find $STORE -name '*.idx'); do git show-index < $p; done | cut -d' ' -f2 | sort > ../held; "
                    "printf 'TOP_SECRET=2\\n' | git hash-object --stdin > ../secret".replace("$STORE", self.store.path))
            self.assertNotIn(text(os.path.join(self.home, "secret")), text(os.path.join(self.home, "held")))
        finally:
            del os.environ["RECOVERABLE_SKIP_SECRETS"]

    def test_a_secret_handed_over_once_is_never_copied(self) -> None:
        key = write(os.path.join(self.home, ".t3", "userdata", "secrets", "files", "736790f9"), "TOP_SECRET=7\n")
        dec = self.before(f"cat {key} | wc -c; rm -f {key}")
        self.assertEqual((dec.action, self.stored("TOP_SECRET")), (PASS, ""))
        os.unlink(key)
        self.assertEqual(recoverable.after(str(self.n), home=self.home, store=self.store), "")

    def test_light_mode_still_saves_secrets_in_ignored_folders(self) -> None:
        self.sh("printf 'config/\\n' >> .git/info/exclude")
        write(self.p("config", "deep", ".env"), "K=1\n")
        write(self.p("reset.sh"), "rm -rf config\n")
        self.store.note(self.repo, "slow")
        self.assertIn(".env", self.run_it("./reset.sh || bash reset.sh"))
        self.undo()
        self.assertEqual(text(self.p("config", "deep", ".env")), "K=1\n")


class TestNothingSlipsBy(Edges):
    def test_work_that_was_only_staged(self) -> None:
        stage = "echo 'only in the index' > app.py; git add app.py; "
        for back, cmd in (("git show HEAD:app.py > app.py", "git reset --hard"), ("git show HEAD:app.py > app.py", "git restore --staged app.py"),
                          ("git show HEAD:app.py > app.py", "git reset -q"), ("rm app.py", "git reset --hard")):
            with self.subTest(back=back, cmd=cmd):
                self.sh(stage + back)
                note = self.run_it(cmd)
                self.assertIn("app.py", note)
                self.sh(FORGET)
                self.undo()
                self.assertEqual(self.sh("git show :app.py"), "only in the index\n")
                self.sh("git reset -q --hard")
        self.sh("printf 'a draft of it\\n' > n.txt; git add n.txt; echo rewritten > n.txt")
        self.assertEqual(self.run_it("git commit -qam n"), "", "a newer version is how work goes on")
        self.sh(FORGET)
        self.undo()  # but the draft is kept for a week
        self.assertEqual(self.sh("git show :n.txt; git reset -q --hard; git rm -q n.txt; git commit -qm rm"), "a draft of it\n")
        self.sh("echo staged only > new.txt; git add new.txt; rm new.txt")
        self.assertIn("new.txt", self.run_it("git reset -q"))

    def test_staging_as_usual_stays_quiet(self) -> None:
        lines = "".join(f"line {k}\n" for k in range(30))
        write(self.p("app.py"), lines)
        self.sh("git add app.py; echo more >> app.py")
        for cmd in ("git reset -q", "git add -A && git commit -qm x", "git reset -q --soft HEAD~1", "git restore --staged app.py",
                    "git add app.py && git stash -q", "git stash pop -q"):
            with self.subTest(cmd):
                self.assertEqual(self.run_it(cmd), "")
        self.sh("git add app.py; echo more >> app.py")
        self.assertEqual(self.run_it("git stash -q && git stash pop -q"), "")

    def test_small_edits_that_change_everything(self) -> None:
        write(self.p("limits.py"), "if amount > limit:\n    stop()\n" + "".join(f"v{k} = {k}\n" for k in range(3000)))
        self.sh("git add -A; git commit -qm limits")
        for old, new in (("amount > limit", "amount >= limit"), ("v7 = 7\n", "v7 = 8\n"), ("v9 = 9\n", ""), ("amount > limit", "limit > amount")):
            with self.subTest(new=new):
                edited = text(self.p("limits.py")).replace(old, new)
                write(self.p("limits.py"), edited)
                self.assertIn("limits.py", self.run_it("git restore limits.py"))
                self.undo()
                self.assertEqual(text(self.p("limits.py")), edited)
                self.sh("git checkout -q .")
        write(self.p("limits.py"), text(self.p("limits.py")).replace("stop()", "stop( )"))
        self.assertEqual(self.run_it("git restore limits.py"), "", "only the layout differs")

    def test_a_makefile_that_drops_stashes_and_branches(self) -> None:
        write(self.p("Makefile"), "clean:\n\tgit stash clear\n\tgit branch -D side\n")
        self.sh("git add -A; git commit -qm m; echo work > w; git stash -qu; git switch -qc side; echo s > s; git add s; git commit -qm s; "
                "git switch -q main")
        note = self.run_it("make clean")
        self.assertIn("dropped stash", note.replace("the commits on branch side, ", ""))
        self.assertIn("branch side", note)
        self.undo()
        self.assertIn("side", self.sh("git stash pop -q; cat w; git branch"))

    def test_branches_deleted_through_a_pipe(self) -> None:
        self.sh("git switch -qc side; echo s > s; git add s; git commit -qm s; git switch -q main")
        self.assertIn("branch side", self.run_it("echo side | xargs -I{} git -C proj branch -D {}", self.home))

    def test_staged_work_when_git_cleans_up_at_once(self) -> None:
        self.sh("echo 'only in the index' > app.py; git add app.py; git show HEAD:app.py > app.py")
        self.assertIn("app.py", self.run_it(f"git reset -q --hard; {FORGET}"))
        self.undo()
        self.assertEqual(self.sh("git show :app.py"), "only in the index\n")

    def test_only_what_surely_reads_takes_the_shortcut(self) -> None:
        for cmd in ("npm install view", "docker rm ps", "gh repo clone list", "git diff --output=notes.txt", "git archive -o notes.txt HEAD",
                    "git bundle create notes.txt HEAD", "sed -n 'w notes.txt' app.py", "find . -fprint0 notes.txt", "aws s3 rm s3://b/ls"):
            self.assertFalse(harmless(cmd), cmd)
        for cmd in ("npm ls", "docker ps -a", "gh pr view 12", "gh api repos/x/y", "aws s3 ls", "git diff --stat", "sed -n '/word/p' app.py",
                    "kubectl get pods", "gh run list"):
            self.assertTrue(harmless(cmd), cmd)
        write(self.p("cleanup.py"), "import os\ndef go(): os.path.exists('notes.txt') and os.remove('notes.txt')\n")
        for cmd in ("uv run --group test python3 -c \"import os; os.remove('notes.txt')\"", "time -o file rm notes.txt", "npx test notes.txt",
                    "uv run pytest tests/git", "sudo -u me cat notes.txt", "uv run --with x --group git pytest",
                    "python3 -c \"import sys; sys.path.insert(0, '.'); import cleanup; cleanup.go()\"",
                    "python3 -c \"from pathlib import Path; print('wiped', file=Path('notes.txt').open('w'))\"",
                    "python3 -c \"import os as o; o.truncate('notes.txt', 0)\"", "python3 -c \"import json, cleanup; cleanup.go()\"",
                    "python3 -c \"getattr(__import__('o' + 's'), 'rem' + 'ove')('notes.txt')\"", "python3 cleanup.py -c 'print(1)'",
                    "python3 -c \"open('notes.txt', mode='w')\"", "python3 -c \"m='w'; open('notes.txt', m)\"",
                    "python3 -m cleanup - <<E\nprint(1)\nE", "node -e \"const f = require('f' + 's'); f['rm' + 'Sync']('notes.txt')\"",
                    "python3 -c \"import urllib.request as u; u.urlretrieve('file:///etc/hosts', 'notes.txt')\""):
            with self.subTest(cmd):
                write(self.p("notes.txt"), "mine\n")
                dec = self.before(cmd)
                self.assertIsNotNone(dec.save, "nothing was saved first")
                recoverable.after(str(self.n), home=self.home, store=self.store)
        for cmd in ("python3 -c 'import re; print(re.sub(\"\\*\", \"\", \"a\"))'", "python3 -c \"import json; print(json.load(open('a.json'))['x'])\"", "python3 -c 'import sys, os; print(os.getcwd(), sys.argv)' x",
                    "python3 - <<'E'\nfrom pathlib import Path\nfor p in Path('.').glob('*.py'):\n    print(p, len(p.read_text().split()))\nE",
                    "node -e \"const fs = require('fs'); console.log(JSON.parse(fs.readFileSync('a.json')).x)\""):
            with self.subTest(cmd):
                self.assertIsNone(self.before(cmd).save, "only reads")


class TestManyAgents(Edges):
    def test_a_quiet_edit_by_one_never_hides_a_delete_by_another(self) -> None:
        write(self.p("app.py"), "".join(f"line {k}\n" for k in range(20)))
        write(self.p("notes.txt"), "mine\n")
        b = self.start("python3 edit.py app.py notes.txt", "b")
        self.sh("perl -pi -e 's/line 5$/LINE/' app.py")
        self.assertEqual(self.finish(b), "")
        a = self.start("git clean -fd", "a")
        self.sh("git clean -fdq")
        self.assertIn("deleted notes.txt", self.finish(a))

    def test_one_loss_is_reported_once_by_whoever_caused_it(self) -> None:
        for first in ("a", "b"):
            with self.subTest(finishes_first=first):
                self.sh("git switch -qC side; echo s > s; git add s; git commit -qm s; git switch -q main; git checkout -q .; "
                        "echo m > m; git add m; git commit -qm m")
                write(self.p("app.py"), "my edit\n")
                write(self.p(".env"), "K=1\n")
                a = self.start("npm test", "a")
                b = self.start("git reset --hard HEAD~1 && rm .env && git branch -D side", "b")
                self.sh("git reset -q --hard HEAD~1 && rm .env && git branch -qD side")
                notes = {k: self.finish({"a": a, "b": b}[k]) for k in ((first, "b") if first == "a" else ("b", "a"))}
                self.assertEqual(notes["a"], "")
                for want in ("app.py", ".env", "side", "1 commit on main"):
                    self.assertIn(want, notes["b"])
                self.store.prune(force=True, days=0)

    def test_an_edit_made_while_something_else_runs_is_not_forgotten(self) -> None:
        write(self.p("app.py"), "first version\n")
        a = self.start("git checkout app.py", "a")
        b = self.start("perl -pi -e s/first/second/ app.py", "b")
        self.sh("perl -pi -e s/first/second/ app.py")
        self.finish(b)
        self.sh("git checkout -q app.py")
        self.assertIn("app.py", self.finish(a))


class TestAntigravity(Edges):
    def hook(self, cmd: str, *flags: str, n: str = "1", result: str | None = "out", **args: object) -> str:
        data = {"cwd": self.repo, "conversationId": "c", "toolCall": {
            "id": n, "name": "run_command", "args": {"CommandLine": cmd, **args}}}
        if result is not None and flags:
            data["result"] = result
        r = subprocess.run([sys.executable, os.path.join(HERE, "adapters", "antigravity.py"), *flags], input=json.dumps(data),
                           capture_output=True, text=True, env=dict(ENV, HOME=self.home, RECOVERABLE_HOME=self.store.path))
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def test_commands_that_go_on_in_the_background(self) -> None:
        for args in ({"WaitMsBeforeAsync": 200}, {"IsDaemon": True}):
            with self.subTest(args):
                write(self.p("notes.txt"), "mine\n")
                self.hook("sleep 1; rm notes.txt", **args)
                time.sleep(0.3)
                self.assertEqual(self.hook("sleep 1; rm notes.txt", "--after", **args), "")
                os.unlink(self.p("notes.txt"))
                self.age()
                # The next command's hook notices. Antigravity shows nothing before a command, so it's said after it.
                self.assertEqual(self.hook("npm test", n="2"), "")
                self.assertIn("deleted notes.txt", self.hook("npm test", "--after", n="2"))
                self.assertEqual(self.hook("npm test", n="3") + self.hook("npm test", "--after", n="3"), "", "said once")

    def test_a_slow_command_that_finished_is_reported_at_once(self) -> None:
        write(self.p("notes.txt"), "mine\n")
        self.hook("rm notes.txt", WaitMsBeforeAsync=100)
        os.unlink(self.p("notes.txt"))
        time.sleep(0.2)
        self.assertIn("deleted notes.txt", self.hook("rm notes.txt", "--after", WaitMsBeforeAsync=100))

    def test_the_output_is_never_replaced_without_saying_so(self) -> None:
        write(self.p("notes.txt"), "mine\n")
        self.hook("rm notes.txt")
        os.unlink(self.p("notes.txt"))
        said = json.loads(self.hook("rm notes.txt", "--after", result=None))["overwriteResult"]
        self.assertIn("deleted notes.txt", said)
        self.assertIn("output", said)


class TestNoFalseAlarms(Edges):
    def test_moves_builds_and_throwaway_worktrees(self) -> None:
        write(self.p("app.py"), "one foo\ntwo foo\nEDIT\nfour\n")
        self.assertEqual(self.run_it("git mv app.py main.py && perl -pi -e 's/four/bar/' main.py"), "")
        self.sh("printf '*.o\\nvendor/\\n.build/\\n' >> .git/info/exclude")
        for p in (("main.o",), ("vendor", "pkg.go"), (".build", "x")):
            write(self.p(*p))
        self.assertEqual(self.run_it("rm -f main.o && rm -rf vendor .build"), "")
        self.sh(f"mkdir -p {self.systmp}/t; cd {self.systmp}/t; git init -q r; cd r; git commit -q --allow-empty -m i; "
                "git worktree add -q ../wt; echo x > ../wt/x")
        self.assertEqual(self.run_it(f"rm -rf {self.systmp}/t"), "")

    def test_rewriting_a_file_inside_a_huge_ignored_folder(self) -> None:
        self.sh("echo data/ >> .git/info/exclude")
        for k in range(505):
            write(self.p("data", f"{k}.txt"), f"row {k}\n")
        os.utime(self.p("data", "0.txt"), (1, 1))
        self.assertEqual(self.run_it("echo completely_different > data/0.txt"), "")


class TestInstall(unittest.TestCase):
    def test_finds_antigravity_when_only_t3_code_has_it(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            os.makedirs(os.path.join(home, ".t3", "userdata", "providers", "antigravity", "x", "config"))
            r = subprocess.run([sys.executable, os.path.join(HERE, "install.py"), "--dry-run", "--home", home], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn(os.path.join("antigravity", "x", "config", "hooks.json"), r.stdout)


if __name__ == "__main__":
    unittest.main()
