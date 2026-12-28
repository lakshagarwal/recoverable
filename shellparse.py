"""
A small, forgiving shell tokenizer: enough bash/zsh syntax to see which simple
commands a line runs, with which words, in which order. It never executes anything.
"""

from __future__ import annotations

import re
from typing import Any


class ParseError(Exception):
    pass


REDIR = re.compile(r"(?:\d+|&)?(?:<<<|<<-|<<|>>|>\||>&|<&|<>|>|<)")
NAME = re.compile(r"[A-Za-z_]\w*")
HEREDOC = re.compile(r"<<(-?)[ \t]*(?:'([^'\n]+)'|\"([^\"\n]+)\"|\\?([A-Za-z_][\w.-]*))")


def _skip_heredocs(s: str, i: int, pending: list[tuple[str, bool]]) -> int:
    """`i` is just after a newline: skip the bodies of `pending` heredocs."""
    for delim, strip in pending:
        while i < len(s):
            j = s.find("\n", i)
            line = s[i:] if j < 0 else s[i:j]
            i = len(s) if j < 0 else j + 1
            text = line.lstrip("\t") if strip else line
            if text == delim:
                break
            if text.startswith(delim) and text[len(delim):].lstrip()[:1] == ")":
                i -= len(line) - line.index(delim) - len(delim) + (0 if j < 0 else 1)
                break
    return i


def find_close_paren(s: str, i: int) -> int:
    depth, n = 1, len(s)
    pending: list[tuple[str, bool]] = []
    while i < n:
        c = s[i]
        if c == "<" and s.startswith("<<", i) and not s.startswith("<<<", i):
            m = HEREDOC.match(s, i)
            if m:
                pending.append((m.group(2) or m.group(3) or m.group(4), bool(m.group(1))))
                i = m.end()
                continue
        elif c == "<" and s.startswith("<<<", i):
            i += 3
            continue
        if c == "\n" and pending:
            i = _skip_heredocs(s, i + 1, pending)
            pending = []
            continue
        if c == "#" and (i == 0 or s[i - 1] in " \t\n;&|("):
            j = s.find("\n", i)
            i = n if j < 0 else j
            continue
        if c == "\\":
            i += 2
            continue
        if c == "'":
            ansi = i > 0 and s[i - 1] == "$"
            j = i + 1
            while j < n and s[j] != "'":
                j += 2 if ansi and s[j] == "\\" else 1
            if j >= n:
                raise ParseError("unclosed '")
            i = j + 1
            continue
        if c == '"':
            i = skip_dq(s, i + 1)
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise ParseError("unclosed (")


def skip_dq(s: str, i: int) -> int:
    while i < len(s):
        c = s[i]
        if c == "\\":
            i += 2
            continue
        if c == '"':
            return i + 1
        if c == "$" and s[i + 1:i + 2] == "(":
            i = find_close_paren(s, i + 2) + 1
            continue
        i += 1
    raise ParseError('unclosed "')


def heredoc_substs(body: str) -> list[str]:
    """Extract `$(...)` and `` `...` `` command substitutions from an unquoted heredoc."""
    out: list[str] = []
    i, n = 0, len(body)
    while i < n:
        c = body[i]
        if c == "\\" and i + 1 < n:
            i += 2
            continue
        if c == "$" and body[i + 1:i + 2] == "(":
            try:
                j = find_close_paren(body, i + 2)
                inner = body[i + 2:j]
                if not inner.startswith("("):
                    out.append(inner)
                i = j + 1
                continue
            except ParseError:
                return out
        if c == "`":
            j = i + 1
            while j < n and body[j] != "`":
                j += 2 if body[j] == "\\" else 1
            if j < n:
                out.append(body[i + 1:j])
                i = j + 1
                continue
        i += 1
    return out


LEADS = {"if", "then", "else", "elif", "while", "until", "do", "!", "{", "time"}


def _is_group(st: dict[str, Any], s: str, i: int) -> bool:
    if s[i + 1:i + 2] == ")":
        return False  # f() { ... }
    if s.startswith("((", i) or st["word"] is not None:
        return True
    words = ["".join(seg[1] for seg in w["segs"]) for w in st["cmd"]]
    return bool([x for x in words if x not in LEADS]) and words[0] != "case"


def tokenize(s: str) -> tuple[list[dict[str, Any]], dict[int, list[tuple[str, bool]]]]:
    """Split a shell command into simple command records.
    Each command record is {"words", "out_redirs" (truncating only), "seps" (every separator since
    the previous command, parentheses included), "sep_after", "substs", "herestrings"}.
    Heredocs map cmd index -> list of (body, quoted_delim).
    """
    n = len(s)
    cmds: list[dict[str, Any]] = []
    heredocs: dict[int, list[tuple[str, bool]]] = {}
    pending: list[tuple[str, bool, bool, int]] = []
    st: dict[str, Any] = {
        "cmd": [], "word": None, "drop": None, "out_redirs": [],
        "seps": [], "substs": [], "herestrings": [],
    }

    def word() -> dict[str, Any]:
        if st["word"] is None:
            st["word"] = {
                "segs": [], "glob": False, "tilde": False, "brace": False, "quoted": False,
            }
        return st["word"]

    def end_word() -> None:
        w = st["word"]
        if w is None:
            return
        d = st["drop"]
        if d in ("heredoc", "heredoc-"):
            delim = "".join(v for k, v, *_ in w["segs"] if k == "lit")
            pending.append((delim, d == "heredoc-", bool(w["quoted"]), len(cmds)))
        elif d == "herestring":
            st["herestrings"].append(w)
        elif d == "out-redir":
            st["out_redirs"].append(w)
        elif d != "redir":
            st["cmd"].append(w)
        st["word"], st["drop"] = None, None

    def end_cmd(next_sep: str = "") -> None:
        end_word()
        if st["cmd"] or st["substs"] or st["herestrings"] or st["out_redirs"]:
            cmds.append({
                "words": st["cmd"],
                "out_redirs": st["out_redirs"],
                "seps": st["seps"],
                "sep_after": next_sep,
                "substs": st["substs"],
                "herestrings": st["herestrings"],
            })
            st["seps"] = []
        if next_sep:
            st["seps"].append(next_sep)
        st["cmd"] = []
        st["out_redirs"] = []
        st["substs"] = []
        st["herestrings"] = []

    def dollar(i: int, w: dict[str, Any], *, in_dq: bool = False) -> int:
        nx = s[i + 1:i + 2]
        if nx == "(":
            j = find_close_paren(s, i + 2)
            inner = s[i + 2:j]
            if inner.startswith("("):
                w["segs"].append(("unk", s[i:j + 1], in_dq))
            else:
                st["substs"].append(inner)
                w["segs"].append(("subst", inner, in_dq))
            return j + 1
        if nx == "{":
            j = s.find("}", i + 2)
            if j < 0:
                raise ParseError("unclosed ${")
            name = s[i + 2:j]
            w["segs"].append(("var", name, in_dq) if NAME.fullmatch(name) else ("unk", s[i:j + 1], in_dq))
            return j + 1
        m = NAME.match(s, i + 1)
        if m:
            w["segs"].append(("var", m.group(0), in_dq))
            return m.end()
        if nx and nx in "0123456789@*#?$!-":
            w["segs"].append(("unk", s[i:i + 2], in_dq))
            return i + 2
        if nx == "'" and not in_dq:
            j = i + 2
            while j < n and s[j] != "'":
                j += 2 if s[j] == "\\" else 1
            if j >= n:
                raise ParseError("unclosed $'")
            w["quoted"] = True
            w["segs"].append(("lit", s[i + 2:j], True))
            return j + 1
        w["segs"].append(("lit", "$", in_dq))
        return i + 1

    def backtick(i: int, w: dict[str, Any], *, in_dq: bool = False) -> int:
        j = i + 1
        while j < n and s[j] != "`":
            j += 2 if s[j] == "\\" else 1
        if j >= n:
            raise ParseError("unclosed `")
        inner = s[i + 1:j]
        st["substs"].append(inner)
        w["segs"].append(("subst", inner, in_dq))
        return j + 1

    def dq(i: int, w: dict[str, Any]) -> int:
        w["quoted"] = True
        buf: list[str] = []
        while i < n:
            c = s[i]
            if c == "\\" and i + 1 < n:
                nx = s[i + 1]
                if nx in '$`"\\':
                    buf.append(nx)
                    i += 2
                    continue
                if nx == "\n":
                    i += 2
                    continue
            if c == '"':
                w["segs"].append(("lit", "".join(buf), True))
                return i + 1
            if c in "$`":
                if buf:
                    w["segs"].append(("lit", "".join(buf), True))
                    buf = []
                i = dollar(i, w, in_dq=True) if c == "$" else backtick(i, w, in_dq=True)
                continue
            buf.append(c)
            i += 1
        raise ParseError('unclosed "')

    i = 0
    while i < n:
        c = s[i]
        if c == "\\":
            if s[i + 1:i + 2] == "\n":
                i += 2
                continue
            w = word()
            w["quoted"] = True
            w["segs"].append(("lit", s[i + 1:i + 2], True))
            i += 2
            continue
        if c == "'":
            j = s.find("'", i + 1)
            if j < 0:
                raise ParseError("unclosed '")
            w = word()
            w["quoted"] = True
            w["segs"].append(("lit", s[i + 1:j], True))
            i = j + 1
            continue
        if c == '"':
            i = dq(i + 1, word())
            continue
        if c == "$":
            i = dollar(i, word(), in_dq=False)
            continue
        if c == "`":
            i = backtick(i, word(), in_dq=False)
            continue
        if c == "#" and st["word"] is None:
            j = s.find("\n", i)
            i = n if j < 0 else j
            continue
        if c == "\n":
            end_cmd("\n")
            i += 1
            for delim, strip, quoted_delim, idx in pending:
                body: list[str] = []
                while i < n:
                    j = s.find("\n", i)
                    line = s[i:] if j < 0 else s[i:j]
                    i = n if j < 0 else j + 1
                    if (line.lstrip("\t") if strip else line) == delim:
                        break
                    body.append(line)
                heredocs.setdefault(idx, []).append(("\n".join(body), quoted_delim))
            del pending[:]
            continue
        if c in " \t\r":
            end_word()
            i += 1
            continue
        if c in "<>" or (c.isdigit() and st["word"] is None) or (c == "&" and s[i + 1:i + 2] == ">"):
            m = REDIR.match(s, i)
            if m:
                end_word()
                op = m.group(0)
                i = m.end()
                is_out = ">" in op and not op.endswith("<") and not op.endswith(">>")
                if op.endswith("<<<"):
                    st["drop"] = "herestring"
                elif op.endswith("<<") or op.endswith("<<-"):
                    st["drop"] = "heredoc-" if op.endswith("-") else "heredoc"
                elif op.endswith("&"):
                    mm = re.match(r"\s*(\d+|-)(?=[\s;&|)]|$)", s[i:])
                    if mm:
                        i += mm.end()
                    else:
                        st["drop"] = "out-redir" if is_out else "redir"
                else:
                    st["drop"] = "out-redir" if is_out else "redir"
                continue
        if c == "(" and _is_group(st, s, i):
            # zsh/extglob patterns, arrays and (( )): part of a word, not a subshell
            j = find_close_paren(s, i + 1)
            w = word()
            w["segs"].append(("unk", s[i:j + 1], False))
            i = j + 1
            continue
        if c in ";&|()":
            sep = s[i:i + 2] if s[i:i + 2] in ("&&", "||", "|&", ";;") else c
            i += len(sep)
            end_cmd(sep)
            continue
        w = word()
        if c == "~" and not w["segs"]:
            w["tilde"] = True
        if c in "*?[":
            w["glob"] = True
        if c in "{}":
            w["brace"] = True
        w["segs"].append(("lit", c, False))
        i += 1
    end_cmd()
    if st["seps"] and cmds:  # `( ... ) &`: a separator with nothing after it
        cmds.append({"words": [], "out_redirs": [], "seps": st["seps"], "sep_after": "", "substs": [], "herestrings": []})
    return cmds, heredocs
