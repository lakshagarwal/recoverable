"""
The fast path: recognises commands that only read, so the hook can step aside in about 20 ms.
"""

from __future__ import annotations

import os
import re
import time

# Commands that only read. Everything else is assumed to be able to change files.
READ_ONLY = {
    "ls", "cat", "head", "tail", "grep", "egrep", "fgrep", "rg", "ag", "wc", "sort", "uniq", "cut", "tr", "echo",
    "printf", "pwd", "which", "type", "file", "stat", "du", "df", "whoami", "id", "uname", "ps", "jq", "diff", "cmp",
    "tree", "basename", "dirname", "realpath", "readlink", "true", "false", "test", "[", "[[", "sleep", "date", "seq",
    "printenv", "nl", "less", "more", "md5", "shasum", "sha256sum", "column", "comm", "bat", "wait", "exit",
    "return", "set", "shopt", "setopt", "alias", "hash", "ulimit", "umask", "kill", "pgrep", "lsof", "ping", "dig",
    "host", "nslookup", "break", "continue", ":", "let", "mkdir", "touch", "chmod", "open", "say", "top", "uptime",
    "ssh", "pkill", "launchctl", "pdfinfo", "strings", "paste", "od", "sw_vers", "ffprobe", "tput", "nm", "otool",
}
GIT_READ_ONLY = {
    "status", "diff", "log", "show", "rev-parse", "rev-list", "ls-files", "ls-tree", "ls-remote", "cat-file", "blame",
    "grep", "describe", "for-each-ref", "show-ref", "symbolic-ref", "merge-base", "shortlog", "reflog", "config",
    "check-ignore", "diff-tree", "diff-index", "diff-files", "name-rev", "cherry", "range-diff", "whatchanged", "version",
    "help", "merge-tree", "count-objects", "var", "remote", "push", "archive", "clone", "init", "add", "tag",
}
# Tools whose first word (or first two) says that they only look. Flags in front of it could hide anything.
READ_TOOLS = {"docker": {"ps", "images", "logs", "inspect"}, "npm": {"ls", "view", "outdated", "whoami"},
              "kubectl": {"get", "describe", "logs"}, "gh": {"api", "search", "status"}}
READ_ACTIONS = {"gh": {"view", "list", "diff", "checks", "status", "watch"}, "aws": {"ls", "describe", "get-caller-identity"}}


# Anything in a snippet of Python or JavaScript that could change files, however indirectly.
CODE_WRITES = re.compile(
    r"\brm\w*\s*\(|\bcp\w*\s*\(|link|chmod|\.replace\s*\([^,]*\)|writ|remov|unlink|renam|rmtree|rmdir|shutil|subprocess|popen|system|spawn|exec|eval|save|dump\s*\(|to_\w+\s*\(|mkdir|touch|"
    r"trunc|copy|move|\brm\b|\bdel\b|delete|sqlite|connect|os\.replace|extract|download|__import__|importlib|"
    r"open\s*\([^)]*,\s*(?!encoding|errors|newline|(?:mode\s*=\s*)?['\"]r[bt]?['\"])|child_process|require\s*\(\s*['\"][./]|\.main\s*\(", re.I)
CODE = re.compile(r"(?:python|node)[\d.]*$")


KNOWN_MODULES = {
    "json", "sys", "os", "re", "math", "csv", "collections", "datetime", "time", "glob", "pathlib", "itertools", "statistics",
    "urllib", "base64", "hashlib", "string", "textwrap", "random", "functools", "typing", "decimal", "ast", "html", "struct",
    "difflib", "fractions", "operator", "zoneinfo", "calendar", "unicodedata", "tomllib"}
OS_READS = {"path", "environ", "getcwd", "listdir", "walk", "stat", "lstat", "scandir", "sep", "getenv", "name", "linesep",
            "getpid", "cpu_count", "readlink", "fsdecode", "fsencode", "access", "R_OK", "F_OK"}
INDIRECT = {"getattr", "setattr", "globals", "locals", "vars", "compile", "breakpoint", "modules", "builtins", "urlretrieve",
            "__builtins__", "__dict__", "__getattribute__", "attrgetter", "methodcaller"}


def snippet_only_reads(name: str, args: list[str], bodies: list[str]) -> bool:
    """True for `python3 -c '...'` and `python3 - <<EOF` when the code surely just reads and prints."""
    if not CODE.match(name):
        return False
    flag = next((k for k, a in enumerate(args) if a in ("-c", "-e")), len(args))
    if any(not a.startswith("-") or a.startswith("-m") for a in args[:flag]):
        return False  # it runs a script or a module
    snippets = args[flag + 1:flag + 2] or bodies
    return bool(snippets) and all((_node_reads if name.startswith("node") else _python_reads)(s) for s in snippets)


def _node_reads(code: str) -> bool:
    calls = re.findall(r"(?<![\w$])([\w$]+)\s*\(", code)
    if len(calls) != code.count("("):  # computed or indirect calls
        return False
    methods = set(calls) | set(re.findall(r"\b\w+(?:Sync|Stream)\b", code))
    modules = re.findall(r"require\s*\(\s*['\"](?:node:)?([^'\"]+)['\"]\s*\)", code)
    return (methods <= {"require", "log", "parse", "stringify", "cwd", "join", "resolve", "toString", "split", "trim",
                        "readFileSync", "existsSync", "readdirSync", "statSync", "createReadStream"}
            and set(modules) <= {"fs", "path", "os", "util", "url", "crypto", "assert"} and len(modules) == code.count("require")
            and not CODE_WRITES.search(code) and not re.search(r"promises|import\b|process\.(?!argv|env|stdin|cwd|version)", code)
            and not re.search(r"\b(?:open|flags?)\b|\bfs\s*\[|[\\\x60]", code))


def _python_reads(code: str) -> bool:
    if CODE_WRITES.search(code):
        return False
    import ast
    import warnings
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # about the agent's code, not ours to print
            nodes = list(ast.walk(ast.parse(code)))
    except (SyntaxError, ValueError, RecursionError):
        return False
    called = {id(n.func) for n in nodes if isinstance(n, ast.Call)}
    for n in nodes:
        if isinstance(n, ast.Import):
            if any(a.name.split(".")[0] not in KNOWN_MODULES or a.asname and a.name == "os" for a in n.names):
                return False
        elif isinstance(n, ast.ImportFrom):
            names = {a.name for a in n.names}
            if n.level or (n.module or "").split(".")[0] not in KNOWN_MODULES or names & (INDIRECT | {"*"}):
                return False
            if n.module == "os" and not names <= OS_READS:
                return False
        elif isinstance(n, ast.Attribute):
            if n.attr in ("open", "replace") and id(n) not in called:
                return False
            if n.attr in INDIRECT or isinstance(n.value, ast.Name) and n.value.id == "os" and n.attr not in OS_READS:
                return False
        elif isinstance(n, ast.Name) and n.id in INDIRECT:
            return False
        elif isinstance(n, ast.Call):
            if isinstance(n.func, ast.Attribute) and n.func.attr == "replace" and len(n.args) + len(n.keywords) == 1:
                return False
            opens = isinstance(n.func, ast.Name) and n.func.id == "open"
            if opens or isinstance(n.func, ast.Attribute) and n.func.attr == "open":
                modes = [*n.args[1 if opens else 0:], *(k.value for k in n.keywords if k.arg not in ("encoding", "errors", "newline"))]
                if any(not isinstance(m, ast.Constant) or m.value not in ("r", "rb", "rt") for m in modes):
                    return False
    # `open` under another name, passed along or renamed, can't be followed.
    return not any(isinstance(n, ast.Name) and n.id in ("open", "os") and id(n) not in called
                   and not (n.id == "os" and any(isinstance(m, ast.Attribute) and m.value is n for m in nodes)) for n in nodes)


def harmless(cmd: str) -> bool:
    """Quick yes for lines made only of commands that read. Anything unclear gets the full look."""
    if re.search(r"[`]|\$\(|<\(|<<|\bfunction\b|\\[;&|\n]", cmd):
        return False
    # Outside quotes, parentheses only group commands or, escaped, belong to `find`. Anything else could be a function,
    # or one of the ways zsh runs a command inside a word, such as =(...). $'...' there can spell any word.
    if re.search(r"\(\s*\)|[^\s(;&|!\\]\(|\$['\"]", re.sub(r"""\\.|'[^']*'|"(?:\\.|[^"\\])*\"""", "''", cmd)):
        return False
    cmd = re.sub(r"\d*>&\d+(?=[\s;&|)]|$)", " ", cmd)
    if re.search(r">(?!\s*/dev/null(?:[\s;&|)]|$))", cmd):
        return False
    for part in re.split(r"[;&|\n]+", cmd):
        part = re.sub(r"^[\s(]+|(?<!\\)[\s)]+$", "", part)
        if re.search(r"""['"\\]""", part):
            import shlex
            try:
                words = shlex.split(part)
            except ValueError:  # includes splitting at a separator inside quotes
                return False
        else:
            words = part.split()
        while words and (words[0] == "env" or words[0] in ("!", "{", "}", "then", "do", "done", "fi", "else") or re.match(r"\w+=", words[0])):
            words.pop(0)
        if words and not reads_only(os.path.basename(words[0]), words[1:]):
            return False
    return True


def state_dir(home: str = "~") -> str:
    env = os.environ.get("RECOVERABLE_HOME")
    return os.path.abspath(os.path.expanduser(env)) if env else os.path.expanduser(os.path.join(home, ".local/state/recoverable"))


def count(agent: str, what: str, items: int = 0, *, where: str = "") -> None:
    """Add one line to a local tally for `recoverable stats`: a date, an agent and a word, never a command or a path."""
    try:
        path = where or state_dir()
        os.makedirs(path, mode=0o700, exist_ok=True)
        fd = os.open(os.path.join(path, "stats.log"), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, f"{time.strftime('%Y-%m-%d')} {agent or 'other'} {what} 1 {items}\n".encode())
        finally:
            os.close(fd)
    except OSError:
        pass


def replaces_remote(args: list[str]) -> bool:
    """Can this `git push` drop commits from the remote? An ordinary push can't."""
    if any(a == "--dry-run" or re.match(r"-[a-np-zA-Z]*n", a) for a in args):
        return False
    return any(a.startswith(("+", ":", "--force", "--mirror", "--delete", "--prune"))
               or re.match(r"-[a-zA-Z]*[fd]", a) for a in args)


def reads_only(name: str, args: list[str]) -> bool:
    if name in ("cd", "pushd", "popd"):
        return True
    if name == "git":
        i = 0
        while i < len(args) and args[i].startswith("-"):
            i += 2 if args[i] in ("-C", "-c") else 1
        sub, rest = (args[i] if i < len(args) else "help"), args[i + 1:]
        if sub == "reflog":
            return "expire" not in rest and "delete" not in rest
        if sub in ("stash", "worktree"):
            return rest[:1] in (["list"], ["show"])
        if sub == "branch":
            return all(x.startswith("-") and x in ("-a", "-r", "-v", "-vv", "--list", "--show-current", "--all") for x in rest)
        if sub == "fetch":
            return not any(":" in x or x.startswith("+") for x in rest)
        if sub == "push":
            return not replaces_remote(rest)
        return sub in GIT_READ_ONLY and not any(a.startswith("--output") or sub == "archive" and a.startswith("-o") for a in rest)
    if name == "find":
        return not any(a in ("-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprint0", "-fprintf", "-fls",
                             "-x", "-X", "--exec", "--exec-batch") for a in args)
    if name == "sort":
        return not any(a.startswith("--o") or re.match(r"-[a-zA-Z]*o", a) for a in args)
    if name in ("uniq", "tree", "od"):
        return "-o" not in args and len([a for a in args if not a.startswith("-")]) < 2
    if name in ("awk", "gawk", "mawk"):
        return not any(re.search(r">|system|inplace|(?<!\|)\|(?!\|)", a) for a in args)
    if name == "sed":
        return not any(re.match(r"-[a-zA-Z]*[iI]|--in-place", a) for a in args) and not re.search(
            r"(?:^|[\s;{}/\d$'\"])w\s+\S", " ".join(args))  # sed's own "write to a file"
    if name in READ_TOOLS or name in READ_ACTIONS:
        second = args[1] if len(args) > 1 and not args[0].startswith("-") else ""
        return args[:1] != [] and args[0] in READ_TOOLS.get(name, ()) or (
            re.sub(r"-.*", "", second) if name == "aws" and second.startswith("describe-") else second) in READ_ACTIONS.get(name, ())
    return name in READ_ONLY
