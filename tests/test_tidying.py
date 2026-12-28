"""Agents make scratch files, look at pull requests and merge things to try them out, then clean up. That's not a loss.
Taken from real sessions, in which nearly every note was about something like it.
"""

from __future__ import annotations

import datetime
import json
import os
import subprocess
import sys
import time
import unittest

import recoverable
from adapters.common import ForAgent
from recoverable import PASS
from tests.test_edges import HERE, Edges
from tests.test_hook import ENV, text, write


class Tidying(Edges):
    def setUp(self) -> None:
        super().setUp()
        self.log = os.path.join(self.home, "logs", "session.jsonl")
        write(self.log, "")

    def record(self, *entries: dict, log: str | None = None) -> None:
        with open(write(log, "") if log and not os.path.exists(log) else log or self.log, "a") as f:
            for e in entries:
                f.write(json.dumps({"timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z"), **e}) + "\n")

    def agent_writes(self, path: str, words: str = "probe\n", tool: str = "Write", log: str | None = None) -> str:
        call, did = f"toolu_{path[-12:]}{time.time()}", "has been updated" if os.path.exists(path) else "created successfully"
        self.record({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": call, "name": tool, "input": {"file_path": path, "content": words}}]}}, log=log)
        write(path, words)
        self.record({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": call, "content": f"File {did}"}]}}, log=log)
        return path

    def go(self, cmd: str, session: str = "s", cwd: str | None = None) -> str:
        """What the person is told. What only the agent is told goes into self.aside."""
        dec = self.before(cmd, cwd, session=session, log=self.log)
        self.assertEqual(dec.action, PASS, dec.reason)
        subprocess.run(["bash", "-c", cmd], cwd=cwd or self.repo, capture_output=True, env=dict(ENV, HOME=self.home))
        note = recoverable.after(str(self.n), home=self.home, store=self.store)
        self.aside = str(note) if isinstance(note, ForAgent) else ""
        return "\n".join(x for x in (dec.note, "" if self.aside else note) if x)


class TestOwnFiles(Tidying):
    def test_deleting_its_own_probe_by_name(self) -> None:
        for where in (self.repo, os.path.join(self.home, "plain")):
            for cmd in ("rm -rf probe", "rm -r probe && git status", "rm -f probe/a.ts probe/config.ts"):
                with self.subTest(where=where, cmd=cmd):
                    a = self.agent_writes(os.path.join(where, "probe", "a.ts"))
                    self.agent_writes(os.path.join(where, "probe", "config.ts"), log=os.path.join(self.home, "logs", "session", "subagents", "x.jsonl"))
                    self.assertEqual(self.go(cmd, cwd=where), "")
                    self.assertFalse(os.path.exists(a))
                    self.assertIn("a.ts", self.aside)
                    self.cli("undo", self.aside.split("undo ")[1].strip(), cwd=self.repo)
                    self.assertEqual(text(a), "probe\n")
                    self.sh(f"rm -rf {where}/probe")

    def test_what_the_shell_made(self) -> None:
        make = "mkdir -p probe && cat > probe/x.mjs <<'E'\nconsole.log(1)\nE"
        self.go(make)
        self.go("perl -pi -e 's/1/2/' probe/x.mjs")
        self.assertEqual(self.go("rm -r probe"), "")
        self.go(make)
        self.assertIn("deleted probe/", self.go("rm -r probe", session="another"), "a different session made it")

    def test_your_files_are_never_taken_for_the_agents(self) -> None:
        notes = write(self.p("notes.txt"), "mine\n")
        self.record({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "r1", "name": "Read", "input": {"file_path": notes}}]}})
        self.assertIn("deleted notes.txt", self.go("cat notes.txt; rm notes.txt"))
        # Yours, and the agent only changed a few words in it.
        write(notes, "mine\n")
        self.agent_writes(notes, "mine too\n", tool="Edit")
        self.assertIn("deleted notes.txt", self.go("rm notes.txt"))
        # The agent's, but you worked on it afterwards.
        plan = self.agent_writes(self.p("PLAN.md"), "a plan\n")
        write(plan, "a plan, with an hour of my own work\n")
        os.utime(plan, (time.time() + 90,) * 2)
        self.assertIn("deleted PLAN.md", self.go("rm PLAN.md"))
        # Yours, in a folder the agent put something in.
        self.agent_writes(self.p("research", "summary.md"))
        write(self.p("research", "interview.md"), "mine\n")
        note = self.go("rm -rf research")
        self.assertIn("research/interview.md", note)
        self.assertNotIn("summary.md", note)
        # The agent's, then yours, then the agent changed a word: with its edit tool, or in the shell.
        for change in ("Edit", "sed -i.old s/plan/idea/ IDEA.md; rm IDEA.md.old"):
            plan = self.p("PLAN.md" if change == "Edit" else "IDEA.md")
            self.agent_writes(plan, "a plan\n") if change == "Edit" else self.go("echo 'a plan' > IDEA.md")
            write(plan, "a plan, with an hour of my own work\n")
            os.utime(plan, (time.time() + 90,) * 2)
            if change == "Edit":
                self.agent_writes(plan, "an idea, with an hour of my own work\n", tool="Edit")
                os.utime(plan, (time.time() + 95,) * 2)
            else:
                self.go(change)
            self.assertIn("deleted " + os.path.basename(plan), self.go("rm " + os.path.basename(plan)), change)
        # Yours, under a name or in a copy that the agent made; or rewritten by it.
        for change in ("mv notes.txt other.txt", "cp notes.txt other.txt && rm notes.txt"):
            write(notes, f"mine, before {change}\n")
            self.go(change)
            self.assertIn("deleted other.txt", self.go("rm other.txt"), change)
        write(notes, "mine\n")
        self.agent_writes(notes, "all new\n")
        self.assertIn("deleted notes.txt", self.go("rm notes.txt"))

    def test_a_sweep_is_not_tidying_up(self) -> None:
        write(self.p("wipe.py"), "import os; os.remove('draft.md')\n")
        self.sh("git add wipe.py; git commit -qm w")
        for cmd in ("git clean -fd", "python3 wipe.py", "find . -name 'draft*' -delete", "git stash -qu && git stash drop"):
            with self.subTest(cmd):
                self.agent_writes(self.p("draft.md"), "an hour of work\n")
                self.assertRegex(self.go(cmd), "draft.md|dropped stash")

    def test_the_log_of_codex(self) -> None:
        for later, told in ((0, False), (25, True)):
            patch = "*** Begin Patch\n*** Add File: probe.py\n+print(1)\n*** Add File: b.py\n+2\n*** End Patch"
            self.record({"type": "response_item", "payload": {"type": "custom_tool_call", "call_id": f"call_{later}", "input": patch}})
            for name in ("probe.py", "b.py"):
                write(self.p(name), "print(1)\n")
            self.record({"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": f"call_{later}", "output": "ok"}})
            os.utime(self.p("probe.py"), (time.time() + later,) * 2)
            self.assertEqual("deleted probe.py" in self.go("rm probe.py b.py"), told)
        write(self.log, '{"name": {"Write": [1]}, "input": {"file_path": 3}}\nnot json "Write"\n{"timestamp": 5, "name": "Write", "args": "x"}\n')
        write(self.p("probe.py"), "print(1)\n")
        self.assertIn("deleted probe.py", self.go("rm probe.py", session="t"), "no record, no excuse")

    def test_through_the_real_hooks(self) -> None:
        for harness, key in (("claude", "transcript_path"), ("codex", "transcript_path"), ("antigravity", "transcriptPath")):
            for made in (True, False) if harness != "antigravity" else (False,):
                with self.subTest(harness=harness, made=made):
                    self.agent_writes(self.p("x.py")) if made else write(self.p("x.py"), f"mine {harness}\n")
                    cmd = "rm x.py"
                    data = {"cwd": self.repo, key: self.log if made else os.path.join(self.home, "nothing-here")}
                    data.update({"conversationId": harness, "result": "Command exited with code 0.", "toolCall": {
                        "id": str(made), "name": "run_command", "args": {"CommandLine": cmd}}} if harness == "antigravity" else {
                        "session_id": harness, "tool_use_id": str(made), "tool_name": "Bash", "tool_input": {"command": cmd}})
                    out = ""
                    for flags in ([], ["--after"]):
                        r = subprocess.run([sys.executable, os.path.join(HERE, "adapters", harness + ".py"), *flags], input=json.dumps(data),
                                           capture_output=True, text=True, env=dict(ENV, HOME=self.home, RECOVERABLE_HOME=self.store.path))
                        out += r.stdout + r.stderr
                        if not flags:
                            os.unlink(self.p("x.py"))
                    self.assertIn("deleted x.py", out)
                    self.assertEqual("for you only" in out, made, out)
                    if harness != "antigravity":  # which has only one way to say something
                        self.assertEqual("systemMessage" in out, not made, out)


class TestLookingAtPullRequests(Tidying):
    def setUp(self) -> None:
        super().setUp()
        self.sh("git clone -q . ../colleague")
        for n in (1, 2):
            self.sh(f"cd ../colleague; git switch -qc pr{n} origin/main; echo {n} > f{n}; echo pr{n} >> shared{n}.txt; git add .; git commit -qm pr{n}; "
                    f"cd - > /dev/null; git fetch -q ../colleague pr{n}:refs/review/{n}")

    def test_looking_and_leaving(self) -> None:
        sha = self.sh("git rev-parse refs/review/1").strip()
        for there in ("refs/review/1", sha):
            self.sh(f"git switch -q --detach {there}")
            self.assertEqual(self.go("git switch -q main"), "")
        self.sh(f"git update-ref -d refs/review/1; git switch -q --detach {sha}")
        self.assertEqual(self.go("git switch -q main"), "", "it was only checked out, never made here")

    def test_looking_at_someone_elses_merge(self) -> None:
        self.sh("cd ../colleague; git switch -qc m; echo c > same; git add same; git commit -qm c; git switch -qc n main 2>/dev/null || git switch -qc n origin/main; "
                "echo n > same; git add same; git commit -qm n; git merge -q m || true; echo both > same; git add same; git commit -qm merged; "
                "cd - > /dev/null; git fetch -q ../colleague n; git switch -q --detach FETCH_HEAD")
        self.assertEqual(self.go("git switch -q main"), "")

    def test_trying_out_a_merge(self) -> None:
        for on, cleanup in (("git switch -qc try", "git switch -q main && git branch -D try && git update-ref -d refs/review/1 && git update-ref -d refs/review/2"),
                            ("git switch -q --detach", "git switch -q main"),
                            ("git worktree add -q --detach ../try && cd ../try", "git worktree remove --force ../try")):
            with self.subTest(on):
                keep = self.sh("git rev-parse refs/review/1 refs/review/2").split()
                self.sh(f"{on}; git merge -q --no-edit refs/review/1; echo x > /dev/null; git merge -q --no-edit --no-ff refs/review/2")
                self.assertEqual(self.go(cleanup), "")
                self.sh(f"git update-ref refs/review/1 {keep[0]}; git update-ref refs/review/2 {keep[1]}")

    def test_work_done_there_still_counts(self) -> None:
        self.sh("git switch -q --detach refs/review/1; echo 'my own fix' > fix; git add fix; git commit -qm fix")
        self.assertIn("dropped 1 commit", self.go("git switch -q main"))
        self.sh("git switch -qc try refs/review/1; echo 'my own fix' > fix2; git add fix2; git commit -qm fix; git switch -q main")
        self.assertIn("branch try", self.go("git branch -D try"))
        self.sh("git switch -qc a; echo a > same; git add same; git commit -qm a; git update-ref refs/review/3 HEAD; git switch -q main; git branch -qD a; "
                "echo b > same; git add same; git commit -qm b; git switch -qc try; git merge -q refs/review/3 || true; echo 'resolved by hand' > same; "
                "git add same; git commit -qm merged; git switch -q main")
        self.assertIn("branch try", self.go("git branch -D try"), "the conflict was resolved by hand")


class TestTemporaryCheckouts(Tidying):
    def test_the_agent_can_get_its_test_setup_back(self) -> None:
        # From a real session: 45 minutes after removing its checkouts, the agent needed the test setup in them again.
        wt = os.path.join(self.home, "try1")
        self.sh(f"git worktree add -q --detach {wt}")
        self.go(f"mkdir -p {wt}/stub && cat > {wt}/stub/server.mjs <<'E'\nlisten()\nE")
        self.agent_writes(os.path.join(wt, "stub", "run.config.ts"))
        self.assertEqual(self.go(f"git worktree remove --force {wt}"), "")
        self.assertFalse(os.path.exists(wt))
        self.cli("undo", self.aside.split("undo ")[1].strip())
        self.assertEqual(self.sh("cat stub/*; git status --porcelain; cat app.py", wt), "probe\nlisten()\n?? stub/\none\ntwo\nthree\nfour\n")

    def test_a_folder_named_by_a_functions_argument(self) -> None:
        for n in (1, 2):
            self.sh(f"git worktree add -q --detach ../try{n}; echo 'edit {n}' >> ../try{n}/app.py")
        for cmd in ("S={0}; redo() {{ n=$1; cd $S/try$n; git reset -q --hard; }}; redo 2", "S={0}; redo() {{ git -C \"$S/try$1\" checkout -q .; }}; redo 2"):
            with self.subTest(cmd):
                self.assertIn("try2/app.py", self.go(cmd.format(self.home)))
                self.undo()
                self.assertIn("edit 2", text(os.path.join(self.home, "try2", "app.py")))
                self.assertIn("edit 1", text(os.path.join(self.home, "try1", "app.py")))
        for n in range(3, 7):
            os.makedirs(os.path.join(self.home, f"try{n}"))
        dec = self.before(f"cd {self.home}/try$n; git reset -q --hard")
        self.assertEqual(dec.action, recoverable.DENY, "if the cd fails, it runs here, and that's one folder too many")
        dec = self.before("redo() { cd $1; git reset -q --hard; }; redo x")
        self.assertEqual(dec.action, recoverable.DENY, "nothing says where to look")


class TestTools(Tidying):
    def test_a_test_runner_clearing_its_last_results(self) -> None:
        for name in ("error-context.md", "test-failed-1.png", "trace.zip"):
            write(self.p("results", "login-page", name), f"{name}\n")
        write(self.p("results", ".last-run.json"), "{}\n")
        self.assertEqual(self.go("bash -c 'rm -rf results; mkdir results'"), "")

    def test_a_dev_server_is_not_blamed_for_a_later_delete(self) -> None:
        write(self.p("mine.html"), "mine\n")
        write(self.p("serve.py"), "import time; time.sleep(1)\n")
        self.assertEqual(self.go("python3 serve.py > /dev/null 2>&1 &"), "")
        self.assertEqual(len(os.listdir(os.path.join(self.store.path, "pending"))), 1)
        self.assertIn("deleted mine.html", self.go("rm mine.html"))
        self.age()
        self.assertEqual(self.go("npm test"), "")


if __name__ == "__main__":
    unittest.main()
