"""Regression tests for saving, comparing, undoing, and CLI edge cases."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import time
import unittest
from unittest import mock

import compare
import gitstate
import recoverable
import vault
from recoverable import PASS
from tests.test_edges import FORGET, HERE, Edges
from tests.test_hook import ENV, new_repo, text, write

BIG = gitstate.TREE_FILE_BYTES + 1000


class CoreTest(Edges):
    def age(self, seconds: float) -> None:
        """Make every waiting save look like it was made that long ago."""
        folder = os.path.join(self.store.path, "pending")
        for f in os.listdir(folder):
            os.utime(os.path.join(folder, f), (time.time() - seconds,) * 2)
        for m in self.store.all():
            if m.get("pending"):
                m["time"] -= seconds
                self.rewrite(m)

    def rewrite(self, m: dict) -> None:
        self.store.write_meta(os.path.join(self.store.saves_dir, m["id"]), m)

    def run_cli(self, *args: str, cwd: str | None = None, **env: str) -> tuple[int, str]:
        r = subprocess.run([sys.executable, os.path.join(HERE, "recoverable.py"), *args], cwd=cwd or self.repo, text=True,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           env=dict(ENV, HOME=self.home, RECOVERABLE_HOME=self.store.path, **env))
        return r.returncode, r.stdout

    def write_big(self, name: str, *changed: int) -> None:
        with open(self.p(name), "w") as f:
            f.writelines(f"{k},{'changed' if k in changed else 'row'},0123456789\n" for k in range(BIG // 18))


class TestBigFiles(CoreTest):
    def test_lines_taken_out_of_a_big_text_file_leave_a_copy(self) -> None:
        lines = [f"{k},some,row\n" for k in range(200000)]
        write(self.p("big.csv"), "".join(lines))
        self.assertGreater(os.path.getsize(self.p("big.csv")), compare.TOKEN_LIMIT)
        self.assertEqual(self.run_it("sed '2,200d' big.csv > ../t; cat ../t > big.csv; rm ../t"), "")
        self.assertEqual([m["loud"] for m in self.store.all()], [False], "kept, though not announced")
        self.undo()
        self.assertEqual(text(self.p("big.csv")), "".join(lines))
        self.sh("rm big.csv")
        old = "".join(lines).encode()
        self.assertTrue(compare.text_kept(old, old.replace(b"\n7,some", b"\nnew\n7,some", 1)), "only added to")
        self.assertFalse(compare.text_kept(old, old.replace(b"\n7,some", b"\n7,SOME", 1)), "one row changed")

    def test_repeated_rows_taken_out_of_a_big_text_file(self) -> None:
        row, end = "0,same,row,every,time\n", "the end\n"
        write(self.p("big.csv"), "a\n" + row * 200000 + end)
        self.assertGreater(os.path.getsize(self.p("big.csv")), compare.TOKEN_LIMIT)
        self.assertEqual(self.run_it("sort -u big.csv > ../t; cat ../t > big.csv; rm ../t"), "")
        self.assertEqual([m["loud"] for m in self.store.all()], [False], "kept, though not announced")
        self.undo()
        self.assertEqual(text(self.p("big.csv")), "a\n" + row * 200000 + end)

    def test_edits_to_big_tracked_files_thrown_away(self) -> None:
        self.write_big("big.csv")
        self.sh("head -c 11000000 /dev/zero > big.bin; git add .; git commit -qm big")
        for cmd in ("git checkout .", "git reset -q --hard"):
            with self.subTest(cmd):
                self.write_big("big.csv", 5, 70000)
                self.sh("printf x >> big.bin")
                note = self.run_it(cmd)
                self.assertIn("threw away uncommitted edits to big.bin, big.csv", note)
                self.undo()
                self.assertEqual(text(self.p("big.csv")).count("changed"), 2)
                self.assertEqual(os.path.getsize(self.p("big.bin")), 11000001)
                self.sh("git checkout -q .")
        self.write_big("big.csv", 5)
        self.assertEqual(self.run_it("git commit -qam five"), "")
        self.write_big("big.csv", 5, 6)
        self.assertEqual(self.run_it("git stash -q && git stash pop -q"), "")
        self.assertEqual(self.run_it("echo more >> big.csv && git commit -qam more"), "", "edited further and committed")

    def test_files_that_could_not_be_copied(self) -> None:
        with mock.patch.object(gitstate, "TREE_BYTES", 10):
            for cmd, said in (("mv data dataset", ""), ("mv data/b.bin b.bin", ""), ("bash zap.sh", "deleted data/b.bin"),
                              ("rm -rf nothing; bash swap.sh", "deleted data/b.bin"),
                              # a file of the same size went into the stash, but it isn't the one that was there
                              ("printf 87654321 > data/b.bin; echo >> data/b.bin; git stash -q -u", "data/b.bin")):
                with self.subTest(cmd):
                    write(self.p("data", "a.bin"), "1234567\n")
                    write(self.p("data", "b.bin"), "12345678\n")
                    write(self.p("zap.sh"), "rm data/b.bin\n")
                    write(self.p("swap.sh"), "rm data/b.bin; echo 87654321 > b.bin\n")
                    self.before(cmd)
                    key = str(self.n)
                    self.assertIn(self.p("data", "b.bin"), self.store.all()[0]["uncopied"])
                    self.sh(cmd)
                    note = self.finish(key)
                    if said:
                        self.assertIn(said, note)
                        self.assertIn("There was no copy", note)
                    else:
                        self.assertEqual(note, "")
                    self.sh("git stash clear; git clean -fdq")

    def test_every_file_without_a_copy_is_counted(self) -> None:
        write(self.p("a.txt"))
        self.before("bash x.sh")
        lost = compare.Losses()
        lost.uncopied = [self.p(f"f{k}") for k in range(10)]
        with mock.patch.object(compare, "settle", return_value=(None, lost)):
            self.assertIn("deleted f0, f1, f2 and 7 more. There was no copy", self.finish(str(self.n)))


class TestStash(CoreTest):
    def test_a_pop_does_not_hide_a_stash_that_was_dropped(self) -> None:
        self.sh("echo 1 > other.txt; git add .; git commit -qm other")
        for dirty, cmd in (("echo 'something else' > app.py", "git stash pop -q || git stash drop -q"), ("true", "git stash pop -q && git reset -q --hard"),
                           ("echo dirty >> other.txt; echo n > new.txt", "git stash pop -q && git reset -q --hard"),
                           ("true", "git stash pop -q && git checkout -q -- .")):
            with self.subTest(dirty=dirty, cmd=cmd):
                self.sh("echo 'stashed work' >> app.py; git stash -q; " + dirty)
                self.assertIn("dropped stash", self.run_it(cmd))
                self.undo()
                self.assertIn("stashed work", self.sh("git stash show -p"))
                self.sh("git stash drop -q; git checkout -q .; git clean -fdq")

    def test_a_pop_that_went_on_changing_is_quiet(self) -> None:
        body = "".join(f"line {k}\n" for k in range(30))
        write(self.p("a.py"), body)
        self.sh("git add .; git commit -qm a")
        for between, cmd in (("sed -i.bak 's/line 2$/two/' a.py; rm a.py.bak; git commit -qam two", "git stash pop -q"),
                             ("true", "git stash pop -q && perl -pi -e 's/^/  /' a.py"),
                             ("sed -i.bak 's/line 3$/three/' a.py; rm a.py.bak; git commit -qam 3", "git stash pop -q && git commit -qam popped && echo x > a.py")):
            with self.subTest(cmd=cmd, between=between):
                self.sh("sed -i.bak 's/line 25$/the stashed line/' a.py; rm a.py.bak; echo new > new.txt; git stash -q -u; " + between)
                self.assertNotIn("stash", self.run_it(cmd))
                self.assertEqual(self.sh("git stash list"), "")
                self.sh("git add -A; git commit -qm next; git show HEAD~1:a.py > /dev/null")
                write(self.p("a.py"), body)
                self.sh("git add -A; git commit -qm back || true")


    def test_a_stash_with_work_that_was_only_staged(self) -> None:
        self.sh("echo 'only staged' > app.py; git add app.py; git show HEAD:app.py > app.py; echo more > new.txt; git add new.txt; git stash -q")
        self.assertNotIn("only staged", self.sh("git show stash@{0}:app.py"))
        self.sh("git stash pop -q; git add new.txt; git commit -qm new; echo 'only staged' > app.py; git add app.py; git show HEAD:app.py > app.py; "
                "git stash -q")
        self.assertIn("dropped stash", self.run_it("git stash drop -q"))
        self.sh(FORGET)
        self.undo()
        self.assertEqual(self.sh("git show stash@{0}^2:app.py"), "only staged\n")

    def test_a_stash_is_compared_with_other_worktrees_once(self) -> None:
        for k in range(70):
            write(self.p("s", f"{k}.txt"), f"stashed {k}\n")
        self.sh("git add .; git stash -q")
        with mock.patch.object(compare.Repo, "in_worktrees", autospec=True, side_effect=compare.Repo.in_worktrees) as look:
            self.assertIn("dropped stash", self.run_it("git stash drop -q"))
        self.assertEqual(look.call_count, 1)

    def test_a_pop_in_a_script_with_a_big_file_and_a_secret(self) -> None:
        self.sh("head -c 11000000 /dev/zero > big.bin; echo K=1 > server.key; git stash -q -u")
        write(os.path.join(self.home, "pop.sh"), "git stash pop -q")
        self.assertEqual(self.run_it("bash ../pop.sh"), "")
        self.assertTrue(os.path.exists(self.p("big.bin")))


class TestUntrackedFolders(CoreTest):
    def test_vendor_and_the_like_in_a_new_folder(self) -> None:
        mine = [("vendor", "own.js"), ("coverage", "n.md"), ("Pods", "p.m"), ("dist", "d.js"), ("build", "b.js")]
        for parts in (*mine, ("main.js",), ("node_modules", "x.js"), (".venv", "y.py")):
            write(self.p("app", *parts), "mine\n")
        self.sh("printf 'node_modules/\\n*.log\\n' > .gitignore; git commit -qam ignore")
        write(self.p("clean.sh"), "rm -rf app/*\n")
        self.assertEqual(self.before("bash clean.sh").action, PASS)
        raw = self.store.all()[0]["steps"][0]["raw"]
        self.assertEqual({p for p in raw if p.startswith("app/")}, {"/".join(["app", *p]) for p in (*mine, ("main.js",))})
        self.sh("bash clean.sh")
        self.assertIn("more", self.finish(str(self.n)))
        self.undo()
        for parts in mine:
            self.assertEqual(text(self.p("app", *parts)), "mine\n")

    def test_too_much_of_it_to_copy_is_not_silent(self) -> None:
        write(self.p("app", "vendor", "own.js"), "a lot\n")
        with mock.patch.object(gitstate, "TREE_BYTES", 1):
            self.assertIn("deleted app/vendor/own.js. There was no copy", self.run_it("python3 -c 'import os; os.remove(\"app/vendor/own.js\")'"))

    def test_build_output_stays_out_of_light_mode_too(self) -> None:
        write(self.p("node_modules", "tls", "server.key"), "test key\n")
        with mock.patch.object(self.store, "note_age", return_value=5.0):
            self.before("npm install")
            self.assertEqual(self.stored("test key"), "")
            self.sh("rm -rf node_modules")
            self.assertEqual(self.finish(str(self.n)), "")


class TestStillGoing(CoreTest):
    def test_a_long_command_keeps_its_save(self) -> None:
        for look in (lambda: self.before("make x", session="b"), lambda: self.cli("list"), lambda: self.cli("undo")):
            write(self.p("notes.txt"), "mine\n")
            key = self.start("bash job.sh", "a")
            self.age(70)
            look()
            os.unlink(self.p("notes.txt"))
            self.assertIn("deleted notes.txt", self.finish(key))
            self.undo()
            self.cli("clear")

    def test_it_is_told_once_and_ends_after_an_hour(self) -> None:
        write(self.p("a.txt"), "a\n")
        write(self.p("b.txt"), "b\n")
        self.start("bash job.sh", "a")
        os.unlink(self.p("a.txt"))
        self.age(70)
        self.assertIn("a.txt", self.before("make x", session="b").note)
        self.age(70)
        self.assertEqual(self.before("make x", session="b").note, "")
        os.unlink(self.p("b.txt"))
        self.age(recoverable.STALE_EXPIRE)
        self.before("make x", session="c")
        job = next(m for m in self.store.all() if m["label"].startswith("bash"))
        self.assertFalse(job["pending"])
        self.assertEqual(sorted(vault.touched_paths(job)), [self.p("a.txt"), self.p("b.txt")])

    def test_a_denied_command_is_not_blamed_for_the_next_one(self) -> None:
        write(self.p("notes.txt"), "mine\n")
        self.start("bash denied.sh", "a")
        self.age(30)
        key = self.start("rm notes.txt", "a")
        os.unlink(self.p("notes.txt"))
        self.assertIn("notes.txt", self.finish(key))
        self.age(70)
        self.assertEqual(self.before("make x", session="a").note, "")

    def test_a_command_nobody_allowed_does_not_cover_for_another(self) -> None:
        for denied in ("rm notes.txt", "trash notes.txt", "git clean -fdq"):
            with self.subTest(denied):
                write(self.p("notes.txt"), "mine\n")
                write(self.p("zap.py"), "import os; os.remove('notes' + '.txt')")
                bin_ = os.path.join(self.home, ".Trash")
                os.makedirs(bin_, exist_ok=True)
                os.chmod(bin_, 0)
                try:
                    self.start(denied, "a")
                    self.age(70)
                    key = self.start("python3 zap.py", "b")
                    os.unlink(self.p("notes.txt"))
                    self.assertIn("deleted notes.txt", self.finish(key))
                    self.age(70)
                    self.assertEqual(self.before("make x", session="c").note, "", "and nobody says it twice")
                finally:
                    os.chmod(bin_, 0o700)
                self.cli("clear")

    def test_a_trash_nobody_allowed_reports_what_was_left_to_it(self) -> None:
        write(self.p("notes.txt"), "mine\n")
        bin_ = os.path.join(self.home, ".Trash")
        os.makedirs(bin_, exist_ok=True)
        os.chmod(bin_, 0)
        try:
            self.start("trash notes.txt", "a")
            key = self.start("python3 zap.py", "b")
            self.age(5)
            os.unlink(self.p("notes.txt"))
            said = self.finish(key)
            self.age(70)
            said += self.before("make x", session="c").note
            self.assertEqual(said.count("deleted notes.txt"), 1, said)
            self.age(recoverable.STALE_EXPIRE)
            self.before("make x", session="c")
        finally:
            os.chmod(bin_, 0o700)
        kept = [m for m in self.store.all() if not m.get("pending")]
        self.assertEqual(len(kept), 1)
        self.undo(kept[0])
        self.assertEqual(text(self.p("notes.txt")), "mine\n")

    def test_a_slow_trash_that_did_run_is_quiet(self) -> None:
        write(self.p("notes.txt"), "mine\n")
        bin_ = os.path.join(self.home, ".Trash")
        os.makedirs(bin_, exist_ok=True)
        key = self.start("trash notes.txt", "a")
        self.age(70)
        self.assertEqual(self.before("make x", session="b").note, "")
        os.replace(self.p("notes.txt"), os.path.join(bin_, "notes 3.04.05 PM.txt"))
        os.chmod(bin_, 0)
        try:
            self.assertEqual(self.finish(key), "")
        finally:
            os.chmod(bin_, 0o700)

    def test_a_command_nobody_allowed_does_not_cover_for_dropped_commits(self) -> None:
        self.sh("echo w > w.txt; git add .; git commit -qm w")
        self.start("git reset --hard HEAD~1", "a")
        self.age(70)
        key = self.start("bash drop.sh", "b")
        self.sh("git reset -q --hard HEAD~1")
        self.assertIn("1 commit", self.finish(key))

    def test_one_that_is_known_to_run_still_takes_the_blame(self) -> None:
        write(self.p("notes.txt"), "mine\n")
        slow = self.start("rm notes.txt &", "a")
        self.age(70)
        key = self.start("python3 zap.py", "b")
        os.unlink(self.p("notes.txt"))
        self.assertEqual(self.finish(key), "")
        self.assertIn("deleted notes.txt", self.finish(slow))

    def test_its_own_hook_comes_while_another_looks(self) -> None:
        real = compare.settle
        for deleted in (True, False):
            with self.subTest(deleted=deleted):
                write(self.p("notes.txt"), "mine\n")
                key, said = self.start("bash job.sh", "a"), []
                self.age(70)
                if deleted:
                    os.unlink(self.p("notes.txt"))

                def settle(store: vault.Store, meta: dict, *, peek: bool = False) -> tuple:
                    if peek:
                        said.append(self.finish(key))
                    return real(store, meta, peek=peek)
                with mock.patch.object(compare, "settle", settle):
                    note = self.before("make x", session="b").note
                self.assertEqual((note, len(said), "deleted notes.txt" in said[0]), ("", 1, deleted))
                waiting = [m["label"] for m in self.store.all() if m.get("pending")]
                self.assertEqual((waiting, len(os.listdir(os.path.join(self.store.path, "pending")))), (["make"], 1))
                if deleted:
                    self.undo(next(m for m in self.store.all() if not m.get("pending")))
                    self.assertEqual(text(self.p("notes.txt")), "mine\n")
                self.cli("clear")

    def test_one_look_a_minute(self) -> None:
        write(self.p("notes.txt"), "mine\n")
        self.start("bash job.sh", "a")
        self.age(70)
        with mock.patch.object(compare, "settle", side_effect=compare.settle) as settle:
            for _ in range(3):
                self.before("make x", session="b")
            self.assertEqual(settle.call_count, 1)


class TestHistory(CoreTest):
    def test_a_checkout_of_many_committed_files(self) -> None:
        for v in ("one", "two"):
            for k in range(230):
                write(self.p("src", f"f{k}.txt"), f"{v} {k}\n")
            self.sh(f"git add .; git commit -qm {v}")
        self.sh("git checkout -q HEAD~1 -- src")
        self.assertEqual(self.run_it("git checkout -q HEAD -- src"), "")

    def test_many_files_with_line_ending_rules(self) -> None:
        write(self.p(".gitattributes"), "*.txt text eol=crlf\n")
        for v in ("one", "two"):
            for k in range(110):
                write(self.p("src", f"f{k}.txt"), f"{v} {k}\r\n")
            self.sh(f"git add . 2>/dev/null; git commit -qm {v}")
        self.sh("git checkout -q HEAD~1 -- src")
        self.assertEqual(self.run_it("git checkout -q HEAD -- src"), "")

    def test_moving_a_whole_repository(self) -> None:
        for cmd in ("mv proj proj2", "mkdir -p work && mv proj2 work/"):
            write(os.path.join(self.home, cmd.split()[-2], "notes.txt"), "mine\n")
            self.assertEqual(self.run_it(cmd, self.home), "")

    def test_signatures_shown_in_the_log(self) -> None:
        with mock.patch("gitstate.subprocess.run") as run:
            gitstate.run_git(self.repo, ["reflog"])
        self.assertIn("log.showSignature=false", run.call_args[0][0])

    def test_amending_then_switching_to_the_same_branch(self) -> None:
        self.sh("echo 'a first try' > w.txt; git add .; git commit -qm w; echo 'nothing alike' > w.txt")
        self.assertEqual(self.run_it("git commit -qa --amend -m w2 && git switch -q main"), "")
        self.assertIn("1 commit", self.run_it("git switch -q main && git reset -q --hard HEAD~1"))


class TestCleanedUp(CoreTest):
    def test_typed_clean_ups_are_held_first(self) -> None:
        for setup, drop, said, there in (
                ("echo w > w.txt; git add .; git commit -qm w", "git reset -q --hard HEAD~1", "1 commit on main", "git show main:w.txt"),
                ("git switch -qc f; echo w > w.txt; git add .; git commit -qm w; git switch -q main", "git branch -qD f", "branch f", "git show f:w.txt")):
            with self.subTest(drop):
                self.sh(setup)
                self.assertIn(said, self.run_it(f"{drop}; {FORGET}"))
                self.undo()
                self.assertEqual(self.sh(there), "w\n")
                self.sh("git switch -q main; git branch -qD f 2>/dev/null || git reset -q --hard HEAD~1")

    def test_too_much_history_to_hold(self) -> None:
        self.sh("echo w > w.txt; git add .; git commit -qm w")
        with mock.patch.object(vault, "MAX_COPY_BYTES", 1):
            self.assertIn("There was no copy", self.run_it("git reset -q --hard HEAD~1; " + FORGET))

    def test_clean_ups_in_a_script_are_at_least_reported(self) -> None:
        write(os.path.join(self.home, "gc.sh"), "$1; $2; " + FORGET)
        for setup, drop, said in (("echo w > w.txt; git add .; git commit -qm w", "git reset -q --hard HEAD~1", "dropped some commits on main"),
                                  ("git switch -qc f; echo v > v.txt; git add .; git commit -qm v; git switch -q main", "git branch -qD f", "branch f"),
                                  ("echo s >> app.py; git stash -q", "git stash clear", "dropped stash")):
            with self.subTest(drop):
                self.sh(setup)
                note = self.run_it(f"bash ../gc.sh '{drop}'")
                self.assertIn(said, note)
                self.assertIn("There was no copy", note)
                self.assertNotIn("undo ", note)

    def test_staged_work_cleaned_up_in_a_script(self) -> None:
        write(os.path.join(self.home, "gc.sh"), "rm -f twin.txt; git reset -q; " + FORGET)
        self.sh("echo b > b.txt; git add .; git commit -qm b; echo 'staged b' > twin.txt")
        self.before("make x")  # stores a copy of what's about to be staged as b.txt
        self.sh("echo 'staged app' > app.py; cp twin.txt b.txt; git add app.py b.txt; git show HEAD:app.py > app.py; echo b > b.txt")
        note = self.run_it("bash ../gc.sh")
        self.assertIn("threw away staged edits to b.txt", note)
        self.assertRegex(note, "app.py. There was no copy")
        self.undo()
        self.assertEqual(self.sh("git show :b.txt"), "staged b\n")

    def test_a_cleared_log_alone_is_no_reason_to_stay_quiet(self) -> None:
        self.sh("echo w > w.txt; git add .; git commit -qm w")
        write(os.path.join(self.home, "x.sh"), "git reset -q --hard HEAD~1; git reflog expire --expire=now --all")
        self.assertIn("1 commit on main", self.run_it("bash ../x.sh"))
        self.undo()
        self.assertEqual(text(self.p("w.txt")), "w\n")

    def test_secret_and_big_file_before_a_clean_up(self) -> None:
        write(self.p(".env"), "K=1\n")
        self.sh("head -c 11000000 /dev/zero > big.bin; echo s >> app.py; git stash -q")
        self.assertIn("dropped stash", self.run_it("git stash clear; " + FORGET))
        self.undo()
        self.assertIn("+s", self.sh("git stash show -p"))

    def test_an_unrelated_branch_with_nothing_in_its_last_commit(self) -> None:
        for last in ("git commit -q --allow-empty -m trigger", "git rm -q other.html; git commit -qm bye"):
            with self.subTest(last):
                self.sh("git checkout -q --orphan pages; git rm -rfq .; echo page > page.html; echo o > other.html; git add .; git commit -qm page; "
                        f"{last}; git switch -q main")
                self.assertIn("branch pages", self.run_it("git branch -qD pages"))

    def test_a_nested_staged_file(self) -> None:
        write(self.p("a", "b", "c", "f"), "one\n")
        self.sh("git add .; git commit -qm f; echo staged > a/b/c/f; git add .; git stash -q; git stash pop -q --index; echo further >> a/b/c/f")
        self.assertIn("a/b/c/f", self.run_it("git reset -q --hard"))
        self.sh(FORGET)
        self.undo()
        self.assertEqual((text(self.p("a", "b", "c", "f")), self.sh("git show :a/b/c/f")), ("staged\nfurther\n", "staged\n"))

    def test_a_folder_named_like_git_magic(self) -> None:
        for top in (":data", ":(top)x"):
            with self.subTest(top):
                write(self.p(top, "x", "a"), "one\n")
                self.sh(f"git add .; git commit -qm f; echo 'staged {top}' > '{top}/x/a'; git add .; "
                        f"git stash -q; git stash pop -q --index; echo further >> '{top}/x/a'")
                self.assertIn(f"{top}/x/a", self.run_it("git reset -q --hard"))
                self.sh(FORGET)
                self.undo()
                self.assertEqual((text(self.p(top, "x", "a")), self.sh(f"git show ':0:{top}/x/a'")), (f"staged {top}\nfurther\n", f"staged {top}\n"))


class TestBlame(CoreTest):
    def test_rm_is_not_blamed_for_a_reset_elsewhere(self) -> None:
        for order in ("ab", "ba"):
            with self.subTest(order):
                self.sh("echo w > w.txt; git add .; git commit -qm w")
                write(self.p("junk.txt"), "junk\n")
                keys = {"a": self.start("rm junk.txt", "a"), "b": self.start("git reset -q --hard HEAD~1", "b")}
                self.sh("rm junk.txt; git reset -q --hard HEAD~1")
                said = {k: self.finish(keys[k]) for k in order}
                self.assertEqual(("commit" in said["a"], "junk.txt" in said["a"], "1 commit" in said["b"]), (False, True, True), said)

    def test_another_clone_does_not_take_the_blame(self) -> None:
        self.sh("echo w > w.txt; git add .; git commit -qm w; git clone -q . ../clone")
        clone = os.path.join(self.home, "clone")
        for other_first in (False, True):
            with self.subTest(other_first=other_first):
                a = self.start("bash drop.sh", "a")
                b = self.start("git reset -q --hard HEAD~1", "b", clone)
                self.sh("git reset -q --hard HEAD~1; git reflog expire --expire=now --all")
                self.sh("git update-ref -d refs/remotes/origin/main; git reset -q --hard HEAD~1", clone)
                said = [self.finish(b)] if other_first else []
                self.assertIn("1 commit", self.finish(a), said)
                self.undo(next(m for m in self.store.all() if m["label"].startswith("bash")))
                self.sh("git fetch -q; git reset -q --hard origin/main", clone)

    def test_a_loss_in_one_repository_leaves_the_next_alone(self) -> None:
        other = new_repo(os.path.join(self.home, "zother"))
        for repo in (self.repo, other):
            self.sh("echo w > w.txt; git add .; git commit -qm w", repo)
        self.sh("git branch keep", other)
        self.assertIn("1 commit", self.run_it("git reset -q --hard HEAD~1; cd ../zother; git reset -q --hard HEAD~1"))
        self.assertEqual({s["root"] for s in self.store.all()[0]["steps"]}, {self.repo})

    def test_nothing_is_written_to_the_repository(self) -> None:
        self.sh("git switch -qc side; echo side > app.py; git commit -qam side; git switch -q main; echo main > app.py; git commit -qam main; "
                "git merge -q side >/dev/null || true; echo both > app.py; git commit -qam merged")
        count = "find .git/objects -type f | wc -l"
        before = self.sh(count)
        self.assertIn("commit", self.run_it("git reset -q --hard HEAD~1"))
        self.assertEqual(self.sh(count), before)

    def test_a_deleted_nested_repository_is_named_once(self) -> None:
        sub = new_repo(self.p("sub"))
        write(os.path.join(sub, "app.py"), "edited\n")
        write(os.path.join(sub, "n.txt"), "new\n")
        self.assertIn("deleted sub.", self.run_it("rm -rf sub"))


class TestSaving(CoreTest):
    def test_a_conflict_in_a_secret_file(self) -> None:
        self.sh("echo K=0 > prod.key; git add .; git commit -qm k; git switch -qc side; echo K=1 > prod.key; git commit -qam 1; git switch -q main; "
                "echo K=2 > prod.key; git commit -qam 2; git merge -q side >/dev/null || true; echo edit >> app.py")
        self.assertIn("app.py", self.run_it("git reset -q --hard"))
        self.undo()
        self.assertIn("edit", text(self.p("app.py")))

    def test_sha256_repositories(self) -> None:
        top = os.path.join(self.home, "new")
        self.sh(f"git init -q --object-format=sha256 {top}; cd {top}; echo a > a; echo c > c; git add .; git commit -qm a; echo b > b")
        self.assertIn("deleted b", self.run_it("rm a b", top))
        self.assertEqual(self.run_it("make x", top), "", "only deletions left")
        write(os.path.join(top, "b"), "b\n")
        write(os.path.join(self.home, "zap.py"), "import shutil; shutil.rmtree('new')")
        self.before("python3 zap.py; cat new/b", self.home)
        self.before("python3 ../zap.py", top)
        shutil.rmtree(top)
        self.assertIn("b", self.finish(str(self.n)))
        self.undo()
        self.assertEqual(text(os.path.join(top, "b")), "b\n")

    def test_the_speed_note_does_not_silence_the_warning(self) -> None:
        for k in range(gitstate.FOLDER_FILES + 5):
            write(self.p(f"{k}.log"), "")
        with mock.patch.object(recoverable, "SLOW", 0):
            self.assertIn("a lot of files git ignores", self.before("make").note)
        write(self.p(".git", "index"), "broken")
        self.assertIn("couldn't save", self.before("make").note)

    def test_links_that_lead_nowhere_now(self) -> None:
        top = os.path.join(self.home, "plain")
        write(os.path.join(top, "a"))
        os.symlink("../elsewhere", os.path.join(top, "link"))
        self.assertIn("deleted plain/a.", self.run_it("rm -rf plain; mkdir plain; ln -s nowhere plain/link", self.home))


class TestTidying(CoreTest):
    def save(self, name: str = "n.txt") -> dict:
        write(self.p(name), "mine\n")
        self.assertIn(name, self.run_it(f"rm {name}"))
        return self.store.all()[0]

    def test_the_last_day_is_safe_from_the_limits(self) -> None:
        for name in ("a.txt", "b.txt", "c.txt"):
            self.save(name)
        with mock.patch.object(vault, "KEEP_LOUD", 1):
            self.assertEqual(self.store.prune(force=True), 0)
            for m in self.store.all():
                m["time"] -= 90000
                self.rewrite(m)
            self.assertEqual(self.store.prune(force=True), 2)

    def test_what_vanishes_meanwhile_does_not_break_the_hook(self) -> None:
        day = self.store.odb_path(self.save()["steps"][0]["odb"])
        os.makedirs(os.path.join(day, "pack"), exist_ok=True)
        for spot in (os.path.join(day, "pack", "gone"), os.path.join(self.store.path, "made", "gone"), os.path.join(self.store.path, "put-away", "gone")):
            os.makedirs(os.path.dirname(spot), exist_ok=True)
            os.symlink("/nowhere", spot)
        self.store.prune(force=True)
        with mock.patch.object(vault.Store, "prune", side_effect=OSError):
            self.save("m.txt")

    def test_a_secret_in_a_read_only_folder(self) -> None:
        top = os.path.join(self.home, "cache")
        write(os.path.join(top, "ro", "server.pem"), "a secret\n")
        write(os.path.join(top, "ro", "x.txt"), "x\n")
        os.chmod(os.path.join(top, "ro"), 0o555)
        self.assertIn("cache", self.run_it("chmod -R u+w cache && rm -rf cache", self.home))
        meta = self.store.all()[0]
        meta["time"] -= 90000
        self.rewrite(meta)
        self.store.prune(force=True)
        self.assertEqual(self.stored("a secret"), "")
        self.undo()
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(top, "ro")).st_mode), 0o555)
        os.chmod(os.path.join(top, "ro"), 0o755)

    def test_forgetting_secrets_never_follows_a_link(self) -> None:
        real = write(os.path.join(self.home, "real", ".env"), "K=1\n")
        write(os.path.join(self.home, "conf", "a.txt"), "mine\n")
        self.assertIn("conf", self.run_it("rm -rf conf && ln -s $PWD/real conf", self.home))
        meta = self.store.find(self.undo().back or "")  # holds the link that undo took away
        self.assertEqual([e["path"] for s in meta["steps"] for e in s["entries"]], [os.path.join(self.home, "conf")])
        meta["time"] -= 90000
        self.rewrite(meta)
        self.store.prune(force=True)
        self.assertEqual(text(real), "K=1\n")

    def test_clear_takes_half_finished_copies_too(self) -> None:
        write(os.path.join(self.store.saves_dir, ".tmp-1", "f0"))
        self.cli("clear")
        self.assertEqual(os.listdir(self.store.saves_dir), [])


class TestUndoing(CoreTest):
    def test_a_secret_nobody_wants_copied_is_no_reason_to_refuse(self) -> None:
        self.sh("echo data/ >> .git/info/exclude; echo edit >> app.py")
        for k in range(gitstate.FOLDER_FILES + 2):
            write(self.p("data", f"{k}.txt"))
        write(self.p("data", "server.pem"))
        with mock.patch.dict(os.environ, {"RECOVERABLE_SKIP_SECRETS": "1"}):
            self.assertIn("app.py", self.run_it("git checkout -q app.py"))
            self.undo()
        self.assertIn("edit", text(self.p("app.py")))

    def test_a_save_that_has_just_expired(self) -> None:
        write(self.p("n.txt"), "mine\n")
        self.run_it("rm n.txt")
        meta = self.store.all()[0]
        meta["time"] -= 31 * 86400
        self.rewrite(meta)
        os.utime(os.path.join(self.store.path, ".pruned"), (1, 1))
        code, out = self.run_cli("undo", vault.short_id(meta))
        self.assertEqual((code, text(self.p("n.txt"))), (0, "mine\n"), out)

    def test_a_save_that_cannot_be_read(self) -> None:
        write(self.p("n.txt"), "mine\n")
        self.run_it("rm n.txt")
        shutil.rmtree(os.path.join(self.store.path, "git"))
        meta = self.store.all()[0]
        code, out = self.run_cli("undo", vault.short_id(meta))
        self.assertEqual(code, 1, out)
        self.assertIn("missing", out)
        self.assertRegex(out, f"To try this one again: .* undo {vault.short_id(meta)}\n")

    def test_other_worktrees_stay_registered(self) -> None:
        self.sh("git worktree add -q --detach ../wt; git worktree add -q --detach ../usb; mv ../usb ../unplugged")
        self.sh("echo w > w; git add .; git commit -qm w", os.path.join(self.home, "wt"))
        for leftover in (False, True):
            with self.subTest(leftover=leftover):
                self.assertIn("wt", self.run_it("git worktree remove --force ../wt"))
                if leftover:
                    os.mkdir(os.path.join(self.home, "wt"))
                self.undo()
                self.assertEqual(text(os.path.join(self.home, "wt", "w")), "w\n")
        self.sh("mv ../unplugged ../usb; git -C ../usb status")

    def test_a_worktree_whose_folder_became_a_link(self) -> None:
        wts, shared = os.path.join(self.home, "wts"), os.path.join(self.home, "shared")
        self.sh("git worktree add -q --detach ../wts/wt; cd ../wts/wt; echo w > w; git add .; git commit -qm w; echo d > draft.md")
        self.assertIn("draft.md", self.run_it("git worktree remove --force ../wts/wt"))
        self.sh("rmdir wts; mkdir -p shared/wt; ln -s shared wts", self.home)
        done = vault.undo(self.store, self.store.all()[0])
        self.assertIn(f"{wts} is a link to somewhere else now", " ".join(done.problems))
        self.assertEqual((done.paths, os.listdir(shared), os.listdir(os.path.join(shared, "wt"))), ([], ["wt"], []))
        self.sh("rm wts; mkdir wts", self.home)
        self.undo()
        self.assertEqual(self.sh("cat w draft.md", os.path.join(wts, "wt")), "w\nd\n")

    def test_a_worktree_whose_folder_leads_to_another_checkout(self) -> None:
        for target in ("other", "proj", "sibling"):  # another repository, the main checkout, another worktree
            for deep in (False, True):  # the worktree itself is a link now, or the folder it was in
                with self.subTest(target=target, deep=deep):
                    self.sh("rm -rf other sibling linked in; git -C proj worktree prune; git clone -q proj other; "
                            "git -C proj worktree add -q --detach ../sibling; mkdir in", self.home)
                    wt = "in/" + target if deep else "linked"
                    self.sh(f"git worktree add -q --detach ../{wt}; cd ../{wt}; echo mine >> app.py; echo d > draft.md; echo K > .env")
                    self.assertIn("draft.md", self.run_it(f"git worktree remove --force ../{wt}"))
                    self.sh("rmdir in; ln -s . in" if deep else f"ln -s {target} linked", self.home)
                    there = os.path.join(self.home, target)
                    look = "git status --porcelain --ignored; git rev-parse HEAD; git diff HEAD; cat .git/index .git | cksum || true; ls -A"
                    was = self.sh(look, there)
                    done = vault.undo(self.store, self.store.all()[0])
                    self.assertEqual((done.paths, self.sh(look, there)), ([], was))
                    refused = [x.split(" wasn't put back")[0] for x in done.problems if "is a link to somewhere else now" in x]
                    here = os.path.join(self.home, wt)
                    self.assertEqual(refused, [here, here, os.path.join(here, ".env")], "worktree, its files, its secret")

    def test_very_long_names(self) -> None:
        long = "a" * 243 + ".md"
        for top in (self.repo, os.path.join(self.home, "plain")):
            with self.subTest(top):
                for name in ("0.txt", long, "zz.txt"):
                    write(os.path.join(top, name), "mine\n")
                self.run_it("rm *.md *.txt", top)
                self.undo()
                self.assertEqual([text(os.path.join(top, n)) for n in ("0.txt", long, "zz.txt")], ["mine\n"] * 3)

    def test_a_staged_submodule_bump(self) -> None:
        self.sh("git init -q ../lib; cd ../lib; echo a > a; git add .; git commit -qm lib")
        self.sh("git -c protocol.file.allow=always submodule add -q ../lib sub; git commit -qm sub; "
                "cd sub; git commit -q --allow-empty -m bump; cd ..; echo e >> app.py; git add sub app.py; echo n > n.txt")
        self.run_it("git reset -q --hard; rm n.txt")
        self.undo()
        self.assertEqual(self.sh("git diff --cached --name-only"), "app.py\nsub\n")

    def test_switching_away_and_deleting_the_branch(self) -> None:
        self.sh("git switch -qc feat; echo f > f; git add .; git commit -qm f")
        self.assertIn("branch feat", self.run_it("git switch -q main && git branch -qD feat"))
        self.undo()
        self.assertEqual(self.sh("git branch --show-current; git log -1 --format=%s"), "feat\nf\n")

    def test_the_branch_was_made_again_since(self) -> None:
        self.sh("git switch -qc feat; echo f > f; git add .; git commit -qm f")
        old = self.sh("git rev-parse feat").strip()
        self.run_it("git switch -q main && git branch -qD feat")
        self.sh("git branch feat main")
        sid = vault.short_id(self.store.all()[0])
        out = self.run_cli("undo", sid)[1]
        self.assertIn(f"back on detached HEAD at {old[:10]}", out)
        self.assertIn(f"the old one is now feat-recovered-{old[:7]}", out)
        self.assertEqual(self.sh("git rev-parse HEAD main feat; git branch --show-current").split(), [old, *self.sh("git rev-parse main main").split()])
        self.assertEqual(self.run_cli("undo", sid), (0, "Nothing to do: everything in that save is already as it was.\n"))
        self.undo(next(m for m in self.store.all() if m.get("is_undo")))
        self.assertEqual(self.sh("git branch --show-current"), "main\n", "undoing the undo")

    def test_the_command_itself_moved_the_branch(self) -> None:
        self.sh("git switch -qc feat; echo f > f; git add .; git commit -qm f")
        for cmd in ("git switch -q main && git branch -qf feat main", "git switch -q main && git branch -qD feat && git branch feat main"):
            with self.subTest(cmd):
                self.assertIn("branch feat", self.run_it(cmd))
                self.undo()
                self.assertEqual(self.sh("git branch --show-current; git log -1 --format=%s; git branch --list '*recovered*'"), "feat\nf\n")

    def test_a_write_that_fails_halfway(self) -> None:
        write(self.p("a.txt"), "".join(f"mine {k}\n" for k in range(50)))
        write(self.p("locked", "b.txt"), "b\n" * 1000)
        for p in (self.p("a.txt"), self.p("locked", "b.txt")):
            os.utime(p, (1, 1))
        self.assertIn("a.txt", self.run_it("echo generated > a.txt; rm locked/b.txt; chmod 555 locked"))
        done = vault.undo(self.store, self.store.all()[0])
        os.chmod(self.p("locked"), 0o755)
        self.assertEqual((len(done.problems), done.paths), (1, [self.p("a.txt")]))
        self.undo(self.store.find(done.back or ""))
        self.assertEqual(text(self.p("a.txt")), "generated\n")

    def test_a_restore_by_git_that_fails_is_not_listed(self) -> None:
        write(self.p("b.txt"), "b\n")
        self.run_it("rm -f app.py b.txt")
        real = vault.run_git
        with mock.patch.object(vault, "run_git", lambda root, args, **kw: None if args[0] == "restore" else real(root, args, **kw)):
            done = vault.undo(self.store, self.store.all()[0])
        self.assertEqual((done.paths, len(done.problems)), ([self.p("b.txt")], 1))

    def test_tracked_secret_and_big_file_after_a_dropped_commit(self) -> None:
        self.sh("git rm -q --cached .gitignore; rm .gitignore")
        for v in ("one", "two"):
            write(self.p(".env"), f"SECRET={v}\n")
            self.write_big("big.csv", *([1] if v == "two" else []))
            self.sh(f"git add .; git commit -qm {v}")
        write(self.p(".env"), "SECRET=typed\n")
        self.write_big("big.csv", 1, 2, 3)
        self.assertIn("1 commit", self.run_it("git reset -q --hard HEAD~1"))
        done = self.undo()
        self.assertEqual(done.left, [])
        self.assertEqual((text(self.p(".env")), text(self.p("big.csv")).count("changed")), ("SECRET=typed\n", 3))

    def test_what_was_really_edited_since_is_still_left_alone(self) -> None:
        self.sh("git rm -q --cached .gitignore; rm .gitignore; echo S=1 > .env; git add .; git commit -qm 1; echo S=2 > .env")
        self.assertIn(".env", self.run_it("git checkout -q .env"))
        write(self.p(".env"), "S=mine\n")
        self.assertEqual(self.undo().left, [self.p(".env")])
        self.assertEqual(text(self.p(".env")), "S=mine\n")

    def test_undoing_twice_when_the_branch_has_moved_on(self) -> None:
        self.sh("git switch -qc side; echo s > s; git add .; git commit -qm s; git switch -q main")
        self.run_it("git branch -qD side")
        self.sh("git branch side")
        sid = vault.short_id(self.store.all()[0])
        self.assertIn("side-recovered-", self.run_cli("undo", sid)[1])
        self.assertEqual(self.run_cli("undo", sid), (0, "Nothing to do: everything in that save is already as it was.\n"))

    def test_staged_contents_go_to_the_right_repository(self) -> None:
        other = new_repo(os.path.join(self.home, "other"))
        self.sh("echo staged > b; git add b; echo further >> b")
        self.run_it("git reset -q --hard; git gc -q --prune=now")
        with mock.patch.dict(os.environ, {"GIT_DIR": os.path.join(other, ".git")}):
            self.undo()
        self.assertEqual(self.sh("git show :b"), "staged\n")


class TestCommandLine(CoreTest):
    def test_a_folder_that_is_gone(self) -> None:
        write(self.p("deep", "n.txt"), "mine\n")
        self.assertIn("deep", self.run_it("rm -rf deep"))
        sid = vault.short_id(self.store.all()[0])

        def cli(args: str, pwd: str) -> tuple[int, str]:
            gone = os.path.join(self.home, "gone")
            r = subprocess.run(["bash", "-c", f"mkdir -p {gone}; cd {gone}; rmdir {gone}; {pwd} exec {sys.executable} {HERE}/recoverable.py {args}"],
                               cwd=self.home, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                               env=dict(ENV, HOME=self.home, RECOVERABLE_HOME=self.store.path))
            return r.returncode, r.stdout
        for args in ("undo", "undo n.txt", "list", "check 'rm x'"):
            code, out = cli(args, "PWD=")
            self.assertEqual((code, "no longer exists" in out), (1, True), out)
        self.assertIn(sid, cli("list --all", "PWD=")[1])
        self.assertIn("n.txt", cli("undo " + sid, "PWD=")[1])
        self.assertEqual(text(self.p("deep", "n.txt")), "mine\n")
        self.run_it("rm -rf deep")
        self.assertIn("Restored", cli("undo", f"PWD={self.p('deep')}")[1])

    def test_a_failed_undo_says_how_to_retry(self) -> None:
        self.sh("echo w >> app.py; git commit -qam w")
        self.run_it("git reset -q --hard HEAD~1")
        self.sh("echo mine > app.py")
        sid = vault.short_id(self.store.all()[0])
        code, out = self.run_cli("undo")
        self.assertEqual(code, 1)
        self.assertRegex(out, f"To try this one again: .* undo {sid}\n")
        self.sh("git stash -q")
        self.assertEqual(self.run_cli("undo", sid)[0], 0)
        self.assertIn("w\n", text(self.p("app.py")))

    def test_one_file_walks_all_the_way_back(self) -> None:
        for k in range(1, 4):
            write(self.p("notes.txt"), f"version {k}\n")
            self.run_it("echo x > notes.txt")
        for k in (3, 2, 1):
            self.assertEqual(self.run_cli("undo", "notes.txt")[0], 0)
            self.assertEqual(text(self.p("notes.txt")), f"version {k}\n")
        self.assertEqual(self.run_cli("undo", "notes.txt")[0], 1)
        self.run_it("echo x > notes.txt")
        self.run_cli("undo", "notes.txt")
        self.assertEqual(text(self.p("notes.txt")), "version 1\n", "a new loss starts from the newest again")

    def test_edited_by_hand_after_an_undo(self) -> None:
        for k in (1, 2):
            write(self.p("notes.txt"), f"version {k}\n")
            self.run_it("echo x > notes.txt")
        self.run_cli("undo", "notes.txt")
        write(self.p("notes.txt"), "typed since\n")
        for want in ("version 2\n", "version 1\n"):
            self.assertEqual(self.run_cli("undo", "notes.txt")[0], 0)
            self.assertEqual(text(self.p("notes.txt")), want)

    def test_the_demo_with_signed_commits(self) -> None:
        write(os.path.join(self.home, "hooks", "pre-commit"), "#!/bin/sh\nexit 1\n")
        os.chmod(os.path.join(self.home, "hooks", "pre-commit"), 0o755)
        write(os.path.join(self.home, ".gitconfig"), f"[commit]\n\tgpgsign = true\n[gpg]\n\tprogram = false\n[core]\n\thooksPath = {self.home}/hooks\n")
        code, out = self.run_cli("demo")
        self.assertEqual(code, 0, out)

    def test_saves_that_hold_only_commits(self) -> None:
        self.sh("git switch -qc feat; echo f > f; git add .; git commit -qm f; git switch -q main")
        self.assertIn("branch feat", self.run_it("git branch -qD feat"))
        meta = self.store.all()[0]
        meta.update(loud=False, label="git branch")
        self.rewrite(meta)
        out = self.run_cli("list", "--all")[1]
        self.assertIn("git branch: branch feat at ", out)
        self.assertNotIn("changed", out)

    def test_wording(self) -> None:
        self.assertEqual(self.run_cli("check", "git push"), (0, "Runs, with nothing saved.\n"))
        self.assertIn("Saves work first", self.run_cli("check", "make")[1])
        write(self.p("n.txt"), "mine\n")
        self.run_it("rm n.txt")
        self.assertIn("shared store", self.run_cli("clear", vault.short_id(self.store.all()[0]))[1])

    def test_the_tally(self) -> None:
        path = write(os.path.join(self.store.path, "stats.log"), "2026-12-24 claude read 1 0\n" * 50000)
        write(path + ".folding", "2026-12-23 codex read 5 0\n")
        for _ in range(2):  # what an earlier crash left first, then the long one
            recoverable.tidy_stats(path)
        self.assertEqual(recoverable.read_stats(path), {("2026-12-23", "codex", "read"): [5, 0], ("2026-12-24", "claude", "read"): [50000, 0]})
        self.assertEqual((stat.S_IMODE(os.stat(path).st_mode), os.path.exists(path + ".folding")), (0o600, False))

    def test_the_tally_survives_being_interrupted(self) -> None:
        path = write(os.path.join(self.store.path, "stats.log"), "2026-12-24 claude read 1 0\n" * 50000)
        write(path + ".folding", "2026-12-23 codex read 5 0\n")
        with mock.patch.object(os, "replace", side_effect=OSError):
            recoverable.tidy_stats(path)
        self.assertEqual(sorted(f for f in os.listdir(self.store.path) if "stats" in f), ["stats.log", "stats.log.folding"])
        recoverable.tidy_stats(path)
        self.assertEqual({k[1]: v[0] for k, v in recoverable.read_stats(path).items()}, {"codex": 5, "claude": 50000})
        self.assertEqual([f for f in os.listdir(self.store.path) if "stats" in f], ["stats.log"])


if __name__ == "__main__":
    unittest.main()
