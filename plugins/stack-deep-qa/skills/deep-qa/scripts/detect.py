"""Find which surfaces a project has (web, android, ios, api, mcp, cli, telegram) and draft a scope from them.

Read-only: the walk uses `os.scandir`, never follows a symlink, skips dependency and build folders, and
stops at `MAX_FILES` files. `--write` saves `.deep-qa/cache/surfaces.json`; `--draft` also asks the guard
to write `.deep-qa/scope.draft.yml`. Nothing here writes `scope.yml`; the human reviews the draft and saves it.
Exit codes: 0 ok, 2 bad argument or a guard refusal that exits 2, 5 state or guard could not run; any other
guard exit code is passed through.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import json
import os
import re
import stat
import subprocess
from collections import deque
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from common import guard_argv, paths, write_json_atomic  # noqa: E402
from state import init_state  # noqa: E402

SKIP_DIRS = {".git", "node_modules", ".next", "dist", "build", "out", ".venv", "venv", "__pycache__", "vendor",
             "Pods", ".gradle", "target", ".deep-qa", ".expo", ".turbo", "coverage"}
MAX_FILES = 5000
MAX_MANIFEST_BYTES = 2 * 1024 * 1024
SNIFF_BYTES = 2048
MAX_IMPORT_HITS = 200                      # Python files with an `import argparse` that are remembered
# An `import argparse` under one of these folders (or in one of these files) is a helper, not the product's CLI. `bench*` is a prefix.
NOT_PRODUCT_DIRS = {"tests", "test", "testing", "docs", "doc", "examples", "example", "scripts", "script", "tools", "migrations", "third_party",
                    "site-packages", ".tox", ".nox"}
NOT_PRODUCT_FILES = {"setup.py", "conftest.py", "noxfile.py", "manage.py"}
MARKER_FILES = {"__main__.py", "cli.py", "main.py"}     # a file that makes a package or a project a program
IMPORT_BYTES = 16384                       # how far into a Python file the `import argparse` line is looked for
MAX_ID = 64                                # the longest name a scope target of kind mcp or cli accepts
MAX_EVIDENCE = 20
MAX_LINE = 4096
CONSOLE_WINDOW = 4096
GUARD_TIMEOUT_S = 60
SCHEMA = "deep-qa/surfaces@1"

NPM_DEP_KEYS = ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies")
WEB_META_PKGS = {"next", "nuxt", "@sveltejs/kit", "@remix-run/react", "astro", "@angular/core"}

# ecosystem tables: package name -> [(surface, framework)]
NPM_SIGNALS: Dict[str, List[Tuple[str, str]]] = {
    "next": [("web", "nextjs")], "nuxt": [("web", "nuxt")], "@sveltejs/kit": [("web", "sveltekit")],
    "@remix-run/react": [("web", "remix")], "astro": [("web", "astro")], "@angular/core": [("web", "angular")],
    "payload": [("web", "payload"), ("api", "payload")], "directus": [("web", "directus"), ("api", "directus")],
    "express": [("api", "express")], "@nestjs/core": [("api", "nestjs")], "fastify": [("api", "fastify")],
    "hono": [("api", "hono")],
    "graphql": [("api", "graphql")], "@apollo/server": [("api", "graphql")], "graphql-yoga": [("api", "graphql")],
    "@grpc/grpc-js": [("api", "grpc")],
    "@modelcontextprotocol/sdk": [("mcp", "mcp-ts")], "fastmcp": [("mcp", "mcp-ts")], "mcp-framework": [("mcp", "mcp-ts")],
    "commander": [("cli", "commander")], "yargs": [("cli", "yargs")], "ink": [("cli", "ink")],
    "grammy": [("telegram", "grammy")], "telegraf": [("telegram", "telegraf")],
    "node-telegram-bot-api": [("telegram", "node-telegram-bot-api")],
    "@telegram-apps/sdk": [("telegram", "mini-app")], "@twa-dev/sdk": [("telegram", "mini-app")],
    "@tma.js/sdk": [("telegram", "mini-app")], "@tma.js/bridge": [("telegram", "mini-app")],
    "@telegram-apps/sdk-react": [("telegram", "mini-app")],
}
PY_SIGNALS: Dict[str, List[Tuple[str, str]]] = {
    "django": [("web", "django")], "fastapi": [("api", "fastapi")], "flask": [("api", "flask")],
    "djangorestframework": [("api", "drf")],
    "strawberry-graphql": [("api", "graphql")], "graphene": [("api", "graphql")], "ariadne": [("api", "graphql")],
    "grpcio": [("api", "grpc")],
    "mcp": [("mcp", "mcp-python")], "fastmcp": [("mcp", "mcp-python")],
    "click": [("cli", "click")], "typer": [("cli", "typer")], "argcomplete": [("cli", "argcomplete")],
    "textual": [("cli", "textual")],
    "aiogram": [("telegram", "aiogram")], "python-telegram-bot": [("telegram", "python-telegram-bot")],
    "pytelegrambotapi": [("telegram", "pytelegrambotapi")],
}
GO_SIGNALS: Dict[str, List[Tuple[str, str]]] = {
    "github.com/gin-gonic/gin": [("api", "go-http")], "github.com/labstack/echo": [("api", "go-http")],
    "github.com/gofiber/fiber": [("api", "go-http")],
    "github.com/mark3labs/mcp-go": [("mcp", "mcp-go")], "github.com/modelcontextprotocol/go-sdk": [("mcp", "mcp-go")],
    "github.com/spf13/cobra": [("cli", "cobra")], "github.com/urfave/cli/v3": [("cli", "urfave-cli")],
    "github.com/charmbracelet/bubbletea": [("cli", "bubbletea")],
}
CARGO_SIGNALS: Dict[str, List[Tuple[str, str]]] = {"rmcp": [("mcp", "mcp-rust")], "clap": [("cli", "clap")],
                                                   "ratatui": [("cli", "ratatui")]}

# How a CLI framework is explored (Task 10's `cli_discover.py` reads this table, the explorer passes the framework):
# a framework that completes its own words is asked to; the rest is read from `--help`; a TUI is driven, not asked.
CLI_DISCOVERY: Dict[str, str] = {
    "cobra": "cobra-complete", "argcomplete": "argcomplete", "urfave-cli": "urfave-completion", "clap": "clap-registration",
    "click": "help-only", "typer": "help-only", "argparse": "help-only", "commander": "help-only", "yargs": "help-only",
    "python-scripts": "help-only", "node-bin": "help-only",
    "ink": "tui", "bubbletea": "tui", "ratatui": "tui", "textual": "tui",
}
# "The strongest mode wins" when a project names several frameworks: the order, strongest first. A mode is stronger the more of the command tree the CLI itself will say
# without being read from a help text: Cobra answers for every command and flag, urfave v3 for commands and flags of the path, argcomplete for the words of one position, a
# clap hook only registers a script, help is a text to parse, and a TUI is driven (it adds no command tree). `cli_discover.py` and its test read this tuple.
CLI_DISCOVERY_ORDER: Tuple[str, ...] = ("cobra-complete", "urfave-completion", "argcomplete", "clap-registration", "help-only", "tui")


def strongest_cli_framework(frameworks: Iterable[str]) -> Optional[str]:
    """The framework among `frameworks` whose discovery mode is first in `CLI_DISCOVERY_ORDER`; the name that sorts first among equals, so the answer never depends on the order
    of the input. None when no name is a known CLI framework (an unknown name is ignored, never guessed)."""
    known = sorted({f for f in frameworks if isinstance(f, str) and f in CLI_DISCOVERY})
    if not known:
        return None
    return min(known, key=lambda f: (CLI_DISCOVERY_ORDER.index(CLI_DISCOVERY[f]), f))
COMPOSER_SIGNALS: Dict[str, List[Tuple[str, str]]] = {"laravel/framework": [("web", "laravel")]}
GEM_SIGNALS: Dict[str, List[Tuple[str, str]]] = {"rails": [("web", "rails")]}

COMPOSE_NAMES = {"docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"}
PY_WORD_FILES = ("pyproject.toml", "Pipfile", "setup.cfg", "setup.py")
GRADLE_FILES = ("build.gradle", "build.gradle.kts")
SPEC_EXTS = (".json", ".yaml", ".yml")
NATIVE_MOBILE = {"native-android", "native-ios"}
CROSS_PLATFORM_MOBILE = {"expo", "react-native", "flutter", "capacitor"}
NOT_SPEC_NAMES = {"package.json", "package-lock.json", "composer.json", "app.json", "app.config.json"}

_ID_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.\-]{0,127}")
_SPEC_NAME_RE = re.compile(r"(?:openapi|swagger)\.(?:json|ya?ml)")
# Hostile manifests must not make a regex backtrack for minutes: every pattern below is applied to one line
# at a time (`_lines` cuts a line at MAX_LINE) and has no nested or lazy quantifier over a repeated class.
_SPEC_BODY_RE = re.compile(r'^(?:openapi|swagger)[ \t]*:|"openapi"[ \t]*:', re.MULTILINE)
_FLUTTER_RE = re.compile(r"[ \t]+sdk:[ \t]*[\"']?flutter[\"']?[ \t]*(?:#.*)?")
_GRADLE_ID_RE = re.compile(r"""applicationId[ \t=]{0,16}["']([^"'\r\n]{1,128})["']""")
_PBX_ID_RE = re.compile(r'PRODUCT_BUNDLE_IDENTIFIER[ \t]{0,16}=[ \t]{0,16}"?([^;"\s]{1,128})"?[ \t]{0,16};')
_GO_REQ_RE = re.compile(r"[ \t]*(?:require[ \t]+)?(\S+)[ \t]+v\d")
_GO_MODULE_RE = re.compile(r"[ \t]*module[ \t]+[\"`]?([^\s\"`]{1,256})")
_ARGPARSE_RE = re.compile(r"[ \t]{0,32}(?:import[ \t]+argparse\b|from[ \t]+argparse[ \t]+import\b)")
_TOML_NAME_RE = re.compile(r"""[ \t]*name[ \t]*=[ \t]*["']([^"'\r\n]{1,128})["']""")
_CFG_NAME_RE = re.compile(r"[ \t]*name[ \t]*[=:][ \t]*([^\s#;]{1,128})")
_GEM_RE = re.compile(r"""[ \t]*gem[ \t]+["']([^"']+)["']""")
_TOML_HEADER_NAME_RE = re.compile(r"""[A-Za-z0-9_.\-"' ]+""")
_TOML_KEY_RE = re.compile(r"""^[ \t]*["']?([A-Za-z0-9_.\-]+)["']?[ \t]*=""")
_REQ_NAME_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._\-]*[A-Za-z0-9])?")
_CONSOLE_RE = re.compile(r"([A-Za-z0-9_.\-]{1,128})[ \t]{0,16}=[ \t]{0,16}[\w.]{1,256}:[\w.]+")
_NAME_CHARS = "a-z0-9_.\\-"


def _norm(name: str) -> str:
    """PEP 503 name: lower case, runs of `-`, `_` and `.` collapsed to one `-`."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _word_pattern(name: str) -> "re.Pattern[str]":
    body = "[-_.]+".join(re.escape(p) for p in name.split("-"))
    return re.compile("(?<![%s])%s(?![%s])" % (_NAME_CHARS, body, _NAME_CHARS))


PY_WORDS = {name: _word_pattern(name) for name in PY_SIGNALS}


def _valid_id(value: object) -> Optional[str]:
    if isinstance(value, str) and _ID_RE.fullmatch(value):
        return value
    return None


def _target_name(value: object) -> Optional[str]:
    """A project or package name a scope target of kind mcp or cli can carry: `_valid_id`, at most MAX_ID characters."""
    name = _valid_id(value)
    return name if name is not None and len(name) <= MAX_ID else None


def _read_text(path: str, limit: int = MAX_MANIFEST_BYTES) -> Optional[str]:
    """The text of a regular file of at most `limit` bytes, else None (never follows a symlink)."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, "rb", closefd=False) as f:
            raw = f.read(limit + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    if len(raw) > limit:
        return None
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None


def _read_head(path: str, limit: int = SNIFF_BYTES) -> Optional[str]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        return os.read(fd, limit).decode("utf-8", errors="ignore")
    except OSError:
        return None
    finally:
        os.close(fd)


def _json_object(text: Optional[str]) -> Optional[dict]:
    if text is None:
        return None
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _join(rel: str, name: str) -> str:
    return rel + "/" + name if rel else name


def _lines(text: str) -> List[str]:
    """The lines of `text`, each cut at MAX_LINE characters."""
    return [line[:MAX_LINE] for line in text.splitlines()]


def _toml_header(line: str) -> Optional[str]:
    """The section name of a `[section]` line (a trailing comment is allowed), else None."""
    s = line.split("#", 1)[0].strip()
    if len(s) < 3 or s[0] != "[" or s[-1] != "]" or s[1] == "[":
        return None
    name = s[1:-1].strip()
    if not _TOML_HEADER_NAME_RE.fullmatch(name):
        return None
    return name.replace('"', "").replace("'", "").replace(" ", "")


def _toml_sections(text: str) -> Dict[str, List[str]]:
    sections: Dict[str, List[str]] = {}
    current: Optional[str] = None
    for line in _lines(text):
        header = _toml_header(line)
        if header is not None:
            current = header
            sections.setdefault(current, [])
        elif current is not None:
            sections[current].append(line)
    return sections


def _toml_keys(lines: List[str]) -> List[str]:
    keys = []
    for line in lines:
        m = _TOML_KEY_RE.match(line)
        if m:
            keys.append(m.group(1))
    return keys


def _requirement_names(text: str) -> Set[str]:
    names: Set[str] = set()
    for line in _lines(text):
        line = line.strip()
        if not line or line.startswith(("#", "-")):
            continue
        m = _REQ_NAME_RE.match(line)
        if not m:
            continue
        rest = line[m.end():].lstrip()
        if rest and rest[0] not in "[=<>!~;,(@#":
            continue
        names.add(_norm(m.group(0)))
    return names


def _python_name(pyproject: Optional[str], setup_cfg: Optional[str]) -> Optional[str]:
    """The project name of a Python package: `[project]` or `[tool.poetry]` of pyproject.toml, else `[metadata]` of setup.cfg."""
    for text, headers, pattern in ((pyproject, ("project", "tool.poetry"), _TOML_NAME_RE), (setup_cfg, ("metadata",), _CFG_NAME_RE)):
        if not text:
            continue
        sections = _toml_sections(text)
        for header in headers:
            for line in sections.get(header, []):
                m = pattern.match(line)
                if m:
                    return _target_name(m.group(1))
    return None


def _script_name(pyproject: Optional[str], other: Sequence[str]) -> Optional[str]:
    if pyproject:
        sections = _toml_sections(pyproject)
        for header in ("project.scripts", "tool.poetry.scripts"):
            keys = _toml_keys(sections.get(header, []))
            if keys:
                return _valid_id(keys[0])
    for text in other:
        start = text.find("console_scripts")
        for _ in range(5):
            if start < 0:
                break
            window = text[start + len("console_scripts"):start + len("console_scripts") + CONSOLE_WINDOW]
            m = _CONSOLE_RE.search(window)
            if m:
                return _valid_id(m.group(1))
            start = text.find("console_scripts", start + 1)
    return None


class _Collector:
    def __init__(self) -> None:
        self.entries: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        self.compose: List[str] = []
        self.android_ids: List[Tuple[str, str]] = []
        self.ios_ids: List[Tuple[str, str]] = []
        self.argparse: List[Tuple[str, str]] = []      # (folder, file) of every Python file that imports argparse, outside the folders and files that are helpers
        self.markers: List[Tuple[str, str]] = []       # (folder, name) of every `__main__.py`, `cli.py` and `main.py` outside those folders
        self.pkg_dirs: Set[str] = set()                # folders with an `__init__.py`
        self.py_roots: Set[str] = set()                # folders with a Python manifest: where a project's own CLI is attributed

    def add(self, surface: str, framework: str, rel: str, file: str, signal: str,
            ids: Optional[Dict[str, str]] = None) -> None:
        entry = self.entries.setdefault((surface, framework, rel or "."), {"evidence": set(), "ids": {}})
        entry["evidence"].add((file, signal))
        if ids:
            entry["ids"].update(ids)

    def _lookup(self, found: List[Tuple[str, str]], path: str) -> Optional[str]:
        for d, value in sorted(found):
            if path == "." or d == path or d.startswith(path + "/"):
                return value
        return None

    def _fold_native(self) -> Dict[Tuple[str, str, str], Dict[str, Any]]:
        """Entries with each native mobile folder merged into the cross-platform app that contains it."""
        entries = {k: {"evidence": set(v["evidence"]), "ids": dict(v["ids"])} for k, v in self.entries.items()}
        for (surface, framework, path), e in sorted(self.entries.items()):
            if framework not in NATIVE_MOBILE:
                continue
            hosts = [k for k in entries if k[0] == surface and k[1] in CROSS_PLATFORM_MOBILE
                     and (k[2] == "." or path == k[2] or path.startswith(k[2] + "/"))]
            if not hosts:
                continue
            host = max(hosts, key=lambda k: len(k[2]) if k[2] != "." else 0)
            entries[host]["evidence"].update(e["evidence"])
            for key, value in e["ids"].items():
                entries[host]["ids"].setdefault(key, value)
            del entries[(surface, framework, path)]
        return entries

    def _project_of(self, rel: str) -> str:
        """The deepest folder with a Python manifest that holds `rel`, else the project root."""
        best = "."
        for root in self.py_roots:
            if root in ("", "."):
                continue
            if (rel == root or rel.startswith(root + "/")) and (best == "." or len(root) > len(best)):
                best = root
        return best

    def _is_program_dir(self, rel: str, name: str) -> bool:
        """Whether `name` in folder `rel` makes it a program: a `__main__.py` of a package or of the project, a `cli.py` or `main.py` at a package root or the project root."""
        rel = rel or "."
        project = self._project_of(rel) == rel
        top_package = rel in self.pkg_dirs and ("/".join(rel.split("/")[:-1]) or ".") not in self.pkg_dirs
        return project or top_package or (name == "__main__.py" and rel in self.pkg_dirs)

    def _fold_argparse(self, entries: Dict[Tuple[str, str, str], Dict[str, Any]]) -> None:
        """One `cli`/`argparse` entry per Python project whose `import argparse` is corroborated: the project declares a console entry point
        (`python-scripts`), or the folder of the import holds a program marker (`__main__.py`, `cli.py` or `main.py` at a package or project root).
        An import with neither is no CLI: it makes no surface. The files that import are the evidence; the project's other CLI entry names it."""
        declared = {path for (surface, framework, path) in entries if surface == "cli" and framework == "python-scripts"}
        marked = {rel or "." for rel, name in self.markers if self._is_program_dir(rel, name)}
        for rel, file in self.argparse:
            project = self._project_of(rel or ".")
            if project in declared or (rel or ".") in marked:
                e = entries.setdefault(("cli", "argparse", project), {"evidence": set(), "ids": {}})
                e["evidence"].add((file, "py:import-argparse"))
        for (surface, framework, path), e in entries.items():
            if framework == "argparse" and "cli" not in e["ids"]:
                for (other_surface, _, other_path), other in sorted(entries.items()):
                    if other_surface == "cli" and other_path == path and "cli" in other["ids"]:
                        e["ids"]["cli"] = other["ids"]["cli"]
                        break

    def result(self) -> List[Dict[str, Any]]:
        out = []
        entries = self._fold_native()
        self._fold_argparse(entries)
        for (surface, framework, path), e in sorted(entries.items(), key=lambda kv: (kv[0][2], kv[0][0], kv[0][1])):
            ids = dict(e["ids"])
            if surface in ("android", "ios") and surface not in ids:
                found = self._lookup(self.android_ids if surface == "android" else self.ios_ids, path)
                if found:
                    ids[surface] = found
            evidence = [{"file": f, "signal": s} for f, s in sorted(e["evidence"])][:MAX_EVIDENCE]
            out.append({"surface": surface, "framework": framework, "path": path, "evidence": evidence, "ids": ids})
        return out


def _table(c: _Collector, table: Dict[str, List[Tuple[str, str]]], names: Set[str], rel: str, file: str,
           prefix: str, ids_for: Optional[Dict[str, Dict[str, str]]] = None) -> None:
    for name, targets in table.items():
        if name in names:
            for surface, framework in targets:
                ids = (ids_for or {}).get(surface)
                c.add(surface, framework, rel, file, "%s:%s" % (prefix, name), ids)


def _package_json(c: _Collector, rel: str, base: str, data: dict, texts: Dict[str, Optional[str]]) -> None:
    file = _join(rel, "package.json")
    deps: Set[str] = set()
    for key in NPM_DEP_KEYS:
        value = data.get(key)
        if isinstance(value, dict):
            deps.update(k for k in value if isinstance(k, str))
    bin_value = data.get("bin")
    cli_name: Optional[str] = None
    has_bin = False
    if isinstance(bin_value, dict) and bin_value:
        has_bin = True
        first = next(iter(bin_value))
        cli_name = _valid_id(first)
    elif isinstance(bin_value, str) and bin_value:
        has_bin = True
        name = data.get("name")
        if isinstance(name, str):
            cli_name = _valid_id(name.rsplit("/", 1)[-1])
    package = data.get("name")
    mcp_name = _target_name(package.rsplit("/", 1)[-1]) if isinstance(package, str) else None
    npm_ids: Dict[str, Dict[str, str]] = {}
    if cli_name and len(cli_name) <= MAX_ID:
        npm_ids["cli"] = {"cli": cli_name}
    if mcp_name:
        npm_ids["mcp"] = {"mcp": mcp_name}
    _table(c, NPM_SIGNALS, deps, rel, file, "npm", npm_ids)

    mobile = False
    if "expo" in deps:
        mobile = True
        ids: Dict[str, Dict[str, str]] = {}
        for name in ("app.json", "app.config.json"):
            expo = (_json_object(texts.get(name)) or {}).get("expo")
            if not isinstance(expo, dict):
                continue
            for surface, section, key in (("android", "android", "package"), ("ios", "ios", "bundleIdentifier")):
                inner = expo.get(section)
                value = _valid_id(inner.get(key)) if isinstance(inner, dict) else None
                if value and surface not in ids:
                    ids[surface] = {surface: value}
        for surface in ("android", "ios"):
            c.add(surface, "expo", rel, file, "npm:expo", ids.get(surface))
    elif "react-native" in deps:
        mobile = True
        for surface in ("android", "ios"):
            c.add(surface, "react-native", rel, file, "npm:react-native")
    if "@capacitor/core" in deps:
        for surface, pkg in (("android", "@capacitor/android"), ("ios", "@capacitor/ios")):
            if pkg in deps:
                mobile = True
                c.add(surface, "capacitor", rel, file, "npm:%s" % pkg)

    web_meta = bool(deps & WEB_META_PKGS)
    if not web_meta and not mobile:
        for pkg, framework in (("vue", "vue"), ("react-dom", "react")):
            if pkg in deps:
                c.add("web", framework, rel, file, "npm:%s" % pkg)

    if has_bin:
        c.add("cli", "node-bin", rel, file, "package.json:bin", {"cli": cli_name} if cli_name else None)


def _gradle(c: _Collector, rel: str, name: str, text: str) -> None:
    file = _join(rel, name)
    m = None
    for line in _lines(text):
        m = _GRADLE_ID_RE.search(line)
        if m:
            break
    app_id = _valid_id(m.group(1)) if m and "$" not in m.group(1) else None
    if app_id:
        c.android_ids.append((rel or ".", app_id))
    if "com.android.application" in text:
        c.add("android", "native-android", rel, file, "gradle:com.android.application")


def _pbxproj(c: _Collector, rel: str, text: str) -> None:
    for line in _lines(text):
        for m in _PBX_ID_RE.finditer(line):
            if "$(" in m.group(1):
                continue
            value = _valid_id(m.group(1))
            if value:
                c.ios_ids.append((rel or ".", value))
                return


def _python(c: _Collector, rel: str, texts: Dict[str, Optional[str]]) -> None:
    others = [texts[n] or "" for n in ("setup.cfg", "setup.py") if texts.get(n)]
    script = _script_name(texts.get("pyproject.toml"), others)
    scripts_file = None
    scripts_headers = ("[project.scripts]", "[tool.poetry.scripts]")
    if script or any("console_scripts" in t for t in others) or any(h in (texts.get("pyproject.toml") or "") for h in scripts_headers):
        for n in ("pyproject.toml", "setup.cfg", "setup.py"):
            t = texts.get(n)
            if t and (any(h in t for h in scripts_headers) or "console_scripts" in t):
                scripts_file = n
                break
    if scripts_file:
        c.add("cli", "python-scripts", rel, _join(rel, scripts_file), "py:scripts", {"cli": script} if script else None)
    ids_for: Dict[str, Dict[str, str]] = {}
    if script:
        ids_for["cli"] = {"cli": script}
    project = _python_name(texts.get("pyproject.toml"), texts.get("setup.cfg"))
    if project:
        ids_for["mcp"] = {"mcp": project}
    for name, text in sorted(texts.items()):
        if not text:
            continue
        file = _join(rel, name)
        if name.startswith("requirements") and name.endswith(".txt"):
            found = _requirement_names(text)
        elif name in PY_WORD_FILES:
            lowered = text.lower()
            found = {pkg for pkg, pat in PY_WORDS.items() if pat.search(lowered)}
        else:
            continue
        _table(c, PY_SIGNALS, found, rel, file, "py", ids_for)


def _go_name(text: str) -> Optional[str]:
    """The last element of the `module` path of go.mod, without a trailing major-version element (`/v2`)."""
    for line in _lines(text):
        m = _GO_MODULE_RE.match(line)
        if m:
            parts = [p for p in m.group(1).split("/") if p]
            if len(parts) > 1 and re.fullmatch(r"v[0-9]+", parts[-1]):
                parts.pop()
            return _target_name(parts[-1]) if parts else None
    return None


def _go(c: _Collector, rel: str, text: str) -> None:
    modules = [m.group(1) for m in (_GO_REQ_RE.match(line) for line in _lines(text)) if m]
    module = _go_name(text)
    for name, targets in GO_SIGNALS.items():
        if any(mod == name or mod.startswith(name + "/") for mod in modules):
            for surface, framework in targets:
                ids = {"mcp": module} if surface == "mcp" and module else None
                c.add(surface, framework, rel, _join(rel, "go.mod"), "go:%s" % name, ids)


def _cargo(c: _Collector, rel: str, text: str) -> None:
    names: Set[str] = set()
    for header, lines in _toml_sections(text).items():
        if header == "dependencies":
            names.update(k.split(".", 1)[0] for k in _toml_keys(lines))
        elif header.startswith("dependencies."):
            names.add(header.split(".", 1)[1])
    _table(c, CARGO_SIGNALS, names, rel, _join(rel, "Cargo.toml"), "cargo")


def _scan(root: str, max_depth: int) -> Tuple[_Collector, bool]:
    c = _Collector()
    truncated = False
    files_seen = 0
    dirs_seen = 0
    queue = deque([("", 0)])
    while queue:
        rel, depth = queue.popleft()
        if dirs_seen >= MAX_FILES:
            truncated = True
            break
        dirs_seen += 1
        base = os.path.join(root, *rel.split("/")) if rel else root
        try:
            with os.scandir(base) as it:
                entries = []
                for entry in it:
                    if len(entries) >= MAX_FILES:
                        truncated = True
                        break
                    entries.append(entry)
        except OSError:
            continue
        entries.sort(key=lambda e: e.name)
        names: Dict[str, "os.DirEntry[str]"] = {}
        for entry in entries:
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if entry.name in SKIP_DIRS:
                        continue
                    if entry.name.endswith(".xcodeproj"):
                        c.add("ios", "native-ios", rel, _join(rel, entry.name), "xcodeproj")
                        text = _read_text(os.path.join(base, entry.name, "project.pbxproj"))
                        if text:
                            _pbxproj(c, rel, text)
                    elif depth < max_depth:
                        queue.append((_join(rel, entry.name), depth + 1))
                elif entry.is_file(follow_symlinks=False):
                    if files_seen >= MAX_FILES:
                        truncated = True
                        break
                    files_seen += 1
                    names[entry.name] = entry
            except OSError:
                continue
        _analyze_dir(c, rel, base, names)
        if truncated and files_seen >= MAX_FILES:
            break
    return c, truncated


def _analyze_dir(c: _Collector, rel: str, base: str, names: Dict[str, "os.DirEntry[str]"]) -> None:
    texts: Dict[str, Optional[str]] = {}

    def text(name: str) -> Optional[str]:
        if name not in texts:
            texts[name] = _read_text(os.path.join(base, name))
        return texts[name]

    for name in sorted(names):
        lower = name.lower()
        file = _join(rel, name)
        if name in COMPOSE_NAMES:
            c.compose.append(file)
        if _SPEC_NAME_RE.fullmatch(lower):
            c.add("api", "openapi", rel, file, "file:openapi")
        elif lower.endswith(SPEC_EXTS) and name not in NOT_SPEC_NAMES:
            try:
                small = names[name].stat(follow_symlinks=False).st_size <= MAX_MANIFEST_BYTES
            except OSError:
                small = False
            head = _read_head(os.path.join(base, name)) if small else None
            if head and _SPEC_BODY_RE.search(head):
                c.add("api", "openapi", rel, file, "file:openapi")
        if lower.endswith(".graphql"):
            c.add("api", "graphql", rel, file, "file:graphql")
        if lower.endswith(".proto"):
            c.add("api", "grpc", rel, file, "file:proto")

    if "package.json" in names:
        data = _json_object(text("package.json"))
        if data is not None:
            for aux in ("app.json", "app.config.json"):
                if aux in names:
                    text(aux)
            _package_json(c, rel, base, data, texts)
    if "composer.json" in names:
        data = _json_object(text("composer.json"))
        require = data.get("require") if data else None
        if isinstance(require, dict):
            _table(c, COMPOSER_SIGNALS, {k for k in require if isinstance(k, str)}, rel, _join(rel, "composer.json"),
                   "composer")
    if "Gemfile" in names and text("Gemfile"):
        _table(c, GEM_SIGNALS, {m.group(1) for m in (_GEM_RE.match(line) for line in _lines(texts["Gemfile"] or "")) if m}, rel, _join(rel, "Gemfile"), "gem")
    if "go.mod" in names and text("go.mod"):
        _go(c, rel, texts["go.mod"] or "")
    if "Cargo.toml" in names and text("Cargo.toml"):
        _cargo(c, rel, texts["Cargo.toml"] or "")
    for name in sorted(names):
        if (name.startswith("requirements") and name.endswith(".txt")) or name in PY_WORD_FILES:
            text(name)
    if any(texts.get(n) for n in texts if n.startswith("requirements") or n in PY_WORD_FILES):
        c.py_roots.add(rel or ".")
        _python(c, rel, {n: t for n, t in texts.items() if n.startswith("requirements") or n in PY_WORD_FILES})
    if "__init__.py" in names:
        c.pkg_dirs.add(rel or ".")
    parts = rel.split("/")
    if not NOT_PRODUCT_DIRS.intersection(parts) and not any(part.startswith("bench") for part in parts):
        for name in sorted(names):
            if name in MARKER_FILES and len(c.markers) < MAX_IMPORT_HITS:
                c.markers.append((rel, name))
            if (name.endswith(".py") and name not in NOT_PRODUCT_FILES and len(c.argparse) < MAX_IMPORT_HITS):
                head = _read_head(os.path.join(base, name), IMPORT_BYTES)
                if head and "argparse" in head and any(_ARGPARSE_RE.match(line) for line in _lines(head)):
                    c.argparse.append((rel, _join(rel, name)))
    if "pubspec.yaml" in names:
        body = text("pubspec.yaml")
        if body and any(_FLUTTER_RE.fullmatch(line) for line in _lines(body)):
            for surface in ("android", "ios"):
                c.add(surface, "flutter", rel, _join(rel, "pubspec.yaml"), "pubspec:sdk-flutter")
    for name in GRADLE_FILES:
        if name in names and text(name):
            _gradle(c, rel, name, texts[name] or "")
    if "Podfile" in names:
        c.add("ios", "native-ios", rel, _join(rel, "Podfile"), "Podfile")


def detect(root: Path, max_depth: int = 4) -> dict:
    """The surfaces found under `root`, as the `deep-qa/surfaces@1` document (all paths relative)."""
    c, truncated = _scan(os.fspath(root), max_depth)
    return {"schema": SCHEMA, "root": ".", "truncated": truncated, "surfaces": c.result(),
            "compose": sorted(set(c.compose))}


# ---------------------------------------------------------------- CLI

def _depth(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a non-negative integer") from None
    if number < 0:
        raise argparse.ArgumentTypeError("must be a non-negative integer")
    return number


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="detect.py", description="find the surfaces of a project and draft a scope")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    parser.add_argument("--max-depth", type=_depth, default=4, help="folder depth to scan (default 4)")
    parser.add_argument("--write", action="store_true", help="save .deep-qa/cache/surfaces.json")
    parser.add_argument("--draft", action="store_true",
                        help="implies --write; ask the guard to write .deep-qa/scope.draft.yml")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    root = Path(args.root) if args.root else Path.cwd()
    if not root.is_dir():
        sys.stderr.write("detect: --root is not a directory\n")
        return 2
    result = detect(root, args.max_depth)
    cache_file: Optional[Path] = None
    if args.write or args.draft:
        try:
            init_state(root)
            cache_file = paths.cache_dir(root) / "surfaces.json"
            write_json_atomic(cache_file, result)
        except paths.StateDirError as exc:
            sys.stderr.write("detect: %s\n" % exc)
            return 5
        except OSError as exc:
            sys.stderr.write("detect: cannot write state: %s\n" % type(exc).__name__)
            return 5
    sys.stdout.write(json.dumps(result, indent=2) + "\n")
    sys.stdout.flush()
    if args.draft and cache_file is not None:
        argv_guard = guard_argv("--root", str(root), "scope", "draft", "--surfaces", str(cache_file))
        try:
            done = subprocess.run(argv_guard, capture_output=True, text=True, timeout=GUARD_TIMEOUT_S)
        except (OSError, subprocess.TimeoutExpired) as exc:
            sys.stderr.write("detect: guard did not run: %s\n" % type(exc).__name__)
            return 5
        if done.stderr:
            sys.stderr.write(done.stderr)
        if done.returncode == 0 and done.stdout:
            sys.stderr.write(done.stdout)
        return done.returncode
    return 0


if __name__ == "__main__":
    sys.exit(main())
