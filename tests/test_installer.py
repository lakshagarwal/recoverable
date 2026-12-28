"""Tests for install.py: dry-run, non-clobbering JSON merge, backup, check, uninstall."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import install


def load(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def dump(path: str, data: dict) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)


class TestInstaller(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = os.path.realpath(self.tmp.name)
        os.makedirs(os.path.join(self.home, ".claude"))
        os.makedirs(os.path.join(self.home, ".codex"))
        os.makedirs(os.path.join(self.home, ".gemini", "config"))
        # A tally of its own, in which every agent has already used the hook.
        state = os.path.join(self.home, "tally")
        os.makedirs(state)
        with open(os.path.join(state, "stats.log"), "w") as f:
            f.write("".join(f"2026-12-24 {a} read 1 0\n" for a in ("claude", "codex", "antigravity")))
        self.env = mock.patch.dict(os.environ, {"RECOVERABLE_HOME": state})
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()

    def test_dry_run_makes_no_writes(self) -> None:
        rc = install.main(["--home", self.home, "--dry-run"])
        self.assertEqual(rc, 0)
        self.assertFalse(os.path.exists(os.path.join(self.home, ".claude", "settings.json")))
        self.assertFalse(os.path.exists(os.path.join(self.home, ".codex", "hooks.json")))
        self.assertFalse(os.path.exists(os.path.join(self.home, ".gemini", "config", "hooks.json")))

    def test_install_preserves_existing_hooks_creates_backup_and_uninstalls_cleanly(self) -> None:
        claude_cfg = os.path.join(self.home, ".claude", "settings.json")
        existing = {
            "theme": "dark",
            "hooks": {
                "PreToolUse": [
                    {"matcher": "Write", "hooks": [{"type": "command", "command": "echo keep"}]}
                ]
            },
        }
        dump(claude_cfg, existing)

        rc = install.main(["--home", self.home])
        self.assertEqual(rc, 0)

        backups = [f for f in os.listdir(os.path.join(self.home, ".claude")) if ".recoverable-backup-" in f]
        self.assertEqual(len(backups), 1)
        b_mode = stat.S_IMODE(os.stat(os.path.join(self.home, ".claude", backups[0])).st_mode)
        self.assertEqual(b_mode, 0o600)

        after = load(claude_cfg)
        self.assertEqual(after["theme"], "dark")
        self.assertEqual(len(after["hooks"]["PreToolUse"]), 2)
        self.assertEqual(after["hooks"]["PreToolUse"][0]["matcher"], "Write")

        self.assertEqual(install.main(["--home", self.home]), 0)
        after2 = load(claude_cfg)
        self.assertEqual(len(after2["hooks"]["PreToolUse"]), 2)
        for event, flag in (("PostToolUse", "--after"), ("PostToolUseFailure", "--failed")):
            self.assertEqual(len(after2["hooks"][event]), 1)
            self.assertIn(flag, after2["hooks"][event][0]["hooks"][0]["command"])

        self.assertEqual(install.main(["--home", self.home, "--check"]), 0)

        self.assertEqual(install.main(["--home", self.home, "--uninstall"]), 0)
        final_claude = load(claude_cfg)
        self.assertEqual(final_claude["theme"], "dark")
        self.assertEqual(len(final_claude["hooks"]["PreToolUse"]), 1)
        self.assertEqual(final_claude["hooks"]["PreToolUse"][0]["matcher"], "Write")

        final_agy = load(os.path.join(self.home, ".gemini", "config", "hooks.json"))
        self.assertNotIn("recoverable", final_agy)

    def test_malformed_json_refused_without_clobbering(self) -> None:
        codex_cfg = os.path.join(self.home, ".codex", "hooks.json")
        with open(codex_cfg, "w") as f:
            f.write("{broken json")
        rc = install.main(["--home", self.home, "--harnesses", "codex"])
        self.assertEqual(rc, 1)
        with open(codex_cfg, encoding="utf-8") as f:
            self.assertEqual(f.read(), "{broken json")

    def test_installer_preserves_sibling_hooks_mode_and_unique_backups(self) -> None:
        claude_cfg = os.path.join(self.home, ".claude", "settings.json")
        sibling = {
            "matcher": "Write",
            "hooks": [
                {"type": "command", "command": "python3 /other/adapters/claude.py"},
                {"type": "command", "command": "echo keep-me"},
            ],
        }
        dump(claude_cfg, {"hooks": {"PreToolUse": [sibling]}})
        os.chmod(claude_cfg, 0o600)

        self.assertEqual(install.main(["--home", self.home, "--harnesses", "claude"]), 0)
        self.assertEqual(stat.S_IMODE(os.stat(claude_cfg).st_mode), 0o600)
        self.assertEqual(install.main(["--home", self.home, "--harnesses", "claude", "--uninstall"]), 0)

        # Both backups exist (original not overwritten!)
        backups = [f for f in os.listdir(os.path.join(self.home, ".claude")) if ".recoverable-backup-" in f]
        self.assertEqual(len(backups), 2)

        final = load(claude_cfg)
        self.assertEqual(final["hooks"]["PreToolUse"], [sibling])

    def test_installer_rejects_broken_python_and_foreign_antigravity_key(self) -> None:
        rc = install.main(["--home", self.home, "--harnesses", "claude", "--python", "/nonexistent/python99"])
        self.assertEqual(rc, 1)
        self.assertFalse(os.path.exists(os.path.join(self.home, ".claude", "settings.json")))

        agy_cfg = os.path.join(self.home, ".gemini", "config", "hooks.json")
        foreign = {"recoverable": {"PreToolUse": [{"matcher": "run_command", "hooks": [{"type": "command", "command": "echo other"}]}]}}
        dump(agy_cfg, foreign)
        self.assertEqual(install.main(["--home", self.home, "--harnesses", "antigravity"]), 1)
        self.assertEqual(load(agy_cfg), foreign)

    def test_dry_run_hides_secrets_and_claude_allows_hook_failures(self) -> None:
        claude_cfg = os.path.join(self.home, ".claude", "settings.json")
        dump(claude_cfg, {"env": {"ANTHROPIC_API_KEY": "sk-secret-do-not-print"}})
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = install.main(["--home", self.home, "--harnesses", "claude", "--dry-run"])
        self.assertEqual(rc, 0)
        self.assertNotIn("sk-secret-do-not-print", buf.getvalue())

        # If the hook itself can't start, Claude must carry on rather than block every command
        self.assertEqual(install.main(["--home", self.home, "--harnesses", "claude"]), 0)
        cfg = load(claude_cfg)
        handler = cfg["hooks"]["PreToolUse"][0]["hooks"][0]
        self.assertNotIn("onFailure", handler)

    def test_strict_ownership_antigravity_post_tool_preserve_and_check_exit_codes(self) -> None:
        claude_cfg = os.path.join(self.home, ".claude", "settings.json")
        our_claude = install._canonical_adapter_path("claude")
        wrapper = {"matcher": "Read", "hooks": [{"type": "command", "command": f"echo wrapper {our_claude}"}]}
        dump(claude_cfg, {"hooks": {"PreToolUse": [wrapper]}})
        self.assertEqual(install.main(["--home", self.home, "--harnesses", "claude", "--check"]), 1)
        self.assertEqual(install.main(["--home", self.home, "--harnesses", "claude"]), 0)
        self.assertEqual(install.main(["--home", self.home, "--harnesses", "claude", "--check"]), 0)
        self.assertEqual(install.main(["--home", self.home, "--harnesses", "claude", "--uninstall"]), 0)
        self.assertEqual(install.main(["--home", self.home, "--harnesses", "claude", "--check"]), 1)
        self.assertEqual(load(claude_cfg)["hooks"]["PreToolUse"], [wrapper])

        agy_cfg = os.path.join(self.home, ".gemini", "config", "hooks.json")
        self.assertEqual(install.main(["--home", self.home, "--harnesses", "antigravity"]), 0)
        agy_data = load(agy_cfg)
        agy_data["recoverable"]["PostToolUse"] = [{"matcher": "run_command", "hooks": [{"type": "command", "command": "echo post"}]}]
        dump(agy_cfg, agy_data)
        self.assertEqual(install.main(["--home", self.home, "--harnesses", "antigravity", "--uninstall"]), 0)
        after_agy = load(agy_cfg)
        self.assertIn("PostToolUse", after_agy["recoverable"])
        self.assertNotIn("PreToolUse", after_agy["recoverable"])

    def test_git_version_required_for_install_and_check_only(self) -> None:
        args = ["--home", self.home, "--harnesses", "claude", "--python", sys.executable]
        cfg = os.path.join(self.home, ".claude", "settings.json")
        buf = io.StringIO()
        real = subprocess.run

        def says(out: str, err: str = "") -> mock._patch:
            return mock.patch("subprocess.run", side_effect=lambda cmd, **kw: subprocess.CompletedProcess(
                cmd, 0, err + out if kw.get("stderr") == subprocess.STDOUT else out, err)
                              if cmd == ["git", "--version"] else real(cmd, **kw))
        with says("git version 2.30.9 (Apple Git-130)"), \
             contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            self.assertEqual(install.main(args), 1)
            self.assertFalse(os.path.exists(cfg))
            self.assertEqual(install.main([*args, "--check"]), 1)
            self.assertEqual(install.main([*args, "--uninstall"]), 0)
        self.assertEqual(buf.getvalue().count("Git 2.31+ required"), 2)
        for out, ok in (("git version 2.31.0", True), ("git version 2.30.0", False), ("", False)):
            with says(out + "\n", "warning: something 99.9 has expired\n"):
                self.assertEqual(install._git_error() is None, ok, out)

    def test_moved_clone_and_unrelated_missing_adapter(self) -> None:
        args = ["--home", self.home, "--harnesses", "claude"]
        cfg = os.path.join(self.home, ".claude", "settings.json")
        old = os.path.join(self.home, "old clone", "adapters", "claude.py")
        cmd = shlex.join(["python3", old])
        hooks = {event: [install._entry("claude", cmd, event)] for event in install.EVENTS["claude"]}
        sibling = install._entry("claude", "python3 /other/adapters/claude.py", "PreToolUse")
        hooks["PreToolUse"].append(sibling)
        dump(cfg, {"hooks": hooks})
        link = os.path.join(self.home, ".local", "bin", "recoverable")
        os.makedirs(os.path.dirname(link))
        old_target = os.path.join(self.home, "old clone", "recoverable.py")
        os.symlink(old_target, link)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(install.main([*args, "--check"]), 1)
            self.assertEqual(install.main([*args, "--dry-run"]), 0)
        self.assertIn("missing adapter " + old, buf.getvalue())
        self.assertEqual(os.readlink(link), old_target)
        self.assertEqual(load(cfg)["hooks"], hooks)
        self.assertEqual(install.main(args), 0)
        self.assertTrue(os.path.samefile(link, os.path.join(install.REPO_DIR, "recoverable.py")))
        updated = load(cfg)["hooks"]
        self.assertNotIn(old, str(updated))
        self.assertEqual(updated["PreToolUse"][1:], [sibling])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(install.main([*args, "--check"]), 1)
        self.assertIn("missing adapter /other/adapters/claude.py", buf.getvalue())
        dump(cfg, {"hooks": hooks})
        self.assertEqual(install.main([*args, "--uninstall"]), 0)
        self.assertEqual(load(cfg)["hooks"], {"PreToolUse": [sibling]})

    def test_later_user_hooks_stay_in_place(self) -> None:
        args = ["--home", self.home, "--harnesses", "claude"]
        cfg = os.path.join(self.home, ".claude", "settings.json")
        self.assertEqual(install.main(args), 0)
        data = load(cfg)
        for entries in data["hooks"].values():
            entries.append({"matcher": "Bash", "hooks": [{"type": "command", "command": "echo later"}]})
        dump(cfg, data)
        self.assertEqual(install.main([*args, "--check"]), 0)
        duplicate = load(cfg)
        for entries in duplicate["hooks"].values():
            entries.append(entries[0])
        dump(cfg, duplicate)
        self.assertEqual(install.main(args), 0)
        self.assertEqual(load(cfg), data)

    def test_write_errors_do_not_skip_other_agents(self) -> None:
        claude = os.path.join(self.home, ".claude", "settings.json")
        write = install._atomic_write_json

        def write_except_claude(path, data):
            if path == claude:
                raise PermissionError("read-only settings")
            return write(path, data)

        buf = io.StringIO()
        with mock.patch.object(install, "_atomic_write_json", write_except_claude), \
             mock.patch.object(install, "_update_link", side_effect=PermissionError("read-only bin")), \
             contextlib.redirect_stderr(buf):
            self.assertEqual(install.main(["--home", self.home, "--harnesses", "claude,codex"]), 1)
        self.assertIn(claude, buf.getvalue())
        self.assertIn("read-only bin", buf.getvalue())
        self.assertIn("PreToolUse", load(os.path.join(self.home, ".codex", "hooks.json"))["hooks"])

    def test_python_aliases_and_non_interpreters(self) -> None:
        alias = os.path.join(self.home, "py3")
        os.symlink(sys.executable, alias)
        for exe in (alias, "/opt/pypy/bin/pypy3"):
            self.assertTrue(install._command_targets_our_adapter(install._adapter_command(exe, "claude", " --after"), "claude"))
        for exe in ("echo", "wrapper"):
            self.assertFalse(install._command_targets_our_adapter(install._adapter_command(exe, "claude"), "claude"))
        args = ["--home", self.home, "--harnesses", "claude", "--python", alias]
        self.assertEqual(install.main(args), 0)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(install.main([*args, "--check"]), 0)
        self.assertIn("Python: " + alias, buf.getvalue().splitlines())

    def test_a_script_that_starts_python_is_refused(self) -> None:
        wrapper = os.path.join(self.home, "run-hook")
        with open(wrapper, "w") as f:
            f.write(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
        os.chmod(wrapper, 0o755)
        self.assertTrue(install.smoke_test_command(install._adapter_command(wrapper, "claude"), "claude")[0], "it does work")
        args, buf = ["--home", self.home, "--harnesses", "claude", "--python", wrapper], io.StringIO()
        with contextlib.redirect_stderr(buf):
            self.assertEqual(install.main(args), 1)
            self.assertEqual(install.main([*args, "--dry-run"]), 1)
        self.assertEqual(buf.getvalue().count("doesn't look like a Python interpreter"), 2)
        self.assertFalse(os.path.exists(os.path.join(self.home, ".claude", "settings.json")))

    def test_symlinked_settings_stay_symlinked_and_old_installs_are_upgraded(self) -> None:
        dotfiles = os.path.join(self.home, "dotfiles.json")
        cfg = os.path.join(self.home, ".claude", "settings.json")
        cmd = install._adapter_command("/usr/bin/python3", "claude")
        dump(dotfiles, {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": cmd}]}]}})
        os.symlink(dotfiles, cfg)
        self.assertEqual(install.main(["--home", self.home, "--harnesses", "claude", "--check"]), 1)
        self.assertEqual(install.main(["--home", self.home, "--harnesses", "claude"]), 0)
        self.assertTrue(os.path.islink(cfg))
        hooks = load(dotfiles)["hooks"]
        self.assertEqual({k: len(v) for k, v in hooks.items()},
                         {"PreToolUse": 1, "PostToolUse": 1, "PostToolUseFailure": 1})
        self.assertEqual(install.main(["--home", self.home, "--harnesses", "claude", "--check"]), 0)

    def test_command_link(self) -> None:
        folder = os.path.join(self.home, ".local", "bin")
        os.makedirs(folder)
        args = ["--home", self.home, "--harnesses", "claude"]
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"PATH": folder + os.pathsep + os.environ["PATH"]}), contextlib.redirect_stdout(buf):
            self.assertEqual(install.main(args), 0)
            self.assertTrue(os.path.islink(os.path.join(folder, "recoverable")))
            self.assertIn("[try it] recoverable demo", buf.getvalue())
            self.assertEqual(install.main([*args, "--uninstall"]), 0)
            self.assertFalse(os.path.lexists(os.path.join(folder, "recoverable")))

    def test_unrelated_command_on_path(self) -> None:
        os.symlink(sys.executable, os.path.join(self.home, "recoverable"))
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"PATH": self.home + os.pathsep + os.environ["PATH"]}), contextlib.redirect_stdout(buf):
            self.assertEqual(install.main(["--home", self.home, "--harnesses", "claude"]), 0)
        self.assertIn("[try it] python3 ", buf.getvalue())

    def test_command_link_created_when_local_bin_missing_and_skipped_on_failed_install(self) -> None:
        link = os.path.join(self.home, ".local", "bin", "recoverable")
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}):
            self.assertEqual(
                install.main(["--home", self.home, "--harnesses", "claude", "--python", "/nonexistent/python99"]), 1
            )
            self.assertFalse(os.path.lexists(link))

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(install.main(["--home", self.home, "--harnesses", "claude"]), 0)
            self.assertTrue(os.path.islink(link))
            self.assertIn('export PATH="$HOME/.local/bin:$PATH"', buf.getvalue())

            # Uninstall removes the link and prints a runnable (non-relative) clear command
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(install.main(["--home", self.home, "--harnesses", "claude", "--uninstall"]), 0)
            self.assertFalse(os.path.lexists(link))
            self.assertNotIn("`python3 recoverable.py clear`", buf.getvalue())
            self.assertIn("recoverable.py clear", buf.getvalue())
            self.assertIn(os.environ["RECOVERABLE_HOME"], buf.getvalue())

    def test_antigravity_inside_t3_code(self) -> None:
        folder = os.path.join(self.home, ".t3", "userdata", "providers", "antigravity", "abc123", "config")
        hooks = os.path.join(folder, "hooks.json")
        args = ["--home", self.home, "--harnesses", "antigravity"]
        self.assertEqual(install.main(args), 0)
        self.assertEqual(install.main([*args, "--check"]), 0)
        os.makedirs(folder)  # T3 Code set up later
        self.assertEqual(install.main([*args, "--check"]), 1)
        self.assertEqual(install.main(args), 0)
        self.assertEqual(set(load(hooks)["recoverable"]), {"PreToolUse", "PostToolUse"})
        self.assertEqual(install.main([*args, "--check"]), 0)
        self.assertEqual(install.main([*args, "--uninstall"]), 0)
        self.assertEqual(load(hooks), {})

    def test_check_says_when_codex_has_never_run_the_hook(self) -> None:
        state = os.path.join(self.home, "state")
        with mock.patch.dict(os.environ, {"RECOVERABLE_HOME": state}):
            install.main(["--home", self.home, "--harnesses", "codex"])
            for tally, want, code in (("", "NOT RUNNING YET", 1), ("2026-12-24 codex read 1 0\n", "last used 2026-12-24", 0)):
                os.makedirs(state, exist_ok=True)
                with open(os.path.join(state, "stats.log"), "w") as f:
                    f.write(tally)
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    self.assertEqual(install.main(["--home", self.home, "--harnesses", "codex", "--check"]), code)
                self.assertIn(want, buf.getvalue())

    def test_hooks_are_not_tied_to_one_python_version(self) -> None:
        real = os.path.realpath(sys.executable)
        bin_dir, versioned = os.path.join(self.home, "bin"), os.path.join(self.home, "Versions", "3.14", "bin")
        os.makedirs(bin_dir)
        os.makedirs(versioned)
        steady, exact = os.path.join(bin_dir, "python3"), os.path.join(versioned, "python3.14")
        os.symlink(real, steady)
        os.symlink(real, exact)
        with mock.patch.object(install, "_in_venv", return_value=False), \
             mock.patch.object(sys, "_base_executable", exact, create=True), \
             mock.patch.object(sys, "prefix", os.path.dirname(versioned)), \
             mock.patch.object(sys, "base_prefix", os.path.dirname(versioned)), \
             mock.patch.dict(os.environ, {"PATH": bin_dir}):
            with mock.patch.object(sys, "executable", exact):
                self.assertEqual(install._default_python(), (steady, None))
            with mock.patch.object(sys, "executable", steady):
                self.assertEqual(install._default_python(), (steady, None))
            with mock.patch.object(sys, "executable", exact), \
                 mock.patch.object(install, "_is_usable_python", return_value=False):
                chosen, note = install._default_python()
                self.assertEqual(chosen, exact)
                self.assertIn("after upgrading Python", note or "")

    def test_venv_python_falls_back_to_base_interpreter(self) -> None:
        real_py = sys.executable
        fake_venv = os.path.join(self.home, ".venv")
        fake_bin = os.path.join(fake_venv, "bin")
        os.makedirs(fake_bin)
        fake_py = os.path.join(fake_bin, "python3")
        os.symlink(real_py, fake_py)
        with mock.patch.object(sys, "prefix", fake_venv), \
             mock.patch.object(sys, "executable", fake_py), \
             mock.patch.object(sys, "_base_executable", fake_py, create=True):
            chosen, note = install._default_python()
        self.assertFalse(chosen.startswith(fake_venv))
        self.assertTrue(os.path.isfile(chosen))
        self.assertIn("instead of active virtualenv", note or "")


if __name__ == "__main__":
    unittest.main()
