"""Regression tests for Trash verification, storage limits, timeouts, submodules, and long-running commands."""

from __future__ import annotations

import os
import shutil
import time
import unittest
from unittest import mock

import compare
from adapters.common import TookTooLong
from tests import test_edges
from tests.test_edges import Edges
from tests.test_hook import write


class TestOneReport(Edges):
    def test_a_command_that_names_the_folder(self) -> None:
        for cmd, sub in (("python3 tool.py src", ""), ("python3 ../tool.py .", "src"), ("find src -name '*.tmp' -delete", "")):
            for deletes in ("rm src/a.py", "rm -rf src/deep", "git checkout src/b.py"):
                for order in ("ab", "ba"):
                    with self.subTest(cmd=cmd, deletes=deletes, order=order):
                        self.sh("mkdir -p src/deep; echo b > src/b.py; git add src/b.py; git commit -qm b 2>/dev/null || true")
                        for name in ("a.py", "deep/c.py", "b.py"):
                            write(self.p("src", name), f"my {name}\n")
                        keys = {"a": self.start(cmd, "a", self.p(sub) if sub else None), "b": self.start(deletes, "b")}
                        self.sh(deletes)
                        said = {k: self.finish(keys[k]) for k in order}
                        self.assertEqual((said["a"], bool(said["b"])), ("", True))

    def test_find_is_not_blamed_for_what_make_dropped(self) -> None:
        write(self.p("Makefile"), "nuke:\n\tgit stash clear\n")
        self.sh("git add Makefile; git commit -qm m; echo w >> app.py; git stash -q")
        a, b = self.start("find . -name '*.tmp' -delete", "a"), self.start("make nuke", "b")
        self.sh("make nuke")
        self.assertEqual(self.finish(a), "")
        self.assertIn("dropped stash", self.finish(b))


class TestTrash(Edges):
    def test_when_the_trash_got_there_too_late(self) -> None:
        trash = os.path.join(self.home, ".Trash")
        write(os.path.join(trash, "alpha.log"), "0123456789")
        for other in ("rm -f a.txt", "python3 zap.py"):
            for readable in (True, False):
                for order in ("ab", "ba"):
                    with self.subTest(other=other, readable=readable, order=order):
                        write(self.p("a.txt"), "9876543210")
                        keys = {"a": self.start(other, "a"), "b": self.start("trash a.txt", "b")}
                        os.unlink(self.p("a.txt"))
                        os.chmod(trash, 0o700 if readable else 0)
                        try:
                            said = "".join(self.finish(keys[k], failed=k == "b") for k in order)
                        finally:
                            os.chmod(trash, 0o700)
                        self.assertIn("a.txt", said)

    def test_when_it_worked(self) -> None:
        trash = os.path.join(self.home, ".Trash")
        for name in ("a.txt", "a 3.04.05 PM.txt", "a 2.txt"):
            for readable in (True, False):
                for order in ("ab", "ba"):
                    with self.subTest(name=name, readable=readable, order=order):
                        write(self.p("a.txt"), "mine\n")
                        os.makedirs(trash, exist_ok=True)
                        keys = {"a": self.start("npm test", "a"), "b": self.start("trash a.txt", "b")}
                        os.replace(self.p("a.txt"), os.path.join(trash, name))
                        os.chmod(trash, 0o700 if readable else 0)
                        try:
                            self.assertEqual("".join(self.finish(keys[k]) for k in order), "")
                        finally:
                            os.chmod(trash, 0o700)
                            shutil.rmtree(trash)

    def test_a_note_that_is_half_written_hides_no_others(self) -> None:
        write(self.p("a.txt"), "mine\n")
        a, b = self.start("npm test", "a"), self.start("mv a.txt ../out.txt", "b")
        self.sh("mv a.txt ../out.txt")
        self.assertEqual(self.finish(b), "")
        for name in ("0", "zz"):
            write(os.path.join(self.store.path, "put-away", name), '{"session": "c", "fi')
        self.assertEqual(self.finish(a), "")


class TestCost(Edges):
    def packs(self) -> int:
        return sum(f.endswith(".pack") for _, _, fs in os.walk(os.path.join(self.store.path, "git")) for f in fs)

    def test_small_edits_leave_no_pile_behind(self) -> None:
        write(self.p("src", "deep", "x.py"), "".join(f"line {k}\n" for k in range(30)))
        for k in range(12):
            self.assertEqual(self.run_it(f"perl -pi -e 's/line {k}$/changed {k}/' src/deep/x.py"), "")
        self.assertEqual(len(self.store.ids()), 12)
        self.assertLessEqual(self.packs(), 2)

    def test_dropping_small_commits_copies_old_history_once(self) -> None:
        self.sh("for i in 1 2 3; do head -c 300000 /dev/urandom > blob; git add blob; git commit -qm $i; done")
        for k in range(3):
            self.sh(f"echo {k} > small; git add small; git commit -qm small")
            self.assertIn("1 commit", self.run_it("git reset -q --hard HEAD~1"))
        size = sum(os.path.getsize(os.path.join(t, f)) for t, _, fs in os.walk(os.path.join(self.store.path, "git")) for f in fs)
        self.assertLess(size, 1200000)

    def test_the_size_limit_covers_everything(self) -> None:
        for day in ("20260101", "20260102"):
            real = time.strftime
            with mock.patch("vault.time.strftime", lambda f, *a: day if f == "%Y%m%d" else real(f, *a)):
                self.sh("head -c 900000 /dev/urandom > new.bin")
                self.assertIn("new.bin", self.run_it("rm new.bin"))
        for m in self.store.all():
            m["time"] -= 3 * 86400 + (86400 if any(s.get("odb", "").endswith("0101") for s in m["steps"]) else 0)
            self.store.write_meta(os.path.join(self.store.saves_dir, m["id"]), m)
        with mock.patch.dict(os.environ, {"RECOVERABLE_MAX_MB": "1"}):
            self.store.prune(force=True)
        self.assertEqual([s["odb"][-8:] for m in self.store.all() for s in m["steps"]], ["20260102"])


class TestTime(Edges):
    def test_running_out_of_time_on_an_older_save(self) -> None:
        for name in ("a", "b"):
            write(self.p(f"{name}.txt"), "mine\n")
            self.before(f"bash {name}.sh")
        self.age()
        with mock.patch.object(compare, "settle", side_effect=TookTooLong), self.assertRaises(TookTooLong):
            self.before("npm test")
        kept = [m for m in self.store.all() if m["loud"]]
        self.assertEqual(len(kept), 1, "held on to, so the next command doesn't run into the same wall")

    def test_ctrl_c_is_not_mistaken_for_a_loss(self) -> None:
        write(self.p("a.txt"), "mine\n")
        self.before("bash a.sh")
        with mock.patch.object(compare, "settle", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.finish(str(self.n))
        os.unlink(self.p("a.txt"))
        self.assertIn("a.txt", self.finish(str(self.n)), "still waiting to be compared")


class TestStillRunning(Edges):
    def test_undo_right_after_the_first_note(self) -> None:
        for args in (["id"], []):
            with self.subTest(args):
                self.sh("git switch -qC feat; echo f > f; git add f; git commit -qm f; git switch -q main")
                self.before("git branch -D feat &")
                self.sh("git branch -qD feat")
                note = self.finish(str(self.n))
                self.assertIn("branch feat", note)
                self.assertIn("feat", self.cli("list"))
                self.cli("undo", *[note.split("undo ")[1].split()[0] for _ in args])
                self.assertIn("feat", self.sh("git branch"))
                self.cli("clear")

    def test_looking_at_the_list_does_not_end_the_watch(self) -> None:
        write(self.p("f1.txt"), "one\n")
        write(self.p("f2.txt"), "two\n")
        self.before("(bash bg.sh) > /dev/null 2>&1 &")
        key = str(self.n)
        os.unlink(self.p("f1.txt"))
        self.assertIn("f1.txt", self.finish(key))
        self.age(time.time() - 5)
        self.assertIn("f1.txt", self.cli("list"))
        os.unlink(self.p("f2.txt"))
        self.age()
        self.assertIn("f2.txt", self.before("npm test").note)


class TestSubmodule(Edges):
    def test_a_deleted_submodule_comes_back_whole(self) -> None:
        self.sh("git init -q ../lib; cd ../lib; echo a > a; echo b > b; git add .; git commit -qm lib")
        self.sh("git -c protocol.file.allow=always submodule add -q ../lib sub; git commit -qm sub; echo edit > sub/a; echo new > sub/new")
        self.assertIn("sub", self.run_it("rm -rf sub"))
        self.undo()
        self.assertEqual(self.sh("cat sub/a sub/b sub/new; git -C sub status --porcelain; git status --porcelain"), "edit\nb\nnew\n M a\n?? new\n M sub\n")


class TestAntigravityFailure(Edges):
    def test_a_failed_trash_is_a_loss(self) -> None:
        write(self.p("a.txt"), "mine\n")
        hook = test_edges.TestAntigravity.hook
        os.makedirs(os.path.join(self.home, ".Trash"))
        os.chmod(os.path.join(self.home, ".Trash"), 0)
        hook(self, "trash a.txt")
        os.unlink(self.p("a.txt"))
        self.assertIn("a.txt", hook(self, "trash a.txt", "--after", result="Command exited with code 1.\n\nCommand output:\nno such file"))
        os.chmod(os.path.join(self.home, ".Trash"), 0o700)


if __name__ == "__main__":
    unittest.main()
