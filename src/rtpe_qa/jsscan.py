"""Static analysis of the external k6 / Playwright sources: which API operations a script really calls.

No JavaScript is executed. Each module is split into top-level functions; an entry script (k6 script with a
default export, Playwright spec) reaches the functions it calls, transitively through its relative imports.
Every HTTP call found in a reached function is paired with the URL it uses, the URL is resolved to a service
and a path, and the path is matched against the operations of specs/ (rtpe_qa.openapi).

Facts are extracted, never values: environment variable NAMES, hosts, opened file names, service-account ids
(opaque catalog identifiers). JSON files opened by a script are read only to resolve URL values; nothing else
from them is kept (some of those files hold tokens).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Iterable

from . import openapi

SOURCE_SUFFIXES = (".js", ".mjs", ".ts")
HTTP_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD")
HOST_SERVICES = {"conversion": "conversion", "dimension": "dimension", "evaluation": "evaluation", "lookup": "lookup",
                 "uom": "uom", "rtpe": "prontoui", "prontoui": "prontoui"}
NAME_HINTS = (("gateway", "prontoui"), ("rtpe", "prontoui"), ("conv", "conversion"), ("curr", "conversion"),
              ("dim", "dimension"), ("eval", "evaluation"), ("lookup", "lookup"), ("uom", "uom"))
KEYWORDS = {"if", "for", "while", "switch", "catch", "function", "return", "typeof", "new", "await", "async", "import",
            "export", "super", "with", "else", "do", "try", "finally", "throw", "case", "delete", "void", "yield", "in", "of"}
_REGEX_AFTER_WORDS = {"return", "typeof", "case", "in", "of", "delete", "void", "throw", "new", "instanceof", "else",
                      "do", "yield", "await"}
_GUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_FIXED_HOST = re.compile(r"https://([a-z0-9-]+)\.([a-z0-9.-]+)\.(proscloud|congacloud)\.com")
_ENV_PATTERNS = (
    re.compile(r"__ENV\s*\.\s*([A-Za-z_][A-Za-z0-9_]*)"),
    re.compile(r"__ENV\s*\[\s*['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]\s*\]"),
    re.compile(r"process\s*\.\s*env\s*\.\s*([A-Za-z_][A-Za-z0-9_]*)"),
    re.compile(r"process\s*\.\s*env\s*\[\s*['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]\s*\]"),
    re.compile(r"\b\w*[Ee]nv\w*\s*\(\s*['\"]([A-Z][A-Z0-9_]+)['\"]"),
)
# Environment variables that name objects, and their default: `code` when the default is built from CODE (DIM-${CODE}-),
# `literal` when it is a fixed name ('PM1', 'DIM997'), `none` without a default. Only the class is kept, never the value.
_NAME_VAR = re.compile(r"(?i)name|\w+_names?|\w*prefix\w*|\w*pricing_method|\w*curr(ency)?_id")
_ENV_DEFAULT = re.compile(r"(?:__ENV\s*\.\s*([A-Za-z_]\w*)|process\s*\.\s*env\s*\.\s*([A-Za-z_]\w*))(\s*(?:\|\||\?\?)\s*([^;\n]*))?")
_NAME_KIND_RANK = {"code": 0, "none": 1, "literal": 2}


def name_default_kind(default: str | None) -> str:
    if default is None:
        return "none"
    return "code" if re.search(r"\bCODE\b|\bcode\b|RESOURCE_PREFIX", default) else "literal"


# ----------------------------------------------------------------------------- lexing


def mask(src: str, ranges: list[tuple[int, int]] | None = None) -> tuple[str, str]:
    """(code, skeleton): code has comments blanked; the skeleton also blanks string, template and regex contents,
    so braces and parentheses can be matched on it. Offsets are preserved. `ranges`, when given, receives the
    (start, end) of every template literal."""
    n = len(src)
    code = list(src)
    skel = list(src)
    stack: list = []  # "tpl" or [brace depth] for ${ } expressions inside a template
    opened: list[int] = []
    i = 0
    prev_sig, prev_word = "", ""

    def blank(a: int, b: int, *, both: bool) -> None:
        for k in range(a, min(b, n)):
            if src[k] != "\n":
                skel[k] = " "
                if both:
                    code[k] = " "

    while i < n:
        c = src[i]
        top = stack[-1] if stack else None
        if top == "tpl":
            if c == "\\":
                blank(i, i + 2, both=False)
                i += 2
                continue
            if c == "`":
                stack.pop()
                if ranges is not None and opened:
                    ranges.append((opened.pop(), i + 1))
                prev_sig, prev_word = "`", ""
                i += 1
                continue
            if c == "$" and i + 1 < n and src[i + 1] == "{":
                blank(i, i + 2, both=False)
                stack.append([0])
                prev_sig, prev_word = "{", ""
                i += 2
                continue
            blank(i, i + 1, both=False)
            i += 1
            continue
        if c == "/" and i + 1 < n and src[i + 1] == "/":
            end = src.find("\n", i)
            end = n if end == -1 else end
            blank(i, end, both=True)
            i = end
            continue
        if c == "/" and i + 1 < n and src[i + 1] == "*":
            end = src.find("*/", i + 2)
            end = n if end == -1 else end + 2
            blank(i, end, both=True)
            i = end
            continue
        if c in "'\"":
            j = i + 1
            while j < n and src[j] != c and src[j] != "\n":
                j += 2 if src[j] == "\\" else 1
            blank(i + 1, j, both=False)
            prev_sig, prev_word = c, ""
            i = j + 1
            continue
        if c == "`":
            stack.append("tpl")
            opened.append(i)
            i += 1
            continue
        if c == "/" and (prev_sig in ("", "(", ",", "=", ":", "[", "!", "&", "|", "?", "{", "}", ";", "+", "-", "*", "%", "<", ">", "~", "^")
                         or (prev_sig == "w" and prev_word in _REGEX_AFTER_WORDS)):
            j, in_class = i + 1, False
            while j < n and src[j] != "\n":
                if src[j] == "\\":
                    j += 2
                    continue
                if src[j] == "[":
                    in_class = True
                elif src[j] == "]":
                    in_class = False
                elif src[j] == "/" and not in_class:
                    break
                j += 1
            blank(i + 1, j, both=False)
            j += 1
            while j < n and src[j].isalpha():
                j += 1
            prev_sig, prev_word = "/", ""
            i = j
            continue
        if isinstance(top, list):
            if c == "{":
                top[0] += 1
            elif c == "}":
                if top[0] == 0:
                    blank(i, i + 1, both=False)
                    stack.pop()
                    prev_sig, prev_word = "}", ""
                    i += 1
                    continue
                top[0] -= 1
        if c.isalnum() or c in "_$":
            j = i
            while j < n and (src[j].isalnum() or src[j] in "_$"):
                j += 1
            prev_sig, prev_word = "w", src[i:j]
            i = j
            continue
        if not c.isspace():
            prev_sig, prev_word = c, ""
        i += 1
    return "".join(code), "".join(skel)


def match_close(skel: str, start: int) -> int:
    """Index of the bracket that closes the one at `start` (on the skeleton); len(skel) if unbalanced."""
    pairs = {"(": ")", "{": "}", "[": "]"}
    want = [pairs[skel[start]]]
    i = start + 1
    while i < len(skel) and want:
        c = skel[i]
        if c in pairs:
            want.append(pairs[c])
        elif c in ")}]":
            if c == want[-1]:
                want.pop()
                if not want:
                    return i
            else:  # unbalanced input: give up at this level
                want.pop()
        i += 1
    return len(skel)


def split_args(code: str, skel: str, start: int, end: int) -> list[str]:
    """Top-level comma separated arguments between start and end (exclusive), as code text."""
    args, depth, last = [], 0, start
    for i in range(start, end):
        c = skel[i]
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif c == "," and depth == 0:
            args.append(code[last:i].strip())
            last = i + 1
    tail = code[last:end].strip()
    if tail:
        args.append(tail)
    return args


# ----------------------------------------------------------------------------- module model


@dataclass
class Func:
    name: str
    start: int  # body start (index of '{' or of the expression)
    end: int  # body end (exclusive)
    params: tuple[str, ...] = ()


@dataclass
class HttpCall:
    method: str
    url: str  # URL expression as written (code text)
    pos: int


@dataclass
class Module:
    path: Path
    src: str
    code: str
    skel: str
    functions: dict[str, Func]
    imports: dict[str, tuple[Path | None, str]]  # local name -> (module file or None if broken, exported name)
    namespaces: dict[str, Path | None]  # import * as ns
    broken_imports: list[str]
    json_files: dict[str, Path]  # variable bound to JSON.parse(open('./x.json')) -> file

    def spans_outside_functions(self) -> list[tuple[int, int]]:
        spans, cur = [], 0
        for f in sorted(self.functions.values(), key=lambda f: f.start):
            if f.start > cur:
                spans.append((cur, f.start))
            cur = max(cur, f.end)
        spans.append((cur, len(self.src)))
        return spans


_FUNC_DECL = re.compile(r"(?<![\w$.])function\s*\*?\s*([A-Za-z_$][\w$]*)\s*\(")
_FUNC_EXPR = re.compile(r"(?<![\w$.])(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s+)?function\b\s*\*?\s*[\w$]*\s*\(")
_ARROW = re.compile(r"(?<![\w$.])(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:async\s+)?(\(|[A-Za-z_$][\w$]*\s*=>)")
_DEFAULT = re.compile(r"export\s+default\s+(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)?\s*\(")


def _skip_return_type(skel: str, j: int) -> int:
    """Index of the body '{' after a parameter list ending at j-1, skipping a TypeScript return type such as
    `: Promise<{ id?: string }>`. Returns j unchanged when there is no type annotation."""
    k = j
    while k < len(skel) and skel[k].isspace():
        k += 1
    if k >= len(skel) or skel[k] != ":":
        return j
    k += 1
    depth, expect_type = 0, True
    while k < len(skel):
        c = skel[k]
        if c in "<([":
            depth, expect_type = depth + 1, True
        elif c in ">)]":
            depth, expect_type = depth - 1, False
        elif c == "{":
            if depth > 0 or expect_type:  # object type literal, not the body
                k, expect_type = match_close(skel, k) + 1, False
                continue
            return k
        elif c in "|&,:":
            expect_type = True
        elif not c.isspace():
            expect_type = False
        k += 1
    return k


def _parse_functions(code: str, skel: str) -> dict[str, Func]:
    found: list[Func] = []

    def body_after_params(open_paren: int) -> tuple[int, int, tuple[str, ...]] | None:
        close = match_close(skel, open_paren)
        params = tuple(re.findall(r"([A-Za-z_$][\w$]*)\s*(?:[=:,)]|$)", code[open_paren + 1:close]))
        j = _skip_return_type(skel, close + 1)
        body = re.match(r"\s*\{", skel[j:j + 400])
        if not body:
            return None
        j += body.end() - 1
        return j, match_close(skel, j) + 1, params

    for rx in (_DEFAULT, _FUNC_DECL, _FUNC_EXPR):
        for m in rx.finditer(skel):
            name = (m.group(1) or "default") if rx is _DEFAULT else m.group(1)
            got = body_after_params(m.end() - 1)
            if got:
                found.append(Func(name, got[0], got[1], got[2]))
    for m in _ARROW.finditer(skel):
        name = m.group(1)
        if m.group(2) == "(":
            close = match_close(skel, m.end() - 1)
            arrow = re.match(r"\s*(?::[^=]*?)?=>\s*", skel[close + 1:close + 200])
            if not arrow:
                continue
            params = tuple(re.findall(r"([A-Za-z_$][\w$]*)\s*(?:[=:,)]|$)", code[m.end():close]))
            body = close + 1 + arrow.end()
        else:
            arrow = re.search(r"=>\s*", skel[m.start(2):m.start(2) + 200])
            params = (m.group(2).split("=>")[0].strip(),)
            body = m.start(2) + arrow.end()
        if body < len(skel) and skel[body] == "{":
            found.append(Func(name, body, match_close(skel, body) + 1, params))
        else:  # expression body: up to the end of the statement
            j, depth = body, 0
            while j < len(skel):
                c = skel[j]
                if c in "([{":
                    depth += 1
                elif c in ")]}":
                    if depth == 0:
                        break
                    depth -= 1
                elif c in ";\n" and depth == 0:
                    break
                j += 1
            found.append(Func(name, body, j, params))
    found.sort(key=lambda f: (f.start, -(f.end - f.start)))
    top: dict[str, Func] = {}
    end = -1
    for f in found:
        if f.start >= end:  # not nested inside a previous top-level function
            if f.name not in top:
                top[f.name] = f
            end = f.end
    return top


def _resolve_import(base: Path, spec: str) -> Path | None:
    target = (base.parent / spec).resolve()
    candidates = [target] + [target.with_name(target.name + s) for s in SOURCE_SUFFIXES] + [target / f"index{s}" for s in SOURCE_SUFFIXES]
    for c in candidates:
        if c.is_file():
            return c
    return None


@lru_cache(maxsize=None)
def load_module(path: Path) -> Module:
    src = path.read_text(encoding="utf-8", errors="ignore")
    code, skel = mask(src)
    imports: dict[str, tuple[Path | None, str]] = {}
    namespaces: dict[str, Path | None] = {}
    broken: list[str] = []
    for m in re.finditer(r"import\s+([\s\S]*?)\s+from\s+['\"]([^'\"]+)['\"]", code):
        what, spec = m.group(1), m.group(2)
        if not spec.startswith("."):
            continue
        target = _resolve_import(path, spec)
        if target is None:
            broken.append(spec)
        what = what.strip()
        ns = re.match(r"\*\s+as\s+([\w$]+)", what)
        if ns:
            namespaces[ns.group(1)] = target
            continue
        default = re.match(r"([\w$]+)\s*(?:,|$)", what)
        if default and not what.startswith("{"):
            imports[default.group(1)] = (target, "default")
        braces = re.search(r"\{([^}]*)\}", what)
        if braces:
            for part in braces.group(1).split(","):
                part = part.strip()
                if not part or part.startswith("type "):
                    continue
                orig, _, alias = part.partition(" as ")
                imports[(alias or orig).strip()] = (target, orig.strip())
    json_files = {}
    for m in re.finditer(r"(?:const|let|var)\s+([\w$]+)\s*=\s*JSON\.parse\(\s*open\(\s*['\"]([^'\"]+\.json)['\"]\s*\)\s*\)", code):
        json_files[m.group(1)] = (path.parent / m.group(2)).resolve()
    return Module(path, src, code, skel, _parse_functions(code, skel), imports, namespaces, broken, json_files)


# ----------------------------------------------------------------------------- calls and URLs

_CALL = re.compile(r"(?<![\w$.])([A-Za-z_$][\w$]*)\s*\(")
_MEMBER_CALL = re.compile(r"(?<![\w$])([A-Za-z_$][\w$]*)\s*\.\s*([A-Za-z_$][\w$]*)\s*\(")
_HTTP_VERB = re.compile(r"(?<![\w$])(?:http|request|requestContext|apiContext|ctx|api|this\s*\.\s*request)\s*\.\s*(get|post|put|patch|del|delete|head)\s*\(")
_HTTP_REQUEST = re.compile(r"(?<![\w$])(?:http|request)\s*\.\s*(?:request|asyncRequest|fetch)\s*\(")
_METHOD_KEY = re.compile(r"(?<![\w$])method\s*:\s*['\"`](GET|POST|PUT|PATCH|DELETE|HEAD)['\"`]")
_METHOD_TUPLE = re.compile(r"\[\s*['\"](GET|POST|PUT|PATCH|DELETE|HEAD)['\"]\s*,")


def calls_in(mod: Module, start: int, end: int) -> set[str]:
    names = set()
    for m in _CALL.finditer(mod.skel, start, end):
        if m.group(1) in KEYWORDS or re.search(r"\bfunction\s*\*?\s*$", mod.skel[max(0, m.start() - 20):m.start()]):
            continue  # a declaration, not a call
        names.add(m.group(1))
    for m in _MEMBER_CALL.finditer(mod.skel, start, end):
        if m.group(1) in mod.namespaces:
            names.add(f"{m.group(1)}.{m.group(2)}")
    return names


def http_calls(mod: Module, start: int, end: int) -> list[HttpCall]:
    out: list[HttpCall] = []
    for m in _HTTP_VERB.finditer(mod.skel, start, end):
        verb = m.group(1).upper()
        verb = {"DEL": "DELETE"}.get(verb, verb)
        args = split_args(mod.code, mod.skel, m.end(), match_close(mod.skel, m.end() - 1))
        if args:
            out.append(HttpCall(verb, args[0], m.start()))
    for m in _HTTP_REQUEST.finditer(mod.skel, start, end):
        args = split_args(mod.code, mod.skel, m.end(), match_close(mod.skel, m.end() - 1))
        if len(args) >= 2 and re.fullmatch(r"['\"`](\w+)['\"`]", args[0]):
            out.append(HttpCall(args[0][1:-1].upper(), args[1], m.start()))
        elif args:  # request.fetch(url, { method: 'POST' })
            meth = re.search(r"method\s*:\s*['\"`](\w+)['\"`]", " ".join(args[1:]))
            out.append(HttpCall(meth.group(1).upper() if meth else "GET", args[0], m.start()))
    for m in _METHOD_TUPLE.finditer(mod.code, start, end):
        args = split_args(mod.code, mod.skel, m.end(), match_close(mod.skel, m.start() + mod.code[m.start():].index("[")))
        if args:
            out.append(HttpCall(m.group(1), args[0], m.start()))
    for m in _METHOD_KEY.finditer(mod.code, start, end):
        # the enclosing object literal: nearest unmatched '{' before the key
        depth, i = 0, m.start()
        while i > start:
            i -= 1
            c = mod.skel[i]
            if c == "}":
                depth += 1
            elif c == "{":
                if depth == 0:
                    break
                depth -= 1
        close = match_close(mod.skel, i) if mod.skel[i] == "{" else m.end()
        url = re.search(r"(?<![\w$])url\s*:\s*", mod.code[i:close])
        if url:
            args = split_args(mod.code, mod.skel, i + url.end(), close)
            if args:
                out.append(HttpCall(m.group(1), args[0], m.start()))
    out.sort(key=lambda c: c.pos)
    return out


@dataclass(frozen=True)
class Route:
    method: str
    service: str | None
    path: str  # with X for every dynamic segment
    fixed_host: str | None = None


def _service_from_name(name: str) -> str | None:
    low = name.lower()
    for hint, service in NAME_HINTS:
        if hint in low:
            return service
    return None


def _json_value(file: Path, keys: list[str]) -> str | None:
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    for k in keys:
        if not isinstance(data, dict) or k not in data:
            return None
        data = data[k]
    return data if isinstance(data, str) and data.startswith("http") else None  # only URLs, never other values


class Resolver:
    """Resolves URL expressions of one module to (service, path) routes."""

    def __init__(self, mod: Module):
        self.mod = mod

    def _assignment(self, name: str, before: int, scope: tuple[int, int]) -> str | None:
        rx = re.compile(rf"(?<![\w$.])(?:(?:const|let|var)\s+)?{re.escape(name)}\s*(?::[^=\n]+)?=(?!=|>)\s*")
        best = None
        for m in rx.finditer(self.mod.skel, scope[0], before):
            best = m
        if best is None:
            return None
        end, depth = best.end(), 0
        while end < len(self.mod.skel):
            c = self.mod.skel[end]
            if c in "([{":
                depth += 1
            elif c in ")]}":
                if depth == 0:
                    break
                depth -= 1
            elif c in ";\n" and depth == 0 and self.mod.code[best.end():end].strip():
                break
            end += 1
        return self.mod.code[best.end():end].strip()

    def scope_of(self, pos: int) -> tuple[int, int]:
        for f in self.mod.functions.values():
            if f.start <= pos < f.end:
                return (f.start, f.end)
        return (0, len(self.mod.src))

    def bases(self, expr: str, pos: int, depth: int = 0) -> list[tuple[str | None, str, str | None]]:
        """Possible (service, path prefix, fixed host) for a base-URL expression."""
        expr = expr.strip()
        if depth > 25 or not expr:
            return [(None, "", None)]
        m = re.match(r"(?:getUrlService|resolveServiceBaseUrl|getServiceUrl|serviceUrl|baseUrl)\s*\(\s*['\"](\w+)['\"]", expr)
        if m:
            return [(HOST_SERVICES.get(m.group(1).lower(), m.group(1).lower()), "", None)]
        lit = re.fullmatch(r"(['\"`])(.*)\1", expr, re.S)
        if lit and lit.group(2).startswith("https://"):
            return [self._absolute(lit.group(2))]
        m = re.fullmatch(r"([\w$]+)((?:\s*\.\s*[\w$]+|\s*\[\s*['\"][\w$]+['\"]\s*\])+)", expr)
        if m and m.group(1) in self.mod.json_files:
            keys = re.findall(r"[\w$]+", m.group(2))
            value = _json_value(self.mod.json_files[m.group(1)], keys)
            if value:
                return [self._absolute(value)]
            return [(_service_from_name(m.group(2)), "", None)]
        m = re.match(r"([\w$.\[\]'\"]+?)\s*\.\s*replace\s*\(", expr)  # config.baseUrlPOD.replace('proscloud', CLOUD)
        if m:
            return self.bases(m.group(1), pos, depth + 1)
        m = re.fullmatch(r"([\w$]+)\s*\(\s*\)", expr)
        if m and m.group(1) in self.mod.functions:
            f = self.mod.functions[m.group(1)]
            ret = re.search(r"\breturn\s+", self.mod.skel[f.start:f.end])
            if ret:
                start = f.start + ret.end()
                stmt = self.mod.code[start:self.mod.code.find("\n", start)].rstrip("; ")
                return self.url_routes_base(stmt, start, depth + 1)
        m = re.fullmatch(r"[\w$]+", expr)
        if m:
            value = self._assignment(expr, pos, self.scope_of(pos)) or self._assignment(expr, len(self.mod.src), (0, len(self.mod.src)))
            if value and value != expr:
                cond = re.fullmatch(r"\(?\s*[^?]+\?\s*([\w$]+)\s*:\s*([\w$]+)\s*\)?", value)
                if cond:
                    return self.bases(cond.group(1), pos, depth + 1) + self.bases(cond.group(2), pos, depth + 1)
                got = self.url_routes_base(value, pos, depth + 1)
                if any(s for s, _, _ in got):
                    return got
            return [(_service_from_name(expr), "", None)]
        return [(_service_from_name(expr), "", None)]

    def url_routes_base(self, expr: str, pos: int, depth: int) -> list[tuple[str | None, str, str | None]]:
        """An expression that is itself a URL (template, literal or concatenation) used as a base."""
        out = []
        for service, path, host in self._expand(expr, pos, depth):
            out.append((service, path, host))
        return out or [(None, "", None)]

    def _absolute(self, url: str) -> tuple[str | None, str, str | None]:
        m = re.match(r"https://([^/]+)(/.*)?$", url)
        if not m:
            return (None, "", None)
        host, rest = m.group(1), m.group(2) or ""
        service, fixed = None, None
        if "${" not in host:
            label = host.split(".")[0].removesuffix("-pps")
            service = HOST_SERVICES.get(label)
            if _FIXED_HOST.match(f"https://{host}"):
                fixed = host
        rest = rest.removeprefix("/api") if rest.startswith("/api") else rest
        return (service, rest, fixed)

    def _expand(self, expr: str, pos: int, depth: int) -> list[tuple[str | None, str, str | None]]:
        expr = expr.strip()
        if depth > 25:
            return [(None, "", None)]
        branches = _ternary(expr)
        if branches:  # version === 'v2' ? `${base}/${version}` : `${base}`
            literals = dict(re.findall(r"([\w$]+)\s*===?\s*['\"]([^'\"]+)['\"]", branches[0]))
            out = []
            for branch in branches[1:]:
                for literal, value in literals.items():
                    branch = re.sub(rf"\$\{{\s*{re.escape(literal)}\s*\}}", value, branch)
                out.extend(self._expand(branch, pos, depth + 1))
            return out
        if "+" in expr and not expr.startswith("`"):
            parts = [p.strip() for p in re.split(r"\+(?=(?:[^'\"`]*['\"`][^'\"`]*['\"`])*[^'\"`]*$)", expr)]
            if len(parts) > 1:
                heads = self.bases(parts[0], pos, depth + 1) if not re.match(r"['\"`]", parts[0]) else self._expand(parts[0], pos, depth + 1)
                tail = "".join(re.sub(r"^['\"`]|['\"`]$", "", p) if re.match(r"['\"`]", p) else "X" for p in parts[1:])
                return [(s, p + tail, h) for s, p, h in heads]
        lit = re.fullmatch(r"(['\"])(.*)\1", expr, re.S)
        if lit:
            text = lit.group(2)
            return [self._absolute(text)] if text.startswith("https://") else [(None, text, None)]
        if not expr.startswith("`") or not expr.endswith("`"):
            return self.bases(expr, pos, depth + 1)
        body = expr[1:-1]
        pieces = _template_pieces(body)
        if not pieces:
            return [(None, "", None)]
        heads: list[tuple[str | None, str, str | None]]
        first_kind, first = pieces[0]
        rest = pieces[1:]
        if first_kind == "expr":
            heads = self.bases(first, pos, depth + 1)
        elif first.startswith("https://"):
            # absolute template: host may itself contain ${service}
            text = "".join(p if k == "text" else "${" + p + "}" for k, p in pieces)
            return [self._absolute(_strip_host_templates(text))]
        else:
            heads, rest = [(None, "", None)], pieces
        variants = [""]
        for kind, piece in rest:
            if kind == "text":
                variants = [v + piece for v in variants]
                continue
            parts = _ternary(piece)
            if parts:
                # `${version === 'v2' ? `/${version}` : ''}` or `${qs ? `?${qs}` : ''}`: one variant per branch
                literals = dict(re.findall(r"([\w$]+)\s*===?\s*['\"]([^'\"]+)['\"]", parts[0]))

                def fill(text: str) -> str:
                    text = re.sub(r"\$\{\s*([\w$]+)\s*\}", lambda m: literals.get(m.group(1), "X"), text)
                    return re.sub(r"\$\{[^}]*\}", "X", text)

                options = []
                for branch in parts[1:]:
                    lit = re.fullmatch(r"(['\"`])(.*)\1", branch.strip(), re.S)
                    options.append(fill(lit.group(2)) if lit else ("" if not branch.strip() else "X"))
                variants = [v + o for v in variants for o in options]
            else:
                variants = [v + "X" for v in variants]
        return [(s, p + v, h) for s, p, h in heads for v in variants]

    def routes(self, call: HttpCall) -> list[Route]:
        out = []
        for service, path, host in self._expand(call.url, call.pos, 0):
            out.append(Route(call.method, service, normalize_path(path), host))
        return out


def _ternary(expr: str) -> list[str] | None:
    """[condition, when true, when false] for a top-level `a ? b : c` expression, else None."""
    expr = expr.strip()
    if expr.startswith("(") and match_close(mask(expr)[1], 0) == len(expr) - 1:
        expr = expr[1:-1].strip()
    ranges: list[tuple[int, int]] = []
    _, skeleton = mask(expr, ranges)
    skel = list(skeleton)
    for a, b in ranges:  # nothing inside a template literal (not even its ${ } expressions) is top level
        skel[a:b] = " " * (b - a)
    skel = "".join(skel)
    depth, question = 0, -1
    for i, c in enumerate(skel):
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif depth == 0 and c == "?" and skel[i + 1:i + 2] not in ("?", ".") and skel[i - 1:i] != "?":
            question = i
            break
    if question < 0:
        return None
    depth = 0
    for j in range(question + 1, len(skel)):
        c = skel[j]
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif depth == 0 and c == ":":
            return [expr[:question].strip(), expr[question + 1:j].strip(), expr[j + 1:].strip()]
    return None


def _template_pieces(body: str) -> list[tuple[str, str]]:
    pieces, i, text = [], 0, ""
    while i < len(body):
        if body.startswith("${", i):
            depth, j = 1, i + 2
            while j < len(body) and depth:
                if body[j] == "{":
                    depth += 1
                elif body[j] == "}":
                    depth -= 1
                j += 1
            if text:
                pieces.append(("text", text))
                text = ""
            pieces.append(("expr", body[i + 2:j - 1].strip()))
            i = j
            continue
        text += body[i]
        i += 1
    if text:
        pieces.append(("text", text))
    return pieces


def _strip_host_templates(url: str) -> str:
    m = re.match(r"(https://[^/]*)(.*)", url)
    return url if not m else m.group(1) + re.sub(r"\$\{[^}]*\}", "X", m.group(2))


def normalize_path(path: str) -> str:
    path = path.split("?", 1)[0].split("#", 1)[0]
    path = re.sub(r"\$\{[^}]*\}", "X", path)
    path = re.sub(r"\{[^}/]*\}", "X", path)
    path = re.sub(r"<[^>/]*>", "X", path)
    path = re.sub(r"/{2,}", "/", path)
    path = re.sub(r"^/api(?=/)", "", path)  # base URL given without /api
    return path.rstrip("/") or "/"


# ----------------------------------------------------------------------------- matching to the specs


def match_route(route: Route) -> openapi.Operation | None:
    path = route.path if route.path.startswith("/") else "/" + route.path
    if route.service:
        op = openapi.match_concrete(route.service, route.method, path)
        if op:
            return op
    candidates = []
    for service in sorted({o.service for o in openapi.load_operations()}):
        op = openapi.match_concrete(service, route.method, path)
        if op:
            candidates.append(op)
    if route.service is None and len({c.service for c in candidates}) > 1:
        # the uom spec repeats conversion routes that only conversion serves (verified-behavior.yaml)
        candidates = [c for c in candidates if c.service != "uom"] if not path.startswith("/pop/uom") else candidates
    services = {c.service for c in candidates}
    if len(services) == 1 and (route.service is None or route.service in services):
        return candidates[0]
    if route.service is None and not candidates:
        return _match_suffix(route.method, path)
    return None


def _match_suffix(method: str, path: str) -> openapi.Operation | None:
    """Base URL unknown (a base that already holds the start of the route): the unique operation whose route
    ends with this path. Only for paths with at least two literal segments, to avoid guessing."""
    if sum(1 for seg in path.split("/") if seg and seg != "X") < 2:
        return None
    hits = [op for op in openapi.load_operations()
            if op.method == method and (op.service != "uom" or path.startswith("/pop"))
            and re.fullmatch(rf"(?:/[^/]+)*?{op.path_regex().pattern}", path)]
    return hits[0] if len(hits) == 1 else None


# ----------------------------------------------------------------------------- entry scripts


@dataclass
class EntryFacts:
    file: str
    ops: set[str] = field(default_factory=set)
    teardown_ops: set[str] = field(default_factory=set)
    unmatched: set[str] = field(default_factory=set)
    env: set[str] = field(default_factory=set)
    fixed_hosts: set[str] = field(default_factory=set)
    accounts: dict[str, str] = field(default_factory=dict)  # service-account GUID -> default | fixed
    opens: set[str] = field(default_factory=set)  # literal files opened (configs, data)
    key_from_env: set[str] = field(default_factory=set)  # env vars whose value is opened as a key file
    executors: set[str] = field(default_factory=set)
    latency_thresholds: bool = False
    broken_imports: set[str] = field(default_factory=set)
    modules: set[str] = field(default_factory=set)
    name_env: dict[str, str] = field(default_factory=dict)  # object-naming env var -> code | none | literal (its default)

    def as_dict(self) -> dict:
        out: dict = {"ops": sorted(self.ops)}
        for name in ("teardown_ops", "unmatched", "env", "fixed_hosts", "opens", "key_from_env", "executors",
                     "broken_imports", "modules"):
            value = getattr(self, name)
            if value:
                out[name] = sorted(value)
        if self.accounts:
            out["accounts"] = dict(sorted(self.accounts.items()))
        if self.name_env:
            out["name_env"] = dict(sorted(self.name_env.items()))
        if self.latency_thresholds:
            out["latency_thresholds"] = True
        return out


ENTRY_FUNCTIONS = ("default", "setup", "teardown", "handleSummary")


def _table_routes(mod: Module) -> list[tuple[str, str]]:
    """Endpoint tables such as [{service: 'dimension', endpoints: [{path: '/dimensions'}]}]: (service, path) pairs,
    each path assigned to the nearest preceding service key."""
    marks = [(m.start(), "service", m.group(1)) for m in re.finditer(r"(?<![\w$])service\s*:\s*['\"](\w+)['\"]", mod.code)]
    marks += [(m.start(), "path", m.group(1)) for m in re.finditer(r"(?<![\w$])path\s*:\s*['\"](/[^'\"]*)['\"]", mod.code)]
    out, current = [], None
    for _, kind, value in sorted(marks):
        if kind == "service":
            current = HOST_SERVICES.get(value.lower(), value.lower())
        elif current:
            out.append((current, value))
    return out


def is_entry(path: Path) -> bool:
    """k6 script (default export function or exported options) or Playwright/k6 spec file."""
    if path.name.endswith((".spec.ts", ".spec.js")):
        return True
    if path.suffix not in (".js", ".mjs"):
        return False
    code, _ = mask(path.read_text(encoding="utf-8", errors="ignore"))
    return bool(re.search(r"export\s+default\s+(?:async\s+)?function\b|export\s+(?:const|let|var)\s+options\b", code))


def scan_entry(path: Path, root: Path) -> EntryFacts:
    facts = EntryFacts(path.relative_to(root).as_posix())
    seen: set[tuple[Path, str]] = set()
    entry = load_module(path)
    exec_names = set(re.findall(r"\bexec\s*:\s*['\"]([\w$]+)['\"]", entry.code))
    queue: list[tuple[Module, str | None, bool]] = [(entry, None, False)]  # (module, function or None = top level, teardown)
    for name in [*ENTRY_FUNCTIONS, *sorted(exec_names)]:
        if name in entry.functions:
            queue.append((entry, name, name == "teardown"))
    visited_modules: set[Path] = set()
    while queue:
        mod, fname, in_teardown = queue.pop()
        key = (mod.path, f"{fname}|{in_teardown}")
        if key in seen:
            continue
        seen.add(key)
        if mod.path not in visited_modules:
            visited_modules.add(mod.path)
            _module_facts(mod, facts, root)
            # module top level runs at import (init context): its calls count
            if mod is not entry:
                queue.append((mod, None, False))
        spans = [(mod.functions[fname].start, mod.functions[fname].end)] if fname else mod.spans_outside_functions()
        resolver = Resolver(mod)
        for start, end in spans:
            for call in http_calls(mod, start, end):
                routes = resolver.routes(call)
                if all(r.service is None and r.path in ("/", "X") for r in routes):
                    # data-driven URL (step.url, a wrapper's parameter): use the module's endpoint table, if any
                    routes = [Route(call.method, svc, normalize_path(p)) for svc, p in _table_routes(mod)]
                for route in routes:
                    if route.fixed_host:
                        facts.fixed_hosts.add(route.fixed_host)
                    if route.path in ("/", "", "X") or "/oauth2/token" in route.path or "/login/" in route.path:
                        continue
                    op = match_route(route)
                    if op:
                        facts.ops.add(op.key)
                        if in_teardown:
                            facts.teardown_ops.add(op.key)
                    else:
                        facts.unmatched.add(f"{route.method} {route.service or '?'} {route.path}")
            for name in calls_in(mod, start, end):
                if "." in name:
                    ns, member = name.split(".", 1)
                    target = mod.namespaces.get(ns)
                    if target:
                        tmod = load_module(target)
                        if member in tmod.functions:
                            queue.append((tmod, member, in_teardown))
                    continue
                if name in mod.functions and name != fname:
                    queue.append((mod, name, in_teardown))
                elif name in mod.imports:
                    target, orig = mod.imports[name]
                    if target is None:
                        continue
                    tmod = load_module(target)
                    if orig in tmod.functions:
                        queue.append((tmod, orig, in_teardown))
    return facts


def _module_facts(mod: Module, facts: EntryFacts, root: Path) -> None:
    try:
        facts.modules.add(mod.path.relative_to(root).as_posix())
    except ValueError:
        facts.modules.add(mod.path.name)
    facts.broken_imports.update(mod.broken_imports)
    for rx in _ENV_PATTERNS:
        facts.env.update(rx.findall(mod.code))
    for m in _ENV_DEFAULT.finditer(mod.code):
        var = m.group(1) or m.group(2)
        if not _NAME_VAR.fullmatch(var):
            continue
        kind = name_default_kind(m.group(4) if m.group(3) else None)
        if _NAME_KIND_RANK[kind] >= _NAME_KIND_RANK.get(facts.name_env.get(var, "code"), 0):
            facts.name_env[var] = kind
    for m in re.finditer(r"\bopen\(\s*['\"]([^'\"]+)['\"]", mod.code):
        facts.opens.add(m.group(1))
    for var in set(re.findall(r"\bopen\(\s*([A-Za-z_$][\w$]*)\s*\)", mod.code)):
        # open(PRIVATE_KEY) where PRIVATE_KEY = __ENV.PRIVATE_KEY || '<default path>': the key path comes from env
        for value in re.findall(rf"(?<![\w$.]){re.escape(var)}\s*=\s*([^;\n]+)", mod.code):
            facts.key_from_env.update(re.findall(r"__ENV\s*\.\s*(\w+)", value))
    for line in mod.code.splitlines():
        for guid in re.findall(rf"['\"]({_GUID})['\"]", line):
            if re.search(r"(?i)service_?account|sa_?id|serviceAccount", line):
                kind = "default" if re.search(r"__ENV|process\.env|DEFAULT", line) else "fixed"
                facts.accounts.setdefault(guid.lower(), kind)
    facts.executors.update(re.findall(r"executor\s*:\s*['\"]([\w-]+)['\"]", mod.code))
    if re.search(r"thresholds\s*:\s*\{[\s\S]{0,400}?http_req_duration\s*:\s*\[\s*[`'\"]\s*(?:p\(|avg|med|max)", mod.code):
        facts.latency_thresholds = True
    for m in _FIXED_HOST.finditer(mod.code):
        facts.fixed_hosts.add(m.group(0).removeprefix("https://"))


def entries(root: Path, include: Iterable[str] = ("**/*",)) -> list[Path]:
    found: set[Path] = set()
    for pattern in include:
        for p in root.glob(pattern):
            if p.is_file() and p.suffix in SOURCE_SUFFIXES and "node_modules" not in p.parts and is_entry(p):
                found.add(p)
    return sorted(found)
