"""An earlier draft of something that lives on isn't a loss, so nobody should hear about it."""

from __future__ import annotations

import unittest

import recoverable
import vault
from compare import draft_of
from recoverable import PASS
from tests.test_edges import Edges
from tests.test_hook import text, write

LINES = "".join(f"line {k} of the file\n" for k in range(40))
FEATURE = LINES.replace("line 5 of", "def feature(): return five  #").replace("line 9 of", "call(feature) or nine  #")


class TestDrafts(Edges):
    def setUp(self) -> None:
        super().setUp()
        self.sh("git config user.name T; git config user.email t@example.com; git init -q --bare -b main ../hub.git; "
                "git remote add origin ../hub.git; git push -qu origin main")
        write(self.p("big.py"), LINES)
        self.sh("git add -A; git commit -qm big; git push -q")

    def squash_merged(self, tweak: str = "") -> None:
        """A pull request squash-merged on GitHub, after someone else changed the same file."""
        self.sh("git switch -q main; git branch -qD feat 2>/dev/null || true; git switch -qc feat")
        write(self.p("big.py"), text(self.p("big.py")) + FEATURE)
        self.sh("git commit -qam feature; git push -qfu origin feat; git clone -q ../hub.git ../github; cd ../github; "
                "sed -i.bak '1s/^/changed by Ana /' big.py; rm big.py.bak; git commit -qam ana; git merge -q --squash origin/feat; "
                f"{tweak or 'true'}; git commit -qam 'feature (#1)'; git push -q; cd ..; mv github github-$RANDOM$RANDOM; cd proj; git switch -q main")

    def test_deleting_a_branch_after_a_squash_merge(self) -> None:
        for pull, cmd in (("git fetch -q", "git branch -D feat"), ("git pull -q", "git push -q origin --delete feat; git branch -D feat"),
                          ("git pull -q; sed -i.bak '/feature/d' big.py; rm big.py.bak; git commit -qam 'rewritten since'; git push -q",
                           "git push -q origin --delete feat && git branch -D feat")):
            with self.subTest(pull=pull, cmd=cmd):
                self.squash_merged()
                self.sh(pull)
                self.assertEqual(self.run_it(cmd), "")
                self.sh("git pull -q")

    def test_a_branch_with_work_that_was_not_merged(self) -> None:
        self.squash_merged()
        self.sh("git switch -q feat; echo 'return the call of line five' >> big.py; git commit -qam more; git switch -q main; git pull -q")
        self.assertIn("branch feat", self.run_it("git branch -D feat"))
        write(self.p("idea.py"), "def idea():\n    return 'left out of the merge'\n")
        self.sh("git switch -qc idea; git add idea.py; git commit -qm idea; git push -qu origin idea; git switch -q main")
        self.assertEqual(self.run_it("git branch -D idea"), "", "it's still on the remote")
        self.sh("git switch -q idea; git switch -q main")
        self.assertIn("idea", self.run_it("git push -q origin --delete idea && git branch -D idea"))

    def test_going_back_a_commit_after_editing_further(self) -> None:
        for back in ("git reset -q HEAD~1", "git reset -q --soft HEAD~1"):
            with self.subTest(back):
                write(self.p("big.py"), FEATURE)
                self.sh("git commit -qam wip")
                write(self.p("big.py"), FEATURE.replace("line 20 of", "return and more  #"))
                self.assertEqual(self.run_it(back), "")
                self.sh("git add -A; git reset -q --hard")
        write(self.p("big.py"), FEATURE)
        self.sh("git commit -qam wip; git show HEAD~1:big.py > big.py")
        self.assertIn("1 commit", self.run_it("git reset -q HEAD~1"), "the file had gone back, so the commit was all there was")
        self.sh("echo 'limit = 1' >> big.py; git commit -qam wip")
        write(self.p("big.py"), text(self.p("big.py")).replace("limit = 1", "limit = 2"))
        self.assertEqual(self.run_it("git reset -q HEAD~1"), "", "the same line, changed again")
        self.sh("git add -A; sed -i.bak 's/limit = 2/limit = 3/' big.py; rm big.py.bak")
        self.assertEqual(self.run_it("git reset -q"), "", "and once more after staging it")

    def test_edits_parked_by_a_rebase_that_stopped(self) -> None:
        self.sh("git switch -qc side; echo side >> app.py; git commit -qam side; git switch -q main; echo main >> app.py; git commit -qam main; "
                "git switch -q side; git config rebase.autoStash true; git config merge.autoStash true")
        for start, back in (("git rebase -q main", "git rebase --abort"), ("git pull -q --rebase . main", "git rebase --abort"),
                            ("git merge -q main", "git merge --abort")):
            with self.subTest(start):
                write(self.p("big.py"), FEATURE)
                self.assertEqual(self.run_it(start), "")
                self.assertEqual(self.run_it(back), "")
                self.assertEqual(text(self.p("big.py")), FEATURE)
                self.sh("git checkout -q .")

    def test_staged_then_edited_then_moved(self) -> None:
        self.sh("sed -i.bak 's/ of / of  /' big.py; rm big.py.bak; git add -A; echo more >> big.py")
        self.assertEqual(self.run_it("git stash -q && git stash pop -q"), "", "only spaces were staged")
        self.sh("git checkout -q .")
        for cmd in ("mv docs guide && git add -A", "git restore --staged .", "git reset -q", "git add -A && git stash -q && git stash pop -q --index",
                    "git add -A && git commit -qm moved"):
            for moved in (False, True):
                with self.subTest(cmd=cmd, moved=moved):
                    write(self.p("docs", "new.py"), FEATURE)
                    self.sh("git add -A")
                    write(self.p("docs", "new.py"), FEATURE + "and more\n")
                    if moved:
                        self.sh("mkdir -p docs2; mv docs/new.py docs2/other.py; touch docs/keep")
                    self.assertEqual(self.run_it(cmd), "")
                    self.sh("git add -A; git reset -q --hard origin/main; git clean -fdq")

    def test_edited_and_put_away_by_others_while_something_runs(self) -> None:
        for cmd in ("mv notes.py elsewhere.py", "git stash -q -u", "git add -A && git commit -qm notes && git rm -q notes.py && git commit -qm bye",
                    "mv notes.py ../out.py"):
            with self.subTest(cmd):
                write(self.p("notes.py"), FEATURE)
                self.assertEqual(self.before("npm test", session="a").action, PASS)
                a = str(self.n)
                write(self.p("notes.py"), FEATURE + "added with the edit tool\n")
                self.assertEqual(self.before(cmd, session="b").action, PASS)
                self.sh(cmd)
                said = [recoverable.after(k, home=self.home, store=self.store) for k in (str(self.n), a)]
                self.assertEqual(said, ["", ""])
                self.sh("git add -A; git reset -q --hard; git stash clear; rm -f ../out.py")

    def test_a_commit_another_agent_took_back(self) -> None:
        for cmd, blamed in (("npm test", False), ("git reset -q --hard", True)):
            with self.subTest(cmd):
                write(self.p("big.py"), FEATURE)
                self.sh("git commit -qam wip")
                self.before(cmd, session="a")
                a = str(self.n)
                self.before("git reset -q --soft HEAD~1", session="b")
                self.sh("git reset -q --soft HEAD~1")
                self.assertEqual(recoverable.after(str(self.n), home=self.home, store=self.store), "")
                self.sh("git reset -q --hard" if blamed else "git reset -q; echo 'rewritten by hand' > big.py")
                said = recoverable.after(a, home=self.home, store=self.store)
                self.assertEqual("1 commit" in said, blamed, said)
                self.sh("git checkout -q .")

    def test_edited_by_one_and_moved_by_another(self) -> None:
        for cmd, told in (("perl -pi -e 's/five/six/' notes.py", False), ("rm -f notes.py", True)):
            with self.subTest(cmd):
                write(self.p("notes.py"), FEATURE)
                self.before(cmd, session="a")
                a = str(self.n)
                write(self.p("notes.py"), FEATURE + "more\n")
                self.before("mv notes.py ../out.py", session="b")
                self.sh("mv notes.py ../out.py")
                self.assertEqual(recoverable.after(str(self.n), home=self.home, store=self.store), "")
                self.assertEqual(bool(recoverable.after(a, home=self.home, store=self.store)), told)

    def test_what_another_agent_unstaged_is_not_blamed_on_a_move(self) -> None:
        write(self.p("a.js"), FEATURE)
        self.sh("git add -A; echo 'something else' > a.js")
        self.before("mkdir -p new && mv a.js new/", session="a")
        a = str(self.n)
        self.before("git restore --staged .", session="b")
        self.sh("mkdir -p new; mv a.js new/; git restore --staged .")
        said = [recoverable.after(k, home=self.home, store=self.store) for k in (str(self.n), a)]
        self.assertIn("staged edits to a.js", said[0])
        self.assertEqual(said[1], "")

    def test_what_counts_as_a_draft(self) -> None:
        base = b"".join(b"line %d of the file\n" % k for k in range(300))
        new = base + b"".join(b"feature %d adds a thing\n" % k for k in range(100))
        for old, want in ((new, True), (new.replace(b"feature 7 adds", b"feature 7 brings"), True), (base, True), (base.replace(b" of ", b"  of "), True), (base + b"feature 9 adds a thing\n", True),
                          (new + b"the file of line things\n", False), (base.replace(b"line 7 of the file\n", b""), False), (b"\0" + new, False)):
            self.assertEqual(draft_of(old, new, base, 0.9), want, old[-40:])
        self.assertFalse(draft_of(b"x = 2\n", b"x = 3\n", b"x = 1\n"), "both replaced the same line, but differently")
        self.assertTrue(draft_of(b"a\n", b"a\nc\n", b"a\nb\n"), "a deletion that lives on")

    def test_a_similar_file_is_no_excuse_for_a_delete(self) -> None:
        write(self.p("a", "index.ts"), FEATURE)
        write(self.p("b", "index.ts"), FEATURE + "nearly the same\n")
        self.assertIn("deleted a/", self.run_it("rm -rf a"))
        self.sh("git add -A; git commit -qm b; git switch -qc other; echo 'only here, and not in b' >> b/index.ts; git commit -qam o; git switch -q main")
        self.assertIn("branch other", self.run_it("git branch -D other"))

    def test_drafts_are_still_kept(self) -> None:
        write(self.p("big.py"), FEATURE)
        self.sh("git commit -qam wip")
        write(self.p("big.py"), FEATURE + "more\n")
        self.assertEqual(self.run_it("git reset -q HEAD~1"), "")
        self.assertEqual([m["loud"] for m in self.store.all()], [False])
        done = vault.undo(self.store, self.store.all()[0])
        self.assertEqual(done.problems, [])
        self.assertEqual(self.sh("git log -1 --format=%s; tail -1 big.py"), "wip\nmore\n")


if __name__ == "__main__":
    unittest.main()
