"""Regression tests for symlinks, commit persistence across GC, multi-agent overlap, and background commands."""

from __future__ import annotations

import os
import time
import unittest
from unittest import mock

import compare
import recoverable
import vault
from adapters.common import TookTooLong
from tests import test_edges
from tests.test_edges import FORGET, Edges
from tests.test_hook import text, write


class TestLinks(Edges):
    def test_whole_folders_that_became_links(self) -> None:
        self.sh("echo data/ >> .git/info/exclude; mkdir ../sib; echo team > ../sib/0.txt; mkdir -p ../plain/deep")
        for k in range(510):
            write(self.p("data", str(k % 3), f"{k}.txt"), str(k))
        write(self.p("data", "0.txt"), "mine\n")
        plain = os.path.join(self.home, "plain")
        write(os.path.join(plain, "0.txt"), "mine\n")
        write(os.path.join(plain, "deep", "b.txt"), "b\n")
        for top, cwd in ((self.p("data"), self.repo), (plain, self.home)):
            with self.subTest(top):
                n = sum(len(f) for _, _, f in os.walk(top))
                name = os.path.basename(top)
                self.assertIn("deleted", self.run_it(f"rm -rf {name} && ln -s {self.home}/sib {name}", cwd))
                self.undo()
                self.assertFalse(os.path.islink(top))
                self.assertEqual((sum(len(f) for _, _, f in os.walk(top)), text(os.path.join(top, "0.txt"))), (n, "mine\n"))
                self.assertEqual(self.sh("cat ../sib/*"), "team\n")

    def test_a_command_run_from_a_path_with_a_link_in_it(self) -> None:
        self.sh("ln -s $PWD ../way", self.home)
        way = os.path.join(os.path.dirname(self.home), "way")
        write(os.path.join(self.home, "plain", "conf", "a.txt"), "mine\n")
        write(os.path.join(self.home, "sib", "a.txt"), "team\n")
        cmd = "rm conf/a.txt; rmdir conf; ln -s ../sib conf"
        self.assertIn("a.txt", self.run_it(cmd, os.path.join(way, "plain")))
        self.undo()
        self.assertEqual(self.sh("cat plain/conf/a.txt sib/a.txt", self.home), "mine\nteam\n")


class TestCommitsLast(Edges):
    def two_commits(self) -> None:
        self.sh("for k in A B; do echo $k > $k; git add $k; git commit -qm $k; done")

    def test_after_the_commit_below_is_rewritten(self) -> None:
        self.two_commits()
        self.assertIn("1 commit", self.run_it("git reset -q --hard HEAD~1"))
        save = self.store.all()[0]
        self.assertEqual(self.run_it("git commit -q --amend -m again"), "")
        self.sh(FORGET)
        done = vault.undo(self.store, save)
        self.assertIn("The old commit is safe", " ".join(done.problems))
        self.assertEqual(self.sh(f"git log --format=%s {save['steps'][-1]['sha']}").split(), ["B", "A", "init"])

    @mock.patch.object(vault, "LOCAL_HISTORY", 0)
    def test_across_days(self) -> None:
        self.two_commits()
        self.run_it("git reset -q --hard HEAD~1")
        first = self.store.all()[0]
        real = time.strftime
        with mock.patch("vault.time.strftime", lambda f, *a: "20990101" if f == "%Y%m%d" else real(f, *a)):
            self.assertIn("1 commit", self.run_it("git reset -q --hard HEAD~1"))
            second = next(m for m in self.store.all() if m["id"] != first["id"])
        self.sh(FORGET)
        done = vault.undo(self.store, first)  # on its own: the branch has moved again, but the commit must be whole
        self.assertIn("The old commit is safe", " ".join(done.problems))
        self.assertEqual(self.sh(f"git log --format=%s {first['steps'][-1]['sha']}").split(), ["B", "A", "init"])
        self.undo(second)

    def test_saves_hold_what_git_only_has_for_now(self) -> None:
        for setup, cmd, name, want in (
                ("echo from-a-stash > app.py; git stash -q; git stash pop -q", "git reset -q --hard", "app.py", "from-a-stash\n"),
                ("mkdir -p d/e; echo deep > d/e/f; git add d; git commit -qm d; git reset -q --mixed HEAD~1", "rm -rf d", "d/e/f", "deep\n"),
                ("echo staged-once > s.txt; git add s.txt; git reset -q", "rm s.txt", "s.txt", "staged-once\n")):
            for clean in ("", f"; {FORGET}"):
                with self.subTest(cmd=cmd + clean):
                    self.sh(setup)
                    note = self.run_it(cmd + clean)
                    self.assertIn(name.split("/")[0], note)
                    self.sh(FORGET)
                    self.undo()
                    self.assertEqual(text(self.p(*name.split("/"))), want)
                    self.sh("git checkout -q .; git clean -fdq")

    def test_a_partial_clone_that_is_offline(self) -> None:
        self.sh("git config uploadpack.allowFilter true; mkdir big; echo 1 > big/a.txt; git add .; git commit -qm big; git switch -qc feat; "
                "echo f > f; git add f; git commit -qm f; git switch -q main")
        self.sh(f"git clone -q --no-checkout --filter=blob:none file://{self.repo} ../part; cd ../part; git sparse-checkout set --no-cone app.py; "
                "git checkout -q main; git switch -q --orphan other; git commit -q --allow-empty -m other; git remote remove origin")
        part = os.path.join(self.home, "part")
        self.assertIn("branch main", self.run_it("git branch -D main", part))
        self.undo()
        self.assertIn("main", self.sh("git branch", part))

    def test_with_the_secret_opt_out(self) -> None:
        self.sh("git init -q --bare -b main ../hub.git; git remote add origin ../hub.git; git push -qu origin main; git clone -q ../hub.git ../ana; "
                "cd ../ana; echo TOP_SECRET=9 > .env; git add -f .env; git commit -qm env; git push -q")
        self.sh("echo mine > m; git add m; git commit -qm mine")
        with mock.patch.dict(os.environ, {"RECOVERABLE_SKIP_SECRETS": "1"}):
            dec = self.before("git push --force origin main")
            self.assertIn("RECOVERABLE_SKIP_SECRETS", dec.note)
            held = self.sh(f"for p in $(find {self.store.path} -name '*.idx'); do git show-index < $p; done; find {self.store.path}/git -type f")
            secret = self.sh("printf 'TOP_SECRET=9\\n' | git hash-object --stdin").strip()
            self.assertNotIn(secret[2:], held)
            recoverable.after(str(self.n), home=self.home, store=self.store)
            self.sh("echo S=1 > .env; echo code > code.py; git add -f .env code.py; git commit -qm both")
            self.assertIn("1 commit", self.run_it("git reset -q --hard HEAD~1"))
            self.sh(FORGET)
            done = vault.undo(self.store, self.store.all()[0])
            self.assertIn("RECOVERABLE_SKIP_SECRETS", " ".join(done.problems))


class TestNeverBothQuiet(Edges):
    def test_a_delete_is_no_cover_for_dropped_commits(self) -> None:
        write(self.p("Makefile"), "nuke:\n\tgit stash clear\n\tgit branch -D feat\n")
        write(self.p("scratch.txt"))
        self.sh("git add Makefile; git commit -qm m; echo w >> app.py; git stash -q; git switch -qc feat; echo f > f; git add f; git commit -qm f; "
                "git switch -q main")
        a, b = self.start("make nuke", "a"), self.start("rm scratch.txt", "b")
        self.sh("make nuke; rm scratch.txt")
        said = [self.finish(a), self.finish(b)]
        self.assertEqual([("feat" in s, "stash" in s, "scratch.txt" in s) for s in said], [(True, True, False), (False, False, True)])

    def test_the_trash_is_no_cover_for_a_delete(self) -> None:
        write(self.p("a.txt"), "mine\n")
        a, b = self.start("python3 x.py", "a"), self.start("trash a.txt", "b")
        os.unlink(self.p("a.txt"))
        self.assertIn("a.txt", self.finish(a) + self.finish(b))

    def test_two_agents_removing_the_same_file(self) -> None:
        bin_ = os.path.join(self.home, ".Trash")
        for readable, trashed in ((True, True), (True, False), (False, False)):
            for order in ("ab", "ba"):
                with self.subTest(readable=readable, trashed=trashed, order=order):
                    write(self.p("a.txt"), "mine\n")
                    os.makedirs(bin_, exist_ok=True)
                    keys = {"a": self.start("rm -f a.txt", "a"), "b": self.start("trash a.txt", "b")}
                    os.replace(self.p("a.txt"), os.path.join(bin_, "a.txt")) if trashed else os.unlink(self.p("a.txt"))
                    os.chmod(bin_, 0o700 if readable else 0)
                    said = "".join(self.finish(keys[k]) for k in order)
                    os.chmod(bin_, 0o700)
                    self.sh("rm -f .Trash/a.txt", self.home)
                    if not trashed:
                        self.assertIn("a.txt", said, "it's gone, so someone has to say so")
                    else:
                        self.assertEqual(said, "", "it's in the Trash, plain to see")

    def test_what_another_agent_put_away_is_not_lost(self) -> None:
        for name in ("a.txt", ".env"):
            for cmd, to in ((f"trash {name}", os.path.join(".Trash", name)), (f"mv {name} ../kept", "kept")):
                with self.subTest(name=name, cmd=cmd):
                    write(self.p(name), "mine\n")
                    a, b = self.start("npm test", "a"), self.start(cmd, "b")
                    os.makedirs(os.path.join(self.home, ".Trash"), exist_ok=True)
                    os.replace(self.p(name), os.path.join(self.home, to))
                    self.assertEqual((self.finish(b), self.finish(a)), ("", ""))
        write(self.p("a.txt"), "mine\n")
        self.assertIn("deleted a.txt", self.run_it("rm a.txt"), "an earlier trip to the Trash excuses nothing later")

    def test_a_similar_file_next_door_is_not_where_it_went(self) -> None:
        for name in ("a", "b"):
            write(self.p(name, "conf.py"), "".join(f"line {k}\n" for k in range(30)) + f"only in {name}\n")
        write(self.p("tool.py"), "import os; os.remove('a/conf.py')\n")
        self.assertIn("a/conf.py", self.run_it("python3 tool.py a b"))

    def test_programs_that_can_run_git(self) -> None:
        for cmd in ("find . -maxdepth 0 -exec git stash clear \\;", "perl -e 'system(\"git stash clear\")'", "G=git; $G stash clear",
                    "$(echo git) stash clear", "echo x | xargs -I{} git stash clear"):
            with self.subTest(cmd):
                self.sh("echo w >> app.py; git stash -q")
                self.assertIn("dropped stash", self.run_it(cmd))


class TestBackground(Edges):
    def test_background_jobs_and_missing_after_hooks_are_caught_later(self) -> None:
        write(self.p("notes.txt"), "mine\n")
        self.before("rm notes.txt")
        os.unlink(self.p("notes.txt"))
        self.age()
        self.assertIn("deleted notes.txt", self.before("npm test").note)

    def test_a_finished_antigravity_command_is_not_blamed_for_what_comes_later(self) -> None:
        # What Antigravity really sends: the hook runs when the command ends, however long that took.
        hook = test_edges.TestAntigravity.hook
        write(self.p("f1.txt"), "one\n")
        hook(self, "npm test", WaitMsBeforeAsync=100)
        time.sleep(0.2)
        done = "Duration: 8s\nCommand exited with code 0.\n\nCommand output:\nok\r\n"
        self.assertEqual(hook(self, "npm test", "--after", WaitMsBeforeAsync=100, result=done), "")
        self.assertEqual(self.store.ids(), [])
        os.unlink(self.p("f1.txt"))
        self.age()
        self.assertEqual(hook(self, "npm run x", n="2") + hook(self, "npm run x", "--after", n="2", result=done), "")

    def test_losses_before_and_after_it_went_to_the_background(self) -> None:
        write(self.p("f1.txt"), "one\n")
        write(self.p("f2.txt"), "two\n")
        self.before("bash job.sh")
        key = str(self.n)
        os.unlink(self.p("f1.txt"))
        first = recoverable.after(key, home=self.home, store=self.store, running=True)
        self.assertIn("deleted f1.txt", first)
        os.unlink(self.p("f2.txt"))
        self.age()
        later = self.before("npm test").note
        self.assertIn("deleted f2.txt", later)
        self.assertNotIn("f1.txt", later)
        self.undo(self.store.find(first.split("undo ")[1].split()[0]))
        self.assertEqual((text(self.p("f1.txt")), text(self.p("f2.txt"))), ("one\n", "two\n"))


class TestSmall(Edges):
    def test_undo_by_id_says_what_changed_since(self) -> None:
        write(self.p("f.txt"), "old\n")
        sid = self.run_it("rm f.txt").split("undo ")[1].split()[0]
        write(self.p("f.txt"), "new\n")
        out = self.cli("undo", sid)
        self.assertIn("changed since", out)
        self.assertIn("f.txt", out)
        self.assertEqual(text(self.p("f.txt")), "new\n")

    def test_a_command_that_changes_nothing_costs_no_second_look(self) -> None:
        for setup in ("true", "echo staged >> app.py; git add app.py"):
            self.sh(setup)
            self.before("python3 run.py")
            with mock.patch.object(compare, "RepoState", side_effect=AssertionError("read the whole repository again")):
                self.assertEqual(recoverable.after(str(self.n), home=self.home, store=self.store), "")

    def test_running_out_of_time_afterwards_keeps_everything(self) -> None:
        write(self.p("f.txt"), "old\n")
        self.before("bash x.sh")
        os.unlink(self.p("f.txt"))
        with mock.patch.object(compare, "settle", side_effect=TookTooLong):
            said = recoverable.after(str(self.n), home=self.home, store=self.store)
        self.assertIn("everything from before it was kept", said)
        self.undo()
        self.assertEqual(text(self.p("f.txt")), "old\n")


if __name__ == "__main__":
    unittest.main()
