"""A strict YAML subset parser for kit profiles (design v0.5 §3.5, stdlib only).

Accepted: block mappings nested by indentation (spaces only), single-line flow maps
(``{model: opus, effort: high}``, nestable), scalars (plain, ``"double"``, ``'single'``,
integers, floats, ``true``/``false``/``null``/``~``) and ``#`` comments.

Everything else is an error, never a guess: sequences (``- x``, ``[a, b]``), block
scalars (``>``, ``|``), anchors, aliases, tags, multi-line or multi-document input,
tabs, duplicate keys, a key without a value or children, and inconsistent indentation.
``notes: >`` blocks in v0.4 profiles therefore fail loudly and must become comments.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple

_KEY = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.\-]*")
_INT = re.compile(r"-?(0|[1-9][0-9]*)\Z")
_FLOAT = re.compile(r"-?(0|[1-9][0-9]*)\.[0-9]+\Z")


class MiniYamlError(ValueError):
    """The input is outside the supported subset (or malformed)."""

    def __init__(self, message: str, line: Optional[int] = None) -> None:
        super().__init__(f"line {line}: {message}" if line else message)
        self.line = line


def _strip_comment(text: str, lineno: int) -> str:
    """Remove a trailing ``# comment`` that is outside quotes."""
    quote: Optional[str] = None
    i = 0
    while i < len(text):
        ch = text[i]
        if quote:
            if quote == '"' and ch == "\\":
                i += 2
                continue
            if ch == quote:
                if quote == "'" and text[i + 1 : i + 2] == "'":
                    i += 2
                    continue
                quote = None
        elif ch in "\"'" and (i == 0 or text[i - 1] in " \t{,:["):
            quote = ch
        elif ch == "#" and (i == 0 or text[i - 1] in " \t"):
            return text[:i].rstrip()
        i += 1
    if quote:
        raise MiniYamlError("unterminated quoted string", lineno)
    return text.rstrip()


def _reject_constant(token: str) -> None:
    raise ValueError(f"non-standard JSON constant {token!r}")


def _scalar(token: str, lineno: int) -> Any:
    token = token.strip()
    if not token:
        raise MiniYamlError("empty value", lineno)
    if token[0] == '"':
        if len(token) < 2 or token[-1] != '"':
            raise MiniYamlError("unterminated or trailing text after a double-quoted string", lineno)
        try:
            value = json.loads(token, parse_constant=_reject_constant)
        except ValueError as exc:
            raise MiniYamlError(f"unsupported escape in a double-quoted string ({exc})", lineno) from exc
        if not isinstance(value, str):
            raise MiniYamlError("malformed double-quoted string", lineno)
        return value
    if token[0] == "'":
        if len(token) < 2 or token[-1] != "'":
            raise MiniYamlError("unterminated or trailing text after a single-quoted string", lineno)
        body = token[1:-1]
        if re.search(r"'(?!')", body.replace("''", "")):
            raise MiniYamlError("unescaped quote inside a single-quoted string", lineno)
        return body.replace("''", "'")
    if token[0] in "&*!|>@`%[]{}," or token.startswith(("- ", "? ")) or token in ("-", "?"):
        raise MiniYamlError(f"unsupported YAML construct starting with {token[0]!r}", lineno)
    if ": " in token or token.endswith(":"):
        raise MiniYamlError("a plain scalar cannot contain ': ' (quote it)", lineno)
    if token in ("true", "false"):
        return token == "true"
    if token in ("null", "~"):
        return None
    if _INT.match(token):
        return int(token)
    if _FLOAT.match(token):
        return float(token)
    return token


class _Flow:
    """Recursive-descent parser for one single-line flow map."""

    def __init__(self, text: str, lineno: int) -> None:
        self.s, self.i, self.line = text, 0, lineno

    def _ws(self) -> None:
        while self.i < len(self.s) and self.s[self.i] in " \t":
            self.i += 1

    def _quoted(self) -> str:
        quote = self.s[self.i]
        j = self.i + 1
        while j < len(self.s):
            if quote == '"' and self.s[j] == "\\":
                j += 2
                continue
            if self.s[j] == quote:
                if quote == "'" and self.s[j + 1 : j + 2] == "'":
                    j += 2
                    continue
                break
            j += 1
        else:
            raise MiniYamlError("unterminated quoted string in a flow map", self.line)
        raw = self.s[self.i : j + 1]
        self.i = j + 1
        return raw

    def _plain(self, stops: str) -> str:
        j = self.i
        while j < len(self.s) and self.s[j] not in stops:
            j += 1
        raw = self.s[self.i : j]
        self.i = j
        return raw

    def parse_map(self) -> Dict[str, Any]:
        if self.s[self.i] != "{":
            raise MiniYamlError("a flow map must start with '{'", self.line)
        self.i += 1
        out: Dict[str, Any] = {}
        self._ws()
        if self.s[self.i : self.i + 1] == "}":
            self.i += 1
            return out
        while True:
            self._ws()
            if self.i >= len(self.s):
                raise MiniYamlError("unterminated flow map", self.line)
            if self.s[self.i] in "\"'":
                key = _scalar(self._quoted(), self.line)
            else:
                key = self._plain(":,{}").strip()
                if not _KEY.fullmatch(key):
                    raise MiniYamlError(f"unsupported flow-map key {key!r}", self.line)
            if key in out:
                raise MiniYamlError(f"duplicate key {key!r}", self.line)
            self._ws()
            if self.s[self.i : self.i + 1] != ":":
                raise MiniYamlError(f"flow-map key {key!r} needs ': value'", self.line)
            self.i += 1
            self._ws()
            if self.i >= len(self.s):
                raise MiniYamlError("unterminated flow map", self.line)
            ch = self.s[self.i]
            if ch == "{":
                out[key] = self.parse_map()
            else:
                raw = self._quoted() if ch in "\"'" else self._plain(",}").strip()
                if not raw:
                    raise MiniYamlError(f"flow-map key {key!r} has no value", self.line)
                out[key] = _scalar(raw, self.line)
            self._ws()
            if self.i >= len(self.s):
                raise MiniYamlError("unterminated flow map", self.line)
            ch = self.s[self.i]
            self.i += 1
            if ch == "}":
                return out
            if ch != ",":
                raise MiniYamlError("expected ',' or '}' in a flow map", self.line)


def _flow_map(text: str, lineno: int) -> Dict[str, Any]:
    parser = _Flow(text, lineno)
    value = parser.parse_map()
    if text[parser.i :].strip():
        raise MiniYamlError("text after the closing '}'", lineno)
    return value


Line = Tuple[int, int, str]  # (line number, indent, content)


def _tokenize(text: str) -> List[Line]:
    if "\t" in "".join(ln[: len(ln) - len(ln.lstrip(" \t"))] for ln in text.splitlines()):
        for n, raw in enumerate(text.splitlines(), 1):
            if "\t" in raw[: len(raw) - len(raw.lstrip(" \t"))]:
                raise MiniYamlError("tab in indentation (use spaces)", n)
    lines: List[Line] = []
    for n, raw in enumerate(text.splitlines(), 1):
        if raw.strip() in ("---", "..."):
            raise MiniYamlError("document markers are not supported", n)
        content = _strip_comment(raw.strip(" "), n) if raw.strip() else ""
        if not content:
            continue
        lines.append((n, len(raw) - len(raw.lstrip(" ")), content))
    return lines


def _split_key(content: str, lineno: int) -> Tuple[str, str]:
    """``key: rest`` -> (key, rest). The key is plain or quoted."""
    if content[0] in "\"'":
        quote = content[0]
        j = 1
        while j < len(content):
            if quote == '"' and content[j] == "\\":
                j += 2
                continue
            if content[j] == quote:
                if quote == "'" and content[j + 1 : j + 2] == "'":
                    j += 2
                    continue
                break
            j += 1
        else:
            raise MiniYamlError("unterminated quoted key", lineno)
        key = _scalar(content[: j + 1], lineno)
        rest = content[j + 1 :]
        if not rest.startswith(":"):
            raise MiniYamlError("expected ':' after the key", lineno)
        return str(key), rest[1:].strip()
    match = _KEY.match(content)
    if not match or content[match.end() : match.end() + 1] != ":":
        if content.startswith("- ") or content == "-":
            raise MiniYamlError("sequences are not supported", lineno)
        raise MiniYamlError("expected 'key: value' (only mappings are supported)", lineno)
    rest = content[match.end() + 1 :]
    if rest and rest[0] not in " \t":
        raise MiniYamlError("expected a space after ':'", lineno)
    return match.group(0), rest.strip()


def _block(lines: List[Line], pos: int, indent: int) -> Tuple[Dict[str, Any], int]:
    out: Dict[str, Any] = {}
    while pos < len(lines):
        lineno, ind, content = lines[pos]
        if ind < indent:
            break
        if ind > indent:
            raise MiniYamlError("unexpected indentation", lineno)
        key, rest = _split_key(content, lineno)
        if key in out:
            raise MiniYamlError(f"duplicate key {key!r}", lineno)
        pos += 1
        if rest == "":
            if pos >= len(lines) or lines[pos][1] <= indent:
                raise MiniYamlError(f"key {key!r} has no value (empty values are not supported)", lineno)
            child_indent = lines[pos][1]
            out[key], pos = _block(lines, pos, child_indent)
        elif rest[0] == "{":
            out[key] = _flow_map(rest, lineno)
            if pos < len(lines) and lines[pos][1] > indent:
                raise MiniYamlError("unexpected indentation after a flow map", lines[pos][0])
        else:
            out[key] = _scalar(rest, lineno)
            if pos < len(lines) and lines[pos][1] > indent:
                raise MiniYamlError("multi-line scalars are not supported", lines[pos][0])
    return out, pos


def loads(text: str) -> Dict[str, Any]:
    """Parse ``text`` into nested dicts; raises ``MiniYamlError`` outside the subset."""
    if not isinstance(text, str):
        raise MiniYamlError("input must be text")
    lines = _tokenize(text.lstrip("﻿"))
    if not lines:
        raise MiniYamlError("empty document")
    base = lines[0][1]
    result, pos = _block(lines, 0, base)
    if pos != len(lines):
        raise MiniYamlError("inconsistent indentation", lines[pos][0])
    return result
