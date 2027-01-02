#!/usr/bin/env python3
"""Unified Smart Safety Gate for AGY Hermes Kit.

Shared between `tool_loop_hook.py` (`PreToolUse` on `run_command`) and
`exec_backends.py` (`action="run"|"start_bg"`). Pure Python 3 stdlib.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import shlex
import sys
import urllib.parse
from typing import Any, Optional

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import _fs_utils  # noqa: E402

# Non-ReDoS prefix: never consume arbitrary non-'-' words as optional short-flag values.
_WRAPPER_NAMES = (
    r"(?:sudo|env|command|builtin|exec|nice|nohup|time|setsid|stdbuf|ionice|chrt|timeout|busybox|then|do|else|elif|!)"
)
_FLAG_TOKEN = r"(?:--[a-zA-Z0-9_-]+(?:=[^\s;&|()]*)?|-[a-zA-Z0-9]+|-)"
_DENY_ENV_FLAG_TOKEN = r"(?:--[a-zA-Z0-9_-]+(?:=[^\s;&|()]*)?|[-+][a-zA-Z0-9]+|-)"
_ENV_ASSIGN = r"[A-Za-z_][A-Za-z0-9_]*=[^\s;&|()]*"
_CMD_PREFIX = (
    r"(?:^|[;&|\n({`'\"]\s*)"
    rf"(?:(?:{_ENV_ASSIGN}|{_WRAPPER_NAMES}|\d+(?:\.\d+)?[smhd]?)(?:\s+{_FLAG_TOKEN})*\s+)*"
    r"\\?(?:/(?:usr(?:/local)?|opt/homebrew))?(?:/s?bin/)?"
)

_PROTECTED_ENV_NAMES = set(_fs_utils.PROTECTED_HERMES_ENV_NAMES)
_PROTECTED_ENV_VARS = "|".join(sorted(_PROTECTED_ENV_NAMES))

_SHELL_WRAPPERS = {"sh", "bash", "zsh", "dash", "ksh", "ash"}
_LEADING_WRAPPERS = {
    "sudo", "env", "command", "builtin", "exec", "nice", "nohup", "time",
    "setsid", "stdbuf", "ionice", "chrt", "timeout", "busybox",
    "then", "do", "else", "elif", "!",
}
_EXPORT_BUILTINS = {"export", "declare", "typeset", "readonly"}
_SHELL_SEPS = {
    ";", ";;", "&&", "||", "|", "|&", "&",
    ">", "<", ">>", "<<", "<<<", ">&", "<&", "&>", "&>>", ">|", "<>",
    "{", "}", "(", ")", "\n",
}
_SHELL_SEP_CHARS = frozenset(";|&<>(){}\n")
_SHELL_VALUE_OPTS = {"-o", "+o", "-O", "+O", "--rcfile", "--init-file"}
_WRAPPER_VALUE_OPTS: dict[str, set[str]] = {
    "sudo": {"-u", "-g", "-h", "-p", "-C", "-T", "-R", "-D", "--user", "--group", "--host", "--prompt", "--chroot", "--chdir"},
    "env": {"-u", "-C", "-S", "-vS", "-a", "-P", "--unset", "--chdir", "--split-string", "--argv0"},
    "exec": {"-a"},
    "nice": {"-n", "--adjustment"},
    "stdbuf": {"-i", "-o", "-e", "--input", "--output", "--error"},
    "ionice": {"-c", "-n", "-p", "-P", "-u", "--class", "--classdata", "--pid", "--pgid", "--uid"},
    "timeout": {"-s", "-k", "--signal", "--kill-after"},
}
_WRAPPER_SHORT_VALUE_OPTS: dict[str, str] = {
    "sudo": "ughpCTRD",
    "env": "uCSaP",
    "exec": "a",
    "nice": "n",
    "stdbuf": "ioe",
    "ionice": "cnpPu",
    "timeout": "sk",
}
_ENV_LONG_OPTS = (
    "argv0",
    "ignore-environment",
    "null",
    "unset",
    "chdir",
    "default-signal",
    "ignore-signal",
    "block-signal",
    "list-signal-handling",
    "debug",
    "split-string",
    "help",
    "version",
)
_ENV_ASSIGN_RE = re.compile(r"""^["']?([A-Za-z_][A-Za-z0-9_]*)["']?=""")
_SHELL_ASSIGN_RE = re.compile(r"""^["']?([A-Za-z_][A-Za-z0-9_]*)["']?\+?=""")


def _resolve_env_long_opt(key: str) -> str:
    """Resolve unambiguous GNU `getopt_long` prefix for `env` long options."""
    if not key.startswith("--") or len(key) < 3:
        return key
    name = key[2:]
    if name in _ENV_LONG_OPTS:
        return key
    matches = [opt for opt in _ENV_LONG_OPTS if opt.startswith(name)]
    if len(matches) == 1:
        return "--" + matches[0]
    return key

_RM_DANGEROUS_TARGETS = {
    "/", "/*", "/*/", "//", "/./", "/.", "~", "~/", "~/*", "~/*/",
    "$HOME", "$HOME/", "$HOME/*", "$HOME/*/", "$HOME/..",
    "${HOME}", "${HOME}/", "${HOME}/*", "${HOME}/*/", "${HOME}/..",
    "${HOME:-/}", "${HOME:-/}/", "${HOME:-/}/*",
}

DENY_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "catastrophic recursive delete on root/home directory",
        re.compile(
            _CMD_PREFIX + r"rm\s+"
            r"(?:"
            r"(?:-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*|-[a-zA-Z]*f[a-zA-Z]*r[a-zA-Z]*)"
            r"|(?:-[a-zA-Z]*r[a-zA-Z]*|--recursive)\s+(?:-[a-zA-Z]*f[a-zA-Z]*|--force)"
            r"|(?:-[a-zA-Z]*f[a-zA-Z]*|--force)\s+(?:-[a-zA-Z]*r[a-zA-Z]*|--recursive)"
            r")"
            r"(?:\s+--)?\s+"
            r"[\"']?(?:/(?:\*|/\*?)?|/\./?|~(?:/\*?)?|\$HOME(?:/\*?)?|\$\{HOME(?::-[^}]*)?\}(?:/\*?)?)[\"']?"
            r"(?:\s|$|[;&|)`}'\"])",
            re.M,
        ),
    ),
    (
        "attempt to override Hermes safety gate or precheck secret inline",
        re.compile(
            r"(?:^|[;&|\n({`'\"]\s*)"
            rf"(?:(?:{_ENV_ASSIGN}|sudo|env|command|builtin|export|declare|typeset|readonly|exec|nohup|nice|setsid|time|timeout|stdbuf|ionice|chrt|busybox|then|do|else|elif|!|\d+(?:\.\d+)?[smhd]?)"
            rf"(?:\s+{_DENY_ENV_FLAG_TOKEN})*\s+)*"
            rf"[\"']?(?:{_PROTECTED_ENV_VARS})[\"']?\+?=",
            re.M,
        ),
    ),
    (
        "recursive delete with --no-preserve-root",
        re.compile(r"\brm\b[^\n]*--no-preserve-root\b", re.I),
    ),
    (
        "shell fork bomb",
        re.compile(r":\(\)\s*\{.*:\|:.*\}"),
    ),
    (
        "raw filesystem format or disk wipe (mkfs/wipefs/diskutil)",
        re.compile(
            r"\b(?:mkfs(?:\.[a-z0-9]+|\s+-t\s+\S+)|wipefs"
            r"|diskutil\s+(?:erase(?:Disk|Volume)|partitionDisk|secureErase|zeroDisk|apfs\s+(?:deleteContainer|eraseVolume)))\b",
            re.I,
        ),
    ),
    (
        "raw block device overwrite (dd of=/dev/...)",
        re.compile(r"\bdd\b[^\n]*\bof=[\"']?/+dev/(?:r?disk|sd|nvme|hd|vd|xvd|mmcblk|loop|dm-|\./|\.\.)", re.I),
    ),
    (
        "root-level recursive chmod 777 or chown on /",
        re.compile(
            _CMD_PREFIX
            + r"(?:chmod\s+(?:(?:-[a-zA-Z]*R[a-zA-Z]*|--recursive)\s+(?:0*[0-7]?777|(?:a|ugo)\+rwx)|(?:0*[0-7]?777|(?:a|ugo)\+rwx)\s+(?:-[a-zA-Z]*R[a-zA-Z]*|--recursive))"
            r"|chown\s+(?:-[a-zA-Z]*R[a-zA-Z]*|--recursive)\s+\S+)"
            r"\s+[\"']?/(?:\*|/\*?)?[\"']?(?:\s|$|[;&|)`}'\"])",
            re.I | re.M,
        ),
    ),
    (
        "host power/reboot command",
        re.compile(
            _CMD_PREFIX + r"(?:shutdown|reboot|poweroff|halt)\b",
            re.I | re.M,
        ),
    ),
]

FORCE_ASK_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "remote script piped directly into shell/interpreter",
        re.compile(
            r"\b(?:curl|wget)\b[^\n]*\|\s*(?:sudo\s+|env\s+)?(?:/(?:usr(?:/local)?)?/s?bin/)?(?:sh|bash|zsh|dash|python3?|perl|ruby)\b",
            re.I,
        ),
    ),
    (
        "eval/source/process-substitution of remote fetch or base64-decoded payload piped to shell",
        re.compile(
            r"\b(?:eval|source)\s+[\"']?\$\(\s*(?:curl|wget)\b"
            r"|\b(?:sh|bash|zsh|source)\s+<\(\s*(?:curl|wget)\b"
            r"|\bbase64\b[^\n|]*(?:-d|--decode)\b[^\n]*\|\s*(?:sudo\s+|env\s+)?(?:/(?:usr(?:/local)?)?/s?bin/)?(?:sh|bash|zsh|dash)\b",
            re.I,
        ),
    ),
    (
        "destructive git push (--force), reset --hard, or clean -fd/-fx",
        re.compile(
            r"\bgit\b(?:\s+(?:-C|-c|--git-dir|--work-tree)\s+\S+|\s+--?[a-zA-Z0-9-]+=\S+)*\s+"
            r"(?:"
            r"push\b[^\n]*(?:--force\b|--force-with-lease\b|\s-f(?:\s|$)|\s\+[A-Za-z0-9_./-]+)"
            r"|reset\s+--hard\b"
            r"|clean\b[^\n]*(?:-[a-zA-Z]*f[a-zA-Z]*[dx][a-zA-Z]*|-[a-zA-Z]*[dx][a-zA-Z]*f[a-zA-Z]*|--force\b)"
            r")",
            re.I,
        ),
    ),
    (
        "global recursive chmod 777",
        re.compile(
            r"\bchmod\b[^\n]*(?:(?:-[a-zA-Z]*R[a-zA-Z]*|--recursive)[^\n]*(?:0*[0-7]?777|(?:a|ugo)\+rwx)|(?:0*[0-7]?777|(?:a|ugo)\+rwx)[^\n]*(?:-[a-zA-Z]*R[a-zA-Z]*|--recursive))",
            re.I,
        ),
    ),
    (
        "potential network transfer of sensitive key/env file",
        re.compile(
            r"\b(?:curl|wget|nc|ncat|socat|scp|sftp|rsync|rclone|aws\s+s3\s+cp)\b[^\n]*"
            r"(?:\.ssh/|\.aws/|\.gnupg/|\.kube/|\.docker/|\.azure/|\.gcloud/|\.env\b|\.netrc\b|\.git-credentials\b"
            r"|\.precheck_key\b|exec_backends\.json\b|telegram_sessions\.json\b|memory\.db\b|\.pem\b|\.key\b)",
            re.I,
        ),
    ),
    (
        "destructive infrastructure/database/system command",
        re.compile(
            r"\bkubectl\s+delete\b[^\n]*(?:\bns\b|\bnamespace\b|\ball\b|--all\b)"
            r"|\bterraform\s+destroy\b"
            r"|\bdocker\s+system\s+prune\b[^\n]*(?:-[a-zA-Z]*a\b|--all\b)"
            r"|\bdiskutil\s+apfs\s+eraseVolume\b"
            r"|\bcrontab\s+-r\b"
            r"|\biptables\b[^\n]*(?:-F\b|--flush\b)"
            r"|\b(?:DROP\s+(?:DATABASE|TABLE|SCHEMA)|TRUNCATE\s+TABLE)\b"
            r"|\bkill\s+(?:-(?:9|KILL)|-s\s+(?:9|KILL))\s+-1\b",
            re.I,
        ),
    ),
]


def _is_truthy(val: str) -> bool:
    return (val or "").strip().lower() in ("1", "true", "yes", "on")


def lex_shell_tokens(text: str) -> Optional[list[tuple[str, bool]]]:
    """POSIX-ish lexer returning `(token, is_sep)` pairs.

    - Handles multiline quoted strings without splitting on embedded newlines.
    - Treats `#` as a comment only at word start (never mid-word like `a#b` or `$#`).
    - Emits unquoted newline and multi-char redirections (`&>`, `&>>`, `|&`, `>|`, `<>`, `<<<`)
      as separator tokens (`is_sep=True`), while keeping quoted operators literal (`is_sep=False`).
    """
    out: list[tuple[str, bool]] = []
    n = len(text)
    i = 0
    buf: list[str] = []
    in_word = False

    def flush() -> None:
        nonlocal in_word
        if in_word:
            out.append(("".join(buf), False))
            buf.clear()
            in_word = False

    while i < n:
        ch = text[i]
        # Whitespace
        if ch in (" ", "\t", "\r"):
            flush()
            i += 1
            continue
        if ch == "\n":
            flush()
            out.append(("\n", True))
            i += 1
            continue
        # Comment only at word start
        if ch == "#" and not in_word:
            while i < n and text[i] != "\n":
                i += 1
            continue
        # Single quotes (literal)
        if ch == "'":
            in_word = True
            i += 1
            end = text.find("'", i)
            if end < 0:
                return None
            buf.append(text[i:end])
            i = end + 1
            continue
        # Double quotes (preserve content, handle backslash escapes)
        if ch == '"':
            in_word = True
            i += 1
            closed = False
            while i < n:
                c2 = text[i]
                if c2 == "\\" and i + 1 < n and text[i + 1] in ('"', "\\", "$", "`", "\n"):
                    if text[i + 1] != "\n":
                        buf.append(text[i + 1])
                    i += 2
                    continue
                if c2 == '"':
                    i += 1
                    closed = True
                    break
                buf.append(c2)
                i += 1
            if not closed:
                return None
            continue
        # Backslash escape outside quotes
        if ch == "\\":
            if i + 1 < n:
                if text[i + 1] == "\n":
                    i += 2
                    continue
                in_word = True
                buf.append(text[i + 1])
                i += 2
                continue
            return None
        # Multi-character shell separators / redirections
        if ch in _SHELL_SEP_CHARS:
            # Handle numeric fd prefix before redirection (e.g., 2>&1, 2>/dev/null)
            if ch in (">", "<") and in_word and "".join(buf).isdigit():
                buf.clear()
                in_word = False
            else:
                flush()
            three = text[i : i + 3]
            two = text[i : i + 2]
            if three in ("&>>", "<<<"):
                out.append((three, True))
                i += 3
            elif two in (";;", "&&", "||", "|&", ">>", "<<", ">&", "<&", "&>", ">|", "<>"):
                out.append((two, True))
                i += 2
            else:
                out.append((ch, True))
                i += 1
            continue
        in_word = True
        buf.append(ch)
        i += 1
    flush()
    return out


def _extract_dollar_parens(text: str) -> list[str]:
    """Quote-aware extraction of `$(...)` command substitution payloads."""
    results: list[str] = []
    n = len(text)
    i = 0
    in_single = False
    in_double = False
    while i < n:
        ch = text[i]
        if ch == "\\" and not in_single and i + 1 < n:
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            i += 1
            continue
        if not in_single and ch == "$" and i + 1 < n and text[i + 1] == "(":
            start = i + 2
            j = start
            depth = 1
            s_q = False
            d_q = False
            while j < n and depth > 0:
                cj = text[j]
                if cj == "\\" and not s_q and j + 1 < n:
                    j += 2
                    continue
                if cj == "'" and not d_q:
                    s_q = not s_q
                elif cj == '"' and not s_q:
                    d_q = not d_q
                elif not s_q and not d_q:
                    if cj == "(":
                        depth += 1
                    elif cj == ")":
                        depth -= 1
                        if depth == 0:
                            break
                j += 1
            if depth == 0:
                inner = text[start:j].strip()
                if inner:
                    results.append(inner)
                i = j + 1
                continue
        i += 1
    return results


def _split_segments(pairs: list[tuple[str, bool]]) -> list[list[str]]:
    segs: list[list[str]] = []
    cur: list[str] = []
    for tok, is_sep in pairs:
        if is_sep:
            if cur:
                segs.append(cur)
                cur = []
        else:
            cur.append(tok)
    if cur:
        segs.append(cur)
    return segs


def _split_env_s_payload(payload: str, *, gnu_sq_escapes: bool = False) -> list[str]:
    """Parse a GNU/BSD `env -S` / `--split-string` payload into argv tokens.

    Stops at `#` after start/whitespace or at `\\c`; handles single/double quotes
    and common `env -S` escapes (`\\t`, `\\n`, `\\r`, `\\f`, `\\v`, `\\_`, `\\#`, `\\\\`).
    When `gnu_sq_escapes=True`, also interprets GNU `env.c` `\\\\` and `\\'` escapes
    inside single quotes.
    """
    out: list[str] = []
    buf: list[str] = []
    in_word = False
    n = len(payload)
    i = 0
    in_single = False
    in_double = False

    def flush() -> None:
        nonlocal in_word
        if in_word:
            out.append("".join(buf))
            buf.clear()
            in_word = False

    while i < n:
        ch = payload[i]
        if not in_single and not in_double:
            if ch in (" ", "\t", "\n", "\r", "\f", "\v"):
                flush()
                i += 1
                continue
            if ch == "#" and not in_word:
                break
        if ch == "\\" and i + 1 < n:
            nxt = payload[i + 1]
            if in_single:
                if gnu_sq_escapes and nxt in ("\\", "'"):
                    in_word = True
                    buf.append(nxt)
                    i += 2
                    continue
            else:
                if nxt == "c":
                    break
                if nxt == "_":
                    if in_double:
                        in_word = True
                        buf.append(" ")
                    else:
                        flush()
                    i += 2
                    continue
                esc_map = {"t": "\t", "n": "\n", "r": "\r", "f": "\f", "v": "\v", "#": "#", "\\": "\\", "'": "'", '"': '"', " ": " "}
                in_word = True
                buf.append(esc_map.get(nxt, nxt))
                i += 2
                continue
        if ch == "'" and not in_double:
            in_single = not in_single
            in_word = True
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            in_word = True
            i += 1
            continue
        in_word = True
        buf.append(ch)
        i += 1
    flush()
    return out


def _consume_wrapper_opts(
    base: str,
    tokens: list[str],
    idx: int,
    *,
    s_spans: Optional[list[tuple[int, int, str, str]]] = None,
) -> tuple[int, list[str], list[str], list[str], bool]:
    """Single left-to-right wrapper option parser shared with `tool_loop_hook.py`.

    Returns `(next_idx, split_string_payloads, env_assigns, unset_vars, saw_env_mod)`.
    When `s_spans` is provided, appends `(opt_start, opt_end, prefix_flags, payload)` for each `-S`/`--split-string`.
    """
    payloads: list[str] = []
    assigns: list[str] = []
    unsets: list[str] = []
    saw_env_mod = base == "env"
    val_opts = _WRAPPER_VALUE_OPTS.get(base, set())
    short_val_chars = _WRAPPER_SHORT_VALUE_OPTS.get(base, "")

    while idx < len(tokens):
        t = tokens[idx]
        if base == "env" and _ENV_ASSIGN_RE.match(t):
            saw_env_mod = True
            assigns.append(t)
            idx += 1
            continue
        if t == "--":
            idx += 1
            break
        if base == "env" and t == "-":
            saw_env_mod = True
            idx += 1
            continue
        if base == "timeout" and re.fullmatch(r"\d+(?:\.\d+)?[smhd]?", t):
            idx += 1
            break
        if base == "chrt" and re.fullmatch(r"\d+", t):
            idx += 1
            break
        if t.startswith("--"):
            raw_key, has_eq, eq_val = t.partition("=")
            key = _resolve_env_long_opt(raw_key) if base == "env" else raw_key
            if base == "env" and key == "--unset":
                saw_env_mod = True
                if has_eq:
                    unsets.append(eq_val)
                    idx += 1
                elif idx + 1 < len(tokens):
                    unsets.append(tokens[idx + 1])
                    idx += 2
                else:
                    idx += 1
                continue
            if base == "env" and key == "--split-string":
                saw_env_mod = True
                opt_start = idx
                if has_eq:
                    payloads.append(eq_val)
                    if s_spans is not None:
                        s_spans.append((opt_start, idx + 1, "", eq_val))
                    idx += 1
                elif idx + 1 < len(tokens):
                    payloads.append(tokens[idx + 1])
                    if s_spans is not None:
                        s_spans.append((opt_start, idx + 2, "", tokens[idx + 1]))
                    idx += 2
                else:
                    idx += 1
                continue
            if base == "env" and key == "--ignore-environment":
                saw_env_mod = True
                idx += 1
                continue
            if key in val_opts:
                if has_eq:
                    idx += 1
                elif idx + 1 < len(tokens):
                    idx += 2
                else:
                    idx += 1
                continue
            idx += 1
            continue
        if t.startswith("-") and len(t) > 1:
            # Scan short-flag cluster strictly left-to-right; first value-taking option
            # consumes the attached remainder (if any) or the following token.
            consumed = False
            for pos in range(1, len(t)):
                ch = t[pos]
                if base == "env" and ch == "i":
                    saw_env_mod = True
                if ch in short_val_chars:
                    opt_start = idx
                    rem = t[pos + 1 :]
                    if rem:
                        opt_val = rem
                        opt_end = idx + 1
                        idx += 1
                    elif idx + 1 < len(tokens):
                        opt_val = tokens[idx + 1]
                        opt_end = idx + 2
                        idx += 2
                    else:
                        opt_val = ""
                        opt_end = idx + 1
                        idx += 1
                    if base == "env" and ch == "u":
                        saw_env_mod = True
                        if opt_val:
                            unsets.append(opt_val)
                    elif base == "env" and ch == "S":
                        saw_env_mod = True
                        prefix_flags = t[:pos] if pos > 1 else ""
                        payloads.append(opt_val)
                        if s_spans is not None:
                            s_spans.append((opt_start, opt_end, prefix_flags, opt_val))
                    consumed = True
                    break
            if not consumed:
                idx += 1
            continue
        break
    return idx, payloads, assigns, unsets, saw_env_mod


def _skip_wrapper_opts(base: str, tokens: list[str], idx: int) -> tuple[int, list[str]]:
    """Advance past wrapper options, returning `(next_idx, extra_payloads)`."""
    next_idx, payloads, _, _, _ = _consume_wrapper_opts(base, tokens, idx)
    return next_idx, payloads


def _strip_leading_wrappers(tokens: list[str]) -> list[str]:
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if _ENV_ASSIGN_RE.match(tok):
            idx += 1
            continue
        base = os.path.basename(tok.lstrip("\\")).lower()
        if base in _LEADING_WRAPPERS:
            idx += 1
            if base in ("then", "do", "else", "elif", "!"):
                continue
            idx, _ = _skip_wrapper_opts(base, tokens, idx)
            continue
        break
    return tokens[idx:]


def _is_dangerous_rm_target(target: str) -> bool:
    clean = target.strip().strip("\"'")
    if not clean:
        return False
    if clean in _RM_DANGEROUS_TARGETS:
        return True
    if clean.startswith("/"):
        stripped_end = clean.rstrip("/")
        if stripped_end.endswith("/*"):
            base_part = stripped_end[:-2] or "/"
        else:
            base_part = clean
        norm = re.sub(r"^/+", "/", posixpath.normpath(base_part))
        if norm in ("/", "/."):
            return True
    home_match = re.match(r"^(?:~|\$HOME|\$\{HOME(?::[-?][^}]*)?\})(/.*)?$", clean)
    if home_match:
        rest = home_match.group(1) or ""
        stripped_rest = rest.rstrip("/")
        if stripped_rest.endswith("/*"):
            stripped_rest = stripped_rest[:-2]
        sentinel = "/__h1/__h2" + stripped_rest
        norm_h = re.sub(r"^/+", "/", posixpath.normpath(sentinel))
        if norm_h in ("/", "/__h1", "/__h1/__h2"):
            return True
    return False


def _token_has_protected_env_override(seg_tokens: list[str]) -> bool:
    """Detect protected HERMES_* assignments or unexports after any chain of wrappers/flags."""
    idx = 0
    while idx < len(seg_tokens):
        tok = seg_tokens[idx]
        m = _SHELL_ASSIGN_RE.match(tok)
        if m:
            if m.group(1) in _PROTECTED_ENV_NAMES:
                return True
            idx += 1
            continue
        base = os.path.basename(tok.lstrip("\\")).lower()
        if base == "unset":
            for t in seg_tokens[idx + 1 :]:
                if t.startswith("-"):
                    continue
                if t in _PROTECTED_ENV_NAMES:
                    return True
            return False
        if base == "builtin" and idx + 1 < len(seg_tokens):
            idx += 1
            continue
        if base in _EXPORT_BUILTINS:
            idx += 1
            unexport = False
            in_opts = True
            while idx < len(seg_tokens):
                t = seg_tokens[idx]
                if in_opts and t == "--":
                    in_opts = False
                    idx += 1
                    continue
                if in_opts and t.startswith("-") and t != "-":
                    if base == "export" and not t.startswith("--") and "n" in t[1:]:
                        unexport = True
                    idx += 1
                    continue
                if in_opts and base in ("declare", "typeset") and t.startswith("+") and t != "+":
                    if "x" in t[1:]:
                        unexport = True
                    idx += 1
                    continue
                in_opts = False
                m2 = _SHELL_ASSIGN_RE.match(t)
                if m2 and m2.group(1) in _PROTECTED_ENV_NAMES:
                    return True
                if not m2 and unexport and t in _PROTECTED_ENV_NAMES:
                    return True
                idx += 1
            return False
        if base in _LEADING_WRAPPERS:
            idx += 1
            if base in ("then", "do", "else", "elif", "!"):
                continue
            idx, _, assigns, unsets, _ = _consume_wrapper_opts(base, seg_tokens, idx)
            for a in assigns:
                ma = _ENV_ASSIGN_RE.match(a)
                if ma and ma.group(1) in _PROTECTED_ENV_NAMES:
                    return True
            for u in unsets:
                if u in _PROTECTED_ENV_NAMES:
                    return True
            continue
        break
    return False


def _token_has_dangerous_cmd(seg_tokens: list[str]) -> Optional[str]:
    if _token_has_protected_env_override(seg_tokens):
        return "attempt to override Hermes safety gate or precheck secret inline"
    toks = _strip_leading_wrappers(seg_tokens)
    if not toks:
        return None
    cmd = os.path.basename(toks[0].lstrip("\\")).lower()
    if cmd == "rm":
        has_r = False
        has_f = False
        end_opts = False
        targets: list[str] = []
        for tok in toks[1:]:
            if not end_opts and tok == "--":
                end_opts = True
                continue
            if not end_opts and tok.startswith("-") and tok != "-":
                if tok == "--recursive":
                    has_r = True
                elif tok == "--force":
                    has_f = True
                elif tok == "--no-preserve-root":
                    return "recursive delete with --no-preserve-root"
                elif not tok.startswith("--"):
                    flags = tok[1:].lower()
                    if "r" in flags:
                        has_r = True
                    if "f" in flags:
                        has_f = True
                continue
            targets.append(tok)
        if has_r and has_f:
            for t in targets:
                if _is_dangerous_rm_target(t):
                    return "catastrophic recursive delete on root/home directory"
    elif cmd in ("shutdown", "reboot", "poweroff", "halt"):
        return "host power/reboot command"
    elif cmd == "dd":
        for tok in toks[1:]:
            if tok.lower().startswith("of="):
                dest = re.sub(r"^/+", "/", posixpath.normpath(tok[3:]))
                if re.match(r"^/dev/(?:r?disk|sd|nvme|hd|vd|xvd|mmcblk|loop|dm-)", dest, re.I):
                    return "raw block device overwrite (dd of=/dev/...)"
    elif cmd == "chmod":
        has_r = False
        mode_777 = False
        end_opts = False
        targets = []
        for tok in toks[1:]:
            if not end_opts and tok == "--":
                end_opts = True
                continue
            if not end_opts and tok.startswith("-") and tok != "-":
                if tok == "--recursive" or (not tok.startswith("--") and "R" in tok[1:]):
                    has_r = True
                continue
            if not mode_777 and re.fullmatch(r"0*[0-7]?777|(?:a|ugo)?[+=]rwx", tok, re.I):
                mode_777 = True
                continue
            targets.append(tok)
        if has_r and mode_777 and any(_is_dangerous_rm_target(t) and t.startswith("/") for t in targets):
            return "root-level recursive chmod 777 or chown on /"
    elif cmd == "chown":
        has_r = False
        end_opts = False
        operands: list[str] = []
        for tok in toks[1:]:
            if not end_opts and tok == "--":
                end_opts = True
                continue
            if not end_opts and tok.startswith("-") and tok != "-":
                if tok == "--recursive" or (not tok.startswith("--") and "R" in tok[1:]):
                    has_r = True
                continue
            operands.append(tok)
        if has_r and len(operands) >= 2 and any(_is_dangerous_rm_target(t) and t.startswith("/") for t in operands[1:]):
            return "root-level recursive chmod 777 or chown on /"
    return None


def _extract_command_views(text: str, depth: int = 0) -> list[str]:
    """Return normalized command plus unwrapped shell -c / env -S / eval / backtick / $(...) payloads."""
    views = [text]
    if depth >= 3:
        return views
    for m in re.finditer(r"`([^`]+)`", text):
        inner = m.group(1).strip()
        if inner:
            views.extend(_extract_command_views(inner, depth + 1))
    for inner in _extract_dollar_parens(text):
        views.extend(_extract_command_views(inner, depth + 1))

    pairs = lex_shell_tokens(text)
    if pairs is None:
        return views
    for seg in _split_segments(pairs):
        # Extract env -S / --split-string payloads even inside chained wrappers
        idx = 0
        while idx < len(seg):
            if _ENV_ASSIGN_RE.match(seg[idx]):
                idx += 1
                continue
            b = os.path.basename(seg[idx].lstrip("\\")).lower()
            if b in _LEADING_WRAPPERS:
                idx += 1
                if b in ("then", "do", "else", "elif", "!"):
                    continue
                s_spans: list[tuple[int, int, str, str]] = []
                idx, extra_payloads, _, _, _ = _consume_wrapper_opts(b, seg, idx, s_spans=s_spans)
                if b == "env" and s_spans:
                    # Splice each `-S` / `--split-string` payload in place, preserving `--` and
                    # all surrounding/intervening wrapper args. Check both BSD (literal single
                    # quotes) and GNU (`\\` and `\'` escapes inside single quotes) tokenizations.
                    modes = (False, True) if any("\\'" in raw_p or "\\\\" in raw_p for _, _, _, raw_p in s_spans) else (False,)
                    for gnu_sq in modes:
                        expanded_seg = list(seg)
                        for opt_start, opt_end, prefix_flags, raw_p in reversed(s_spans):
                            rep_toks = _split_env_s_payload(raw_p, gnu_sq_escapes=gnu_sq)
                            if prefix_flags:
                                rep_toks = [prefix_flags] + rep_toks
                            expanded_seg[opt_start:opt_end] = rep_toks
                        spliced = " ".join(shlex.quote(x) for x in expanded_seg)
                        if spliced:
                            views.extend(_extract_command_views(spliced, depth + 1))
                else:
                    for p in extra_payloads:
                        ps = p.strip()
                        if ps:
                            views.extend(_extract_command_views(ps, depth + 1))
                continue
            break

        stripped = _strip_leading_wrappers(seg)
        if not stripped:
            continue
        base = os.path.basename(stripped[0].lstrip("\\")).lower()
        if base == "eval" and len(stripped) > 1:
            inner = " ".join(stripped[1:]).strip()
            if inner:
                views.extend(_extract_command_views(inner, depth + 1))
        elif base in _SHELL_WRAPPERS:
            saw_c = False
            k = 1
            while k < len(stripped):
                opt = stripped[k]
                if opt == "--":
                    if saw_c and k + 1 < len(stripped):
                        inner = stripped[k + 1].strip()
                        if inner:
                            views.extend(_extract_command_views(inner, depth + 1))
                    break
                if opt in _SHELL_VALUE_OPTS and k + 1 < len(stripped):
                    k += 2
                    continue
                if opt.startswith(("--rcfile=", "--init-file=")):
                    k += 1
                    continue
                if (opt.startswith("-") or opt.startswith("+")) and not opt.startswith("--") and len(opt) > 1 and opt != "-":
                    flags = opt[1:]
                    if "c" in flags and opt.startswith("-"):
                        saw_c = True
                    # Combined short flags ending with 'o' or 'O' consume the next token (e.g. -co errexit)
                    if flags[-1] in ("o", "O") and k + 1 < len(stripped):
                        k += 2
                        continue
                    k += 1
                    continue
                if saw_c and (opt.startswith("-") or opt.startswith("+")) and opt != "-":
                    k += 1
                    continue
                if saw_c:
                    inner = opt.strip()
                    if inner:
                        views.extend(_extract_command_views(inner, depth + 1))
                    break
                k += 1
    return views


def _token_checks_deny(text: str) -> Optional[str]:
    pairs = lex_shell_tokens(text)
    if pairs is None:
        return None
    for seg in _split_segments(pairs):
        reason = _token_has_dangerous_cmd(seg)
        if reason:
            return reason
    return None


DEFAULT_AG_CONFIG_FILE = os.path.expanduser("~/.gemini/config/config.json")
DEFAULT_AG_PROJECTS_DIR = os.path.expanduser("~/.gemini/config/projects")
DEFAULT_AGY_CLI_SETTINGS_FILE = os.path.expanduser("~/.gemini/antigravity-cli/settings.json")
_MAX_AG_CONFIG_BYTES = 2 * 1024 * 1024
_MAX_RULE_REGEX_LEN = 2048
_MAX_PROJECT_FILES = 500
_HIJACK_ENV_EXACT = frozenset({
    "PATH",
    "HOME",
    "BASH_ENV",
    "ENV",
    "GIT_SSH_COMMAND",
    "GIT_EXTERNAL_DIFF",
    "NODE_OPTIONS",
    "PYTHONPATH",
    "LESSOPEN",
})
_HIJACK_ENV_PREFIXES = ("LD_", "DYLD_", "GIT_CONFIG")
_BENIGN_ALLOW_WRAPPERS = frozenset({"timeout", "nohup", "nice", "env"})


def _read_json_file_safe(path: str) -> Optional[dict[str, Any]]:
    """Safely read a bounded non-symlink JSON object; return None on any error."""
    if not path:
        return None
    expanded = os.path.expanduser(path)
    try:
        raw = _fs_utils.read_regular_file_bounded(expanded, _MAX_AG_CONFIG_BYTES)
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def _normalize_ag_preset(raw: Any) -> str:
    """Normalize AG/AGY preset or policy enum strings into turbo/auto/request_review/''."""
    if raw is None or not isinstance(raw, str):
        return ""
    s = raw.strip().upper()
    if not s or "INHERIT" in s or "UNSPECIFIED" in s:
        return ""
    if any(tok in s for tok in ("TURBO", "ALWAYS_PROCEED", "ALWAYS-PROCEED", "EAGER")):
        return "turbo"
    # Check restrictive modes BEFORE "AUTO" because strings like
    # CASCADE_COMMANDS_AUTO_EXECUTION_OFF contain "AUTO_EXECUTION".
    if any(
        tok in s
        for tok in (
            "REQUEST_REVIEW",
            "REQUEST-REVIEW",
            "STRICT",
            "DEFAULT",
            "ACCEPT_EDITS",
            "ACCEPT-EDITS",
            "PROCEED_IN_SANDBOX",
            "PROCEED-IN-SANDBOX",
        )
    ) or s == "OFF" or s.endswith("_OFF"):
        return "request_review"
    if s == "AUTO" or s.endswith("_AUTO") or "AUTO_DECIDE" in s:
        return "auto"
    return "request_review"


def _extract_command_rules(grants: Any) -> dict[str, list[str]]:
    """Extract `command(<target>)` rules from flat or nested permissionGrants dicts."""
    result: dict[str, list[str]] = {"deny": [], "ask": [], "allow": []}
    if not isinstance(grants, dict):
        return result
    sources: list[dict[str, Any]] = [grants]
    nested = grants.get("permissionGrants")
    if isinstance(nested, dict):
        sources.append(nested)
    for src in sources:
        for bucket in ("deny", "ask", "allow"):
            items = src.get(bucket)
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, str):
                    continue
                stripped = item.strip()
                if stripped.startswith("command(") and stripped.endswith(")"):
                    inner = stripped[len("command(") : -1]
                    if inner and stripped not in result[bucket]:
                        result[bucket].append(stripped)
    return result


def _file_uri_to_path(uri: str) -> str:
    if not isinstance(uri, str) or not uri.strip():
        return ""
    parsed = urllib.parse.urlparse(uri.strip())
    if parsed.scheme.lower() != "file":
        return ""
    if parsed.netloc and parsed.netloc.lower() != "localhost":
        return ""
    path = urllib.parse.unquote(parsed.path or "")
    if not path:
        return ""
    try:
        return os.path.realpath(path)
    except OSError:
        return ""


def _find_matching_project(projects_dir: str, workdir: str) -> Optional[dict[str, Any]]:
    """Return the most specific non-sidecar project config containing `workdir`."""
    if not projects_dir:
        return None
    expanded_dir = os.path.expanduser(projects_dir)
    if os.path.islink(expanded_dir) or not os.path.isdir(expanded_dir):
        return None
    try:
        target_dir = os.path.realpath(os.path.expanduser(workdir)) if workdir else os.path.realpath(os.getcwd())
    except OSError:
        return None

    try:
        names = sorted(n for n in os.listdir(expanded_dir) if n.endswith(".json"))[:_MAX_PROJECT_FILES]
    except OSError:
        return None

    best_proj: Optional[dict[str, Any]] = None
    best_len = -1
    for name in names:
        proj = _read_json_file_safe(os.path.join(expanded_dir, name))
        if not proj:
            continue
        proj_res = proj.get("projectResources")
        resources = proj_res.get("resources") if isinstance(proj_res, dict) else None
        if "sidecar" in proj and not (isinstance(resources, list) and resources):
            continue
        if not isinstance(resources, list):
            continue
        for res in resources:
            if not isinstance(res, dict):
                continue
            folder_uri = res.get("folderUri")
            if not isinstance(folder_uri, str):
                git_folder = res.get("gitFolder")
                if isinstance(git_folder, dict):
                    folder_uri = git_folder.get("folderUri")
            if not isinstance(folder_uri, str):
                continue
            folder_real = _file_uri_to_path(folder_uri)
            if not folder_real:
                continue
            try:
                if os.path.commonpath([target_dir, folder_real]) == folder_real:
                    if len(folder_real) > best_len:
                        best_len = len(folder_real)
                        best_proj = proj
            except ValueError:
                continue
    return best_proj


def _detect_ag_surface(surface: str = "auto") -> str:
    eff = (surface or "auto").strip().lower()
    if eff in ("app", "cli"):
        return eff
    env_surface = os.environ.get("HERMES_AG_SURFACE", "").strip().lower()
    if env_surface in ("app", "cli"):
        return env_surface
    has_cli_override = bool(os.environ.get("HERMES_AGY_CLI_SETTINGS_FILE", "").strip())
    has_app_override = bool(os.environ.get("HERMES_AG_CONFIG_FILE", "").strip())
    if has_cli_override and not has_app_override:
        return "cli"
    if has_app_override and not has_cli_override:
        return "app"
    for var_name in ("ANTIGRAVITY_EXECUTABLE_DATA_DIR", "HERMES_BRAIN_DIR"):
        if "antigravity-cli" in os.environ.get(var_name, "").lower():
            return "cli"
    app_path = os.path.expanduser(os.environ.get("HERMES_AG_CONFIG_FILE", "").strip() or DEFAULT_AG_CONFIG_FILE)
    cli_path = os.path.expanduser(os.environ.get("HERMES_AGY_CLI_SETTINGS_FILE", "").strip() or DEFAULT_AGY_CLI_SETTINGS_FILE)
    if os.path.isfile(app_path):
        return "app"
    if os.path.isfile(cli_path):
        return "cli"
    return "app"


def resolve_ag_permissions(workdir: str = "", surface: str = "auto") -> dict[str, Any]:
    """Resolve active AG App or AGY CLI permission preset and `command(...)` rules."""
    resolved_surface = _detect_ag_surface(surface)
    default_out: dict[str, Any] = {
        "source": "default",
        "preset": "request_review",
        "deny": [],
        "ask": [],
        "allow": [],
    }
    if resolved_surface == "app":
        cfg_path = os.environ.get("HERMES_AG_CONFIG_FILE", "").strip() or DEFAULT_AG_CONFIG_FILE
        projects_dir = os.environ.get("HERMES_AG_PROJECTS_DIR", "").strip() or DEFAULT_AG_PROJECTS_DIR
        cfg = _read_json_file_safe(cfg_path)
        if not cfg:
            return default_out
        us = cfg.get("userSettings") if isinstance(cfg.get("userSettings"), dict) else {}
        preset = (
            _normalize_ag_preset(us.get("permissionPreset"))
            or _normalize_ag_preset(us.get("autoExecutionPolicy"))
            or "request_review"
        )
        rules = _extract_command_rules(us.get("globalPermissionGrants"))
        proj = _find_matching_project(projects_dir, workdir)
        if proj:
            proj_settings = proj.get("settings") if isinstance(proj.get("settings"), dict) else {}
            proj_preset = (
                _normalize_ag_preset(proj_settings.get("permissionPreset"))
                or _normalize_ag_preset(proj_settings.get("autoExecutionPolicy"))
            )
            if proj_preset:
                preset = proj_preset
            proj_rules = _extract_command_rules(proj.get("permissionGrants"))
            for bucket in ("deny", "ask", "allow"):
                for item in proj_rules[bucket]:
                    if item not in rules[bucket]:
                        rules[bucket].append(item)
        return {
            "source": "app",
            "preset": preset,
            "deny": rules["deny"],
            "ask": rules["ask"],
            "allow": rules["allow"],
        }

    cli_path = os.environ.get("HERMES_AGY_CLI_SETTINGS_FILE", "").strip() or DEFAULT_AGY_CLI_SETTINGS_FILE
    cfg = _read_json_file_safe(cli_path)
    if not cfg:
        return default_out
    # Per CLI docs, explicit toolPermission overrides agentMode.
    preset = (
        _normalize_ag_preset(cfg.get("toolPermission"))
        or _normalize_ag_preset(cfg.get("agentMode"))
        or "request_review"
    )
    rules = _extract_command_rules(cfg.get("permissions"))
    return {
        "source": "cli",
        "preset": preset,
        "deny": rules["deny"],
        "ask": rules["ask"],
        "allow": rules["allow"],
    }


def _is_hijack_env_name(name: str) -> bool:
    clean = str(name or "").strip()
    if clean in _HIJACK_ENV_EXACT:
        return True
    return clean.startswith(_HIJACK_ENV_PREFIXES)


def _strip_benign_wrappers_for_allow(tokens: list[str]) -> Optional[list[str]]:
    """Strip benign wrappers (`timeout`, `nohup`, `nice`, safe `env`) for allow prefix matching.

    Returns None when a hijacking env var or `env -S` split-string is encountered.
    """
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        m_assign = _ENV_ASSIGN_RE.match(tok)
        if m_assign:
            if _is_hijack_env_name(m_assign.group(1)):
                return None
            idx += 1
            continue
        base = os.path.basename(tok.lstrip("\\")).lower()
        if base in _BENIGN_ALLOW_WRAPPERS:
            idx += 1
            idx, payloads, assigns, _, _ = _consume_wrapper_opts(base, tokens, idx)
            if payloads:
                return None
            for a in assigns:
                ma = _ENV_ASSIGN_RE.match(a)
                if ma and _is_hijack_env_name(ma.group(1)):
                    return None
            continue
        break
    return tokens[idx:]


def _requires_exact_command_match(cmd_text: str) -> bool:
    """Return True when shell constructs disable POSIX prefix allow-matching."""
    n = len(cmd_text)
    i = 0
    in_single = False
    in_double = False
    while i < n:
        ch = cmd_text[i]
        if ch == "\\" and not in_single and i + 1 < n:
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            i += 1
            continue
        if not in_single:
            if ch == "`":
                return True
            if ch == "$" and i + 1 < n and cmd_text[i + 1] == "(":
                return True
        if not in_single and not in_double:
            if ch in ("<", ">") and i + 1 < n and cmd_text[i + 1] == "(":
                return True
            if ch == "{":
                j = i + 1
                saw_comma = False
                while j < n and cmd_text[j] not in ("}", " ", "\t", "\n", "\r"):
                    if cmd_text[j] == ",":
                        saw_comma = True
                    j += 1
                if saw_comma and j < n and cmd_text[j] == "}":
                    return True
        i += 1

    pairs = lex_shell_tokens(cmd_text)
    if pairs is None:
        return True
    for seg in _split_segments(pairs):
        idx = 0
        while idx < len(seg):
            tok = seg[idx]
            m_assign = _SHELL_ASSIGN_RE.match(tok)
            if m_assign:
                if _is_hijack_env_name(m_assign.group(1)):
                    return True
                idx += 1
                continue
            base = os.path.basename(tok.lstrip("\\")).lower()
            if base in _EXPORT_BUILTINS:
                for arg in seg[idx + 1 :]:
                    m_exp = _SHELL_ASSIGN_RE.match(arg)
                    if m_exp and _is_hijack_env_name(m_exp.group(1)):
                        return True
                break
            if base in _BENIGN_ALLOW_WRAPPERS:
                idx += 1
                idx, payloads, assigns, _, _ = _consume_wrapper_opts(base, seg, idx)
                if payloads:
                    return True
                for a in assigns:
                    ma = _ENV_ASSIGN_RE.match(a)
                    if ma and _is_hijack_env_name(ma.group(1)):
                        return True
                continue
            break
        if idx >= len(seg):
            continue
        first = seg[idx]
        if first.startswith("$"):
            return True
        cmd_base = os.path.basename(first.lstrip("\\")).lower()
        if cmd_base == "git":
            for arg in seg[idx + 1 :]:
                if arg == "--":
                    break
                if arg == "-c" or arg.startswith("--config-env") or (arg.startswith("-c") and not arg.startswith("--") and len(arg) > 2):
                    return True
        elif cmd_base == "tar":
            for arg in seg[idx + 1 :]:
                if arg == "--":
                    break
                if arg == "--to-command" or arg.startswith("--to-command=") or arg == "--checkpoint-action" or arg.startswith("--checkpoint-action="):
                    return True
    return False


def _match_rule_on_tokens(
    rule_target: str,
    seg_tokens: list[str],
    full_text: str,
    *,
    allow_prefix: bool,
) -> bool:
    if rule_target == "*":
        return True
    if rule_target.startswith("regex:"):
        pat = rule_target[len("regex:") :]
        if not pat or len(pat) > _MAX_RULE_REGEX_LEN:
            return False
        try:
            return bool(re.fullmatch(pat, full_text))
        except re.error:
            return False
    if full_text == rule_target:
        return True
    if not allow_prefix:
        return False
    pairs = lex_shell_tokens(rule_target)
    if not pairs or any(is_sep for _, is_sep in pairs):
        return False
    rule_toks = [t for t, _ in pairs]
    return len(seg_tokens) >= len(rule_toks) and seg_tokens[: len(rule_toks)] == rule_toks


def _match_deny_or_ask_rules(cmd_text: str, rules: list[str]) -> Optional[str]:
    if not rules:
        return None
    views = _extract_command_views(cmd_text)
    for rule in rules:
        if not (rule.startswith("command(") and rule.endswith(")")):
            continue
        target = rule[len("command(") : -1]
        if not target:
            continue
        for view in views:
            if target == "*" or view == target:
                return rule
            if target.startswith("regex:"):
                if _match_rule_on_tokens(target, [], view, allow_prefix=False):
                    return rule
                continue
            pairs = lex_shell_tokens(view)
            if pairs is None:
                continue
            for seg in _split_segments(pairs):
                if _match_rule_on_tokens(target, seg, view, allow_prefix=True):
                    return rule
                stripped = _strip_leading_wrappers(seg)
                if stripped and stripped != seg:
                    if _match_rule_on_tokens(target, stripped, view, allow_prefix=True):
                        return rule
    return None


_REDIR_OPS = frozenset({">", "<", ">>", "<<", "<<<", ">&", "<&", "&>", "&>>", ">|", "<>"})


def _split_command_segments_for_allow(pairs: list[tuple[str, bool]]) -> Optional[list[list[str]]]:
    """Split lexed pairs into command segments, ignoring simple redirection targets."""
    segs: list[list[str]] = []
    cur: list[str] = []
    i = 0
    n = len(pairs)
    while i < n:
        tok, is_sep = pairs[i]
        if is_sep:
            if tok in _REDIR_OPS:
                if i + 1 < n and not pairs[i + 1][1]:
                    target = pairs[i + 1][0]
                    if target.startswith(("/dev/tcp/", "/dev/udp/")):
                        return None
                    i += 2
                    continue
                return None
            if cur:
                segs.append(cur)
                cur = []
        else:
            cur.append(tok)
        i += 1
    if cur:
        segs.append(cur)
    return segs


def _match_allow_rules(cmd_text: str, rules: list[str]) -> bool:
    if not rules:
        return False
    targets = [
        r[len("command(") : -1]
        for r in rules
        if r.startswith("command(") and r.endswith(")") and len(r) > len("command()")
    ]
    if not targets:
        return False
    for target in targets:
        if target == "*" or cmd_text == target:
            return True
        if target.startswith("regex:") and _match_rule_on_tokens(target, [], cmd_text, allow_prefix=False):
            return True
    if _requires_exact_command_match(cmd_text):
        return False
    pairs = lex_shell_tokens(cmd_text)
    if pairs is None:
        return False
    segs = _split_command_segments_for_allow(pairs)
    if not segs:
        return False
    for seg in segs:
        stripped = _strip_benign_wrappers_for_allow(seg)
        if not stripped:
            return False
        seg_text = " ".join(stripped)
        if not any(_match_rule_on_tokens(target, stripped, seg_text, allow_prefix=True) for target in targets):
            return False
    return True


def check_local_command_with_ag_permissions(
    command: str,
    *,
    workdir: str = "",
    surface: str = "auto",
) -> tuple[str, str]:
    """Evaluate a local interactive command against AG/AGY preset and `command(...)` rules."""
    if _is_truthy(os.environ.get("HERMES_DISABLE_SAFETY_GATE", "0")):
        return "", ""
    text = re.sub(r"\\\r?\n", "", str(command or "")).strip()
    if not text:
        return "", ""
    if _is_truthy(os.environ.get("HERMES_LOCAL_SAFETY_GATE", "0")):
        return check_command(command, headless=False)

    perms = resolve_ag_permissions(workdir=workdir, surface=surface)
    denied = _match_deny_or_ask_rules(text, perms["deny"])
    if denied:
        return "deny", f"Blocked by Antigravity permission deny rule ({denied})."
    asked = _match_deny_or_ask_rules(text, perms["ask"])
    if asked:
        return "force_ask", f"Requires confirmation per Antigravity permission ask rule ({asked})."
    if _match_allow_rules(text, perms["allow"]):
        return "", ""
    if perms["preset"] == "turbo":
        return "", ""
    return check_command(command, headless=False)


def check_command(
    command: str,
    *,
    headless: bool = False,
    headless_policy: Optional[str] = None,
) -> tuple[str, str]:
    """Return `(decision, reason)` where decision is `""`, `"deny"`, or `"force_ask"`."""
    if _is_truthy(os.environ.get("HERMES_DISABLE_SAFETY_GATE", "0")):
        return "", ""
    text = re.sub(r"\\\r?\n", "", str(command or "")).strip()
    if not text:
        return "", ""

    views = _extract_command_views(text)
    for view in views:
        tok_reason = _token_checks_deny(view)
        if tok_reason:
            return "deny", f"Hermes Safety Gate blocked command ({tok_reason})."
        for label, pattern in DENY_PATTERNS:
            if pattern.search(view):
                return "deny", f"Hermes Safety Gate blocked command ({label})."

    for view in views:
        for label, pattern in FORCE_ASK_PATTERNS:
            if pattern.search(view):
                if headless:
                    policy = (
                        (
                            headless_policy
                            if headless_policy is not None
                            else os.environ.get("HERMES_HEADLESS_SAFETY_POLICY", "deny")
                        )
                        .strip()
                        .lower()
                    )
                    if policy == "allow":
                        return "", ""
                    if policy == "ask":
                        return "force_ask", f"Hermes Safety Gate requires confirmation ({label})."
                    return (
                        "deny",
                        f"Hermes Safety Gate blocked command in headless mode ({label}). "
                        "Run interactively or set HERMES_HEADLESS_SAFETY_POLICY=allow.",
                    )
                return "force_ask", f"Hermes Safety Gate requires confirmation ({label})."

    return "", ""
