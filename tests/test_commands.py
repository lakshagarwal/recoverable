"""Regression tests for command parsing and the fast-path skip list. No commands are executed."""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

import commands
import push
import quick
from tests.test_hook import write


class TestCommands(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = os.path.realpath(tmp.name)
        self.repo = os.path.join(self.home, "repo")
        self.plain = os.path.join(self.home, "plain")
        self.scratch = os.path.join(self.home, "scratch")
        write(os.path.join(self.repo, ".git", "HEAD"))
        self.note = write(os.path.join(self.plain, "note"))
        os.mkdir(self.scratch)

    def read(self, cmd: str, cwd: str | None = None) -> commands.Look:
        look = commands.Look(cwd or self.repo, self.home, [self.scratch])
        look.vars["UNKNOWN"] = None
        commands.read(cmd, look)
        return look

    def test_deletes_past_the_name_limit_still_get_copies(self) -> None:
        other = write(os.path.join(self.plain, "other"))
        write(os.path.join(self.repo, "tracked"))
        write(os.path.join(self.home, commands.HANDED_OVER, "files", "key"))
        with mock.patch.object(commands, "MAX_NAMED", 1):
            look = self.read("rm * ~/repo/tracked ~/.t3/userdata/secrets/files/key", self.plain)
        self.assertEqual(set(look.files), {self.note, other})
        self.assertEqual(list(look.roots), [self.repo])

    def test_unknown_cd_saves_scripts_but_does_not_locate_deletes(self) -> None:
        for redir in ("2>/dev/null", "2>&1"):
            look = self.read(f'cd "$(git rev-parse --show-toplevel {redir})" && git reset --hard')
            self.assertEqual(look.cwds, [self.repo])
            self.assertFalse(look.denies)
        look = self.read('cd ~/repo; cd "$UNKNOWN" && sh cleanup.sh', self.plain)
        self.assertIn(self.repo, look.roots)
        self.assertFalse(look.cwds)
        self.assertFalse(look.denies)
        for cmd in ("rm note", "git reset --hard", "echo 'rm note' | sh"):
            self.assertTrue(self.read('cd "$UNKNOWN" && ' + cmd).denies, cmd)

    def test_dollar_before_apostrophe_in_double_quotes(self) -> None:
        cmd = '''grep "'x$'" f; rm note; echo "it's done"'''
        self.assertIn(self.note, self.read(cmd, self.plain).files)

    def test_escaped_apostrophe_in_command_substitution(self) -> None:
        cmd = r"""rm ~/plain/note && echo "$(printf %s $'it\'s')" """
        self.assertIn(self.note, self.read(cmd).files)

    def test_oversize_brace_range_is_unknown(self) -> None:
        for cmd in ("rm f{1..300}", "rm f{500..1..-2}", "for i in {1..300}; do rm f$i; done"):
            self.assertTrue(self.read(cmd, self.plain).denies, cmd)
            self.assertFalse(self.read(cmd).denies, cmd)
        self.assertFalse(self.read("rm f{1..200}", self.plain).denies)

    def test_wrapper_chdir_only_affects_the_wrapped_command(self) -> None:
        for wrapper in ("env -C", "sudo -D", "env --chdir", "sudo --chdir", "env --chdir=", "sudo --chdir="):
            prefix = wrapper if wrapper.endswith("=") else wrapper + " "
            cmd = f'D=../plain; {prefix}"$D" rm note'
            look = self.read(cmd)
            self.assertIn(self.note, look.files, cmd)
            self.assertEqual(look.cwds, [self.repo])
            self.assertFalse(look.previous)
            cmd = f"{prefix}../repo git status && rm note"
            self.assertIn(self.note, self.read(cmd, self.plain).files, cmd)
        self.assertTrue(self.read('env --chdir="$UNKNOWN" rm note').denies)
        self.assertIn(self.note, self.read("sudo -C 3 rm note", self.plain).files)
        cmd = "cd ~/repo; env -C ../plain sudo -D ../scratch ls; cd -; rm note"
        self.assertIn(self.note, self.read(cmd, self.plain).files)

    def test_directory_stack_survives_cd_and_subshells(self) -> None:
        for cmd in ("pushd ~/repo; pushd ~/scratch; popd; popd", "pushd ~/repo; cd ~/scratch; popd",
                    "pushd ~/repo; (pushd ~/scratch); popd", "popd"):
            self.assertIn(self.note, self.read(cmd + "; rm note", self.plain).files, cmd)

    def test_bulk_git_placeholders_are_not_literal_directories(self) -> None:
        for prefix in ("xargs -I{} git -C {}", "xargs -I {} git -C ./{}", "xargs -I% git -C %",
                       "xargs --replace=% git -C dir/%", "parallel git -C {}", "find . -exec git -C {}",
                       "gfind . -execdir git -C {}", "fd -x git -C {}", "fdfind -X git -C {}",
                       "xargs --replace git -C {}", "find . -x git -C {}"):
            for sub in ("reset --hard", "checkout -q .", "status", "pull"):
                cmd = f"{prefix} {sub}" + (r" \;" if "-exec" in prefix else "")
                look = self.read(cmd, self.plain)
                self.assertEqual(bool(look.denies), sub not in ("status", "pull"), cmd)
                self.assertEqual(look.cwds, [self.plain])

    def test_search_arguments_are_not_deletes(self) -> None:
        for cmd in ("find . | xargs grep -n 'rm -rf'", "xargs -I file -n 1 -P 2 rg unlink file",
                    "xargs -L 1 -d , -a list -E stop cat rm", "parallel -j 2 wc rm",
                    "find . -exec grep -l 'rm ' {} +", r"find . -okdir sed -n '/rm /p' {} \;",
                    "fd -x awk '/rm /' {}", "find . -name rm -exec stat {} +", "find . -exec grep -x rm {} +"):
            look = self.read(cmd, self.plain)
            self.assertFalse(look.denies or look.asks or look.dangerous, cmd)
        for cmd in ("xargs -I file rm file", "xargs -n 1 /bin/unlink", "parallel shred",
                    r"find . -exec grep -q x {} \; -exec rm {} \;", "find . -ok srm {} +",
                    "find . -exec sh -c 'rm \"$1\"' sh {} +", "xargs bash -c 'true;rm x'"):
            self.assertTrue(self.read(cmd, self.plain).denies, cmd)

    def test_find_options_before_paths(self) -> None:
        for flags in ("-H", "-L", "-P", "-E", "-X", "-d", "-s", "-x", "-O3", "-D tree", "-f", "-E -f"):
            cmd = f"find {flags} ~/plain -delete"
            self.assertTrue(self.read(cmd).denies, cmd)
        self.assertTrue(self.read("gfind -L ~/plain -exec rm {} +").denies)

    def test_find_unknown_start(self) -> None:
        for cmd in ('find "$UNKNOWN" -delete', 'gfind . "$UNKNOWN" -exec rm {} +',
                    'find "./$UNKNOWN/../../plain" -delete'):
            self.assertIn("only known at run time", self.read(cmd).denies[0], cmd)
        self.assertTrue(self.read('cd "$UNKNOWN"; find -delete').denies)
        for cmd in ('find "./src/$UNKNOWN" -delete', 'find ~/scratch/$UNKNOWN -delete', 'find "$UNKNOWN" -print'):
            self.assertFalse(self.read(cmd).denies, cmd)

    def test_extglob_may_escape_the_repository(self) -> None:
        for pattern in ("(a|b)", "!(a)"):
            self.assertTrue(self.read(f"rm {pattern}/../../x").denies)
            self.assertFalse(self.read(f"rm {pattern}/x").denies)

    def test_gio_only_trashes_with_trash(self) -> None:
        look = self.read("gio info ~; gio list -e ~/plain")
        self.assertFalse(look.asks or look.trashed)
        self.assertIn(self.note, self.read("gio trash ~/plain/note").trashed)
        self.assertIn(self.note, self.read("gio remove ~/plain/note").doomed)

    def test_find_system_paths_are_not_exempt(self) -> None:
        for path in ("/usr/local/etc", "/opt/data", "/bin/tools"):
            self.assertTrue(self.read(f"find {path} -delete").denies, path)
        self.assertFalse(self.read("find . | xargs /bin/rm").denies)

    def test_searching_system_paths_for_xargs(self) -> None:
        self.assertTrue(self.read("find /usr/share -type f | xargs rm").denies)
        self.assertTrue(self.read("cat list | xargs -I{} rm /opt/{}").denies)

    def test_a_variable_that_could_be_empty_after_a_repository(self) -> None:
        write(os.path.join(self.repo, "src", "a"))
        for cmd in ("rm -rf ~/repo/$UNKNOWN", "rm -fR ~/repo/$UNKNOWN/", "find ~/repo/$UNKNOWN -delete", "rimraf ~/repo/$UNKNOWN",
                    f"rm --recursive {self.repo}/$UNKNOWN"):
            for cwd in (self.repo, self.home):
                self.assertTrue(self.read(cmd, cwd).denies, cmd)
        self.assertTrue(self.read("rm -rf repo/$UNKNOWN", self.home).denies)
        for cmd in ("rm -rf ~/repo/src/$UNKNOWN", "rm -rf ~/repo/build-$UNKNOWN", "rm -rf ./$UNKNOWN", "rm -rf src/$UNKNOWN",
                    "find ~/repo/src/$UNKNOWN -delete", "rm -f ~/repo/$UNKNOWN"):
            look = self.read(cmd)
            self.assertFalse(look.denies, cmd)
            self.assertIn(self.repo, look.roots, cmd)

    def test_xargs_flags_written_together(self) -> None:
        for flags in ("-0I %", "-0rI%", "-0tI %", "-0 -I %"):
            self.assertTrue(self.read(f"xargs {flags} git -C % reset --hard").denies, flags)
        for cmd in ("xargs -0P 4 grep rm", "xargs -0n 1 grep rm", "xargs -0rP4 grep rm"):
            look = self.read(cmd, self.plain)
            self.assertFalse(look.denies or look.dangerous, cmd)
        self.assertTrue(self.read("xargs -0P 4 rm", self.plain).denies)

    def test_execdir_runs_git_somewhere_else(self) -> None:
        for flag in ("-execdir", "-okdir"):
            for sub, denied in (("reset --hard", True), ("checkout .", True), ("status", False), ("pull", False)):
                cmd = f"find . -name .git {flag} git {sub} " + r"\;"
                look = self.read(cmd, self.plain)
                self.assertEqual((bool(look.denies), look.cwds), (denied, [self.plain]), cmd)
                look = self.read(cmd)
                self.assertFalse(look.denies, cmd)
        self.assertFalse(self.read(r"find . -execdir git reset --hard \; ; git -C ~/repo reset --hard").denies)

    def test_execdir_starts_where_find_looks(self) -> None:
        other = os.path.join(self.home, "other")
        write(os.path.join(other, ".git", "HEAD"))
        for flag in ("-execdir", "-okdir"):
            for where in ("..", ". ..", "~/other ~/plain", '"$UNKNOWN"', '. "$UNKNOWN"'):
                cmd = f"find {where} -name .git {flag} git reset --hard " + r"\;"
                look = self.read(cmd)
                self.assertTrue(look.denies, cmd)
                self.assertEqual(look.cwds, [self.repo], cmd)
            for cwd in (self.repo, self.plain):
                look = self.read(f"find ../other {flag} git reset --hard " + r"\;", cwd)
                self.assertFalse(look.denies, cwd)
                self.assertIn(other, look.roots, cwd)

    def test_an_unreadable_delete_after_an_unknown_cd(self) -> None:
        cmd = '''cd "$UNKNOWN" && sh -c "rm 'x"'''
        self.assertTrue(self.read(cmd).denies)
        self.assertTrue(self.read("rm 'x", self.plain).denies)
        self.assertFalse(self.read("rm 'x").denies)

    def test_push_refspecs_are_resolved_before_selecting_branches(self) -> None:
        with mock.patch.object(push, "git_out", return_value="main"):
            for cmd, expected in (('B=topic; git push origin "+$B"', ["topic"]),
                                  ('git push origin ":$UNKNOWN"', None),
                                  ('git push origin "+$(git branch --show-current)"', None)):
                root, args = self.read(cmd).pushes[0]
                self.assertEqual(push.where_to(root, args), ("origin", expected), cmd)


class TestQuick(unittest.TestCase):
    def test_keep_quoted_arguments_together(self) -> None:
        for cmd in ('git -C "/x/my log dir" reset --hard', 'git push origin "+main"', 'git push origin ":$B"',
                    'git push "--force" origin main', 'git push --force -o "ci --dry-run" origin main',
                    "find . -name notes.txt '-delete'", "sed '-i' '' '1,$d' x", "git status '"):
            self.assertFalse(quick.harmless(cmd), cmd)
        for cmd in ("find . -name '*.py'", "git status", 'grep "foo" bar.py', 'git -C "/x/my log dir" status'):
            self.assertTrue(quick.harmless(cmd), cmd)

    def test_quoted_and_escaped_parentheses_and_dollars(self) -> None:
        for cmd in ("grep 'foo$' f", 'grep "foo(" f', 'grep "foo()" f', 'git log --format="%an (%ae)"',
                    r"find . \( -name '*.py' -o -name '*.js' \)", "(cd src && ls)", "cd a && (git status; ls 2>&1) | head"):
            self.assertTrue(quick.harmless(cmd), cmd)
        for cmd in ("(rm x)", "ls; (rm x)", "ls && (cd a; rm b)", "cat a | (xargs rm)", "grep 'x$' f; rm a", 'grep "foo(" f; rm x',
                    r"find . \( -name a \) -delete", "ls $(rm x)", "echo $'a\\'b'; rm x",
                    "open(){ rm x; }", "ls () rm x; ls", "ls() rm x; ls", "cat =(rm x)", "ls *(e:'rm x':)"):
            self.assertFalse(quick.harmless(cmd), cmd)

    def test_dollar_quotes_that_spell_a_flag(self) -> None:
        for cmd in ("find . -type f -name '*.tmp' -$'delete'", "git push origin $'+main'", 'find . -$"delete"',
                    "find . $'-delete'", r"""find . -name \" $'-delete' -name \" """, r"find . -name \' -$'delete'"):
            self.assertFalse(quick.harmless(cmd), cmd)
        for cmd in ("grep 'foo$' src", 'grep "foo$" src', "grep 'a $' src", """grep "x$'" src"""):
            self.assertTrue(quick.harmless(cmd), cmd)

    def test_snippets_that_can_write(self) -> None:
        for code in ("from pathlib import Path; Path('a').replace(Path('out','b'))",
                     "from pathlib import Path; f = Path('b').open; f('w')",
                     "from pathlib import Path; f = Path('b').replace; f('c')",
                     "import json; json.dump ({}, stream)"):
            self.assertFalse(quick.snippet_only_reads("python3", ["-c", code], []), code)
        for code in ("require('fs').open ('x','w',cb)", "const f = require('fs').open; f('x','w',cb)",
                     "const log = require('fs').openSync; log('x','w')",
                     "require('fs').readFileSync('x', {flag: 'w'})", "require('fs').chown ('x',1,1,cb)"):
            self.assertFalse(quick.snippet_only_reads("node", ["-e", code], []), code)
        self.assertTrue(quick.snippet_only_reads("python3", ["-c", "print('a'.replace('a','b'))"], []))
        self.assertTrue(quick.snippet_only_reads("node", ["-e", "console.log(require ('fs').readFileSync ('x'))"], []))

    def test_awk_can_run_commands(self) -> None:
        for name in ("awk", "gawk", "mawk"):
            for arg in ('{print "rm "$0 | "sh"}', 'BEGIN{"rm notes"|getline}'):
                self.assertFalse(quick.reads_only(name, [arg]))
                self.assertFalse(quick.harmless(f"{name} '{arg}'"))
            self.assertTrue(quick.reads_only(name, ["a || b"]))

    def test_sed_writes(self) -> None:
        for cmd in ("sed -I '' '1,$d' x", "sed -n 'w /abs/path' x"):
            self.assertFalse(quick.harmless(cmd), cmd)
        self.assertFalse(quick.reads_only("sed", ["-n", "w /abs/path"]))

    def test_fd_duplicates_and_function_definitions(self) -> None:
        for cmd in ("git status 2>&1", "ls 2>&1 | head", "ls >&2"):
            self.assertTrue(quick.harmless(cmd), cmd)
        for cmd in ("ls >&1.txt", "test() { rm notes; }; test", "ls () (rm notes); ls"):
            self.assertFalse(quick.harmless(cmd), cmd)

    @mock.patch.object(push, "git_out", return_value="main")
    def test_only_pushes_affecting_branches_look_them_up(self, _git_out: mock.Mock) -> None:
        for args in (["origin", ":refs/tags/v1"], ["--delete", "origin", "refs/tags/v1"],
                     ["-f", "origin", "refs/tags/v1"]):
            self.assertEqual(push.where_to(".", args), ("origin", []))
            with mock.patch.object(push, "addresses") as addresses:
                push.remember(mock.Mock(), ".", args)
                addresses.assert_not_called()
        for ref in (":", "", "+refs/heads/*:refs/heads/*", "+*"):
            self.assertEqual(push.where_to(".", ["origin", "main", ref]), ("origin", None))
        self.assertEqual(push.where_to(".", ["origin", "main", ":refs/tags/v1"]), ("origin", ["main"]))
