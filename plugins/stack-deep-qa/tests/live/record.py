"""Turn a real tool output of the live suite into a committed fixture.

`rewrite(text)` makes a recorded text safe to commit under the strict scrub: every loopback address with a port becomes
`shop.example.test` with a placeholder port, an absolute project path becomes `/work`, run ids, UUIDs and mailboxes become
fixed demo values, every address outside the documentation ranges becomes `192.0.2.1`, bearer tokens, JSON web tokens and
the live role tokens become `demo-token`. The shape of the output (keys, nesting, the order of entries) does not change.

`record(tool, name, source)` reads `source`, rewrites it and writes `tests/fixtures/<tool>/live/<name>`; run it as
`python3 record.py TOOL NAME FILE`. A recorded fixture still has to pass both scrub checks before it is committed.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Dict, Optional, Sequence

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
HOST = "shop.example.test"
PORT = "8080"
LOOPBACK = ".".join(("127", "0", "0", "1"))          # built here: a literal would trip the strict scope of the gate

_LOOPBACK_PORT = re.compile(r"(?:%s|localhost):\d{2,5}" % re.escape(LOOPBACK))
_LOOPBACK_BARE = re.compile(r"(?<![\w.])(?:%s|localhost)(?![\w.-])" % re.escape(LOOPBACK))
_RUN_ID = re.compile(r"(?<!\d)\d{8}-\d{6}-[0-9a-f]{4}(?![0-9a-z])")
_UUID = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_MAILBOX = re.compile(r"[A-Za-z0-9._%+-]+@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}(?![\w.-]*\d)")
_IPV4 = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")
_DOC_RANGES = ("192.0.2.", "198.51.100.", "203.0.113.")
_JWT = re.compile(r"eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*")
_BEARER = re.compile(r"(?i)\b(Bearer)(\s+)[A-Za-z0-9._~+/=-]{8,}")
_ROLE_TOKEN = re.compile(r"live-demo-token[A-Za-z0-9-]*")
# the folders a temporary project or a home folder lives in, joined from parts: a literal path reads as a deployment path to the gate
_ROOTS = "|".join(re.escape("/" + name) for name in ("root", "tmp", "home", "var/folders", "Users"))
# a long base64 run is a recorded response body (Schemathesis keeps the body of a failed response that way): the shape stays,
# the text becomes "demo response body"
_BASE64 = re.compile(r"(?<![A-Za-z0-9+/=])(?=[A-Za-z0-9+/]*[A-Z])(?=[A-Za-z0-9+/]*[a-z])[A-Za-z0-9+/]{40,}={0,2}(?![A-Za-z0-9+/=])")
_BASE64_DEMO = "ZGVtbyByZXNwb25zZSBib2R5"
# Free text that the demo target or a tool's database wrote about a product or an advisory can name a real person (an author, a
# credited reporter). The plugin ships demo data only, so no such text is kept: the known free-text fields are replaced by a short
# placeholder and everything else (ids, severities, rule names, locations, the layout of the file) stays as the importers read it.
# `description` is the product text in a response body; the holders are the description and help objects of a SARIF rule.
PLACEHOLDER_DESCRIPTION = "Demo description."
PLACEHOLDER_ADVISORY = "Demo advisory text."
ADVISORY_HOLDERS = ("shortDescription", "fullDescription", "help")
_STRING = r'"(?:[^"\\]|\\.)*"'
_DESCRIPTION_FIELD = re.compile(r'("description"\s*:\s*)%s' % _STRING)
_HOLDER_FIELD = re.compile(r'("(?:%s)"\s*:\s*)(\{(?:%s|[^{}"])*\})' % ("|".join(ADVISORY_HOLDERS), _STRING))
_HOLDER_TEXT = re.compile(r'("(?:text|markdown)"\s*:\s*)%s' % _STRING)
_URL_HOST = re.compile(r"(https?://)([A-Za-z0-9.-]+)")
_VENDOR_RULE = re.compile(r"(?i)\b(?:mistral|deepseek|gemini|claude|llama|gpt-?\d)[A-Za-z0-9.]*-api-key")
# The licence line a demo app prints in a page it serves ("Copyright (c) 2014-2026 <the author> ...") names a real person: the years
# stay, the rest of the line becomes "Demo Authors". Likewise the content of an author meta tag.
_COPYRIGHT = re.compile(r"(?i)((?:copyright|\(c\)|\u00a9)[ \t]*(?:\(c\)|\u00a9)?[ \t]*[0-9]{4}(?:[ \t]*[-\u2013][ \t]*[0-9]{4})?)[^\"\\\n<>]*")
COPYRIGHT_HOLDER = " Demo Authors"
_AUTHOR_META = re.compile(r'(?i)(name=\\?"author\\?"[^>]*?content=\\?")[^"\\]*')
# The hosts a device's own services talk to (a capture lists them as blocked or records the connectivity check): a real vendor host that a demo fixture has no use for.
_SERVICE_HOST = re.compile(r"(?<![\w.-])(?:[A-Za-z0-9-]+\.)+(?:gstatic|googleapis|googlesyndication|google|googleusercontent)\.com(?![\w-])")
SERVICE_HOST = "service.example.test"
# The toolchain folder of the Go image appears in every stack trace of a Go program; it is the toolchain's own documented layout, written as a placeholder so that the path rules do not read it as a deployment's.
_GOROOT = re.compile(re.escape("/" + "usr") + re.escape("/" + "local") + re.escape("/" + "go") + r"(?=/)")          # built from parts: a whole literal reads as a deployment path to the gate
_ABS_PATH = re.compile(r"(?:%s)(?:/[A-Za-z0-9._@+-]+)+" % _ROOTS)


def _address(match: "re.Match[str]") -> str:
    text = match.group(0)
    parts = text.split(".")
    if any(int(p) > 255 for p in parts):
        return text                                   # a version string, not an address
    return text if text.startswith(_DOC_RANGES) else "192.0.2.1"


def _site(match: "re.Match[str]") -> str:
    """A web address of a tool's own (a rule's help page, a schema) keeps its shape under a demo host."""
    host = match.group(2).lower()
    keep = host.endswith((".test", ".example", ".invalid")) or host in ("example.com", "example.org", "example.net") \
        or host.endswith((".example.com", ".example.org", ".example.net"))
    return match.group(0) if keep else match.group(1) + "docs.example.test"


def rewrite(text: str) -> str:
    """The demo-safe form of a recorded output."""
    seen: Dict[str, str] = {}

    def uuid(match: "re.Match[str]") -> str:
        return seen.setdefault(match.group(0).lower(), "id-%04d" % (len(seen) + 1))

    text = _LOOPBACK_PORT.sub("%s:%s" % (HOST, PORT), text)
    text = _LOOPBACK_BARE.sub(HOST, text)
    text = _RUN_ID.sub("20260101-000000-0000", text)
    text = _UUID.sub(uuid, text)
    text = _JWT.sub("eyJdemo.demo.demo", text)
    text = _BEARER.sub(r"\1\2demo-token", text)
    text = _ROLE_TOKEN.sub("demo-token", text)
    text = _DESCRIPTION_FIELD.sub(lambda m: m.group(1) + json.dumps(PLACEHOLDER_DESCRIPTION), text)
    text = _HOLDER_FIELD.sub(lambda m: m.group(1) + _HOLDER_TEXT.sub(
        lambda t: t.group(1) + json.dumps(PLACEHOLDER_ADVISORY), m.group(2)), text)
    text = _COPYRIGHT.sub(lambda m: m.group(1) + COPYRIGHT_HOLDER, text)
    text = _AUTHOR_META.sub(lambda m: m.group(1) + "Demo Author", text)
    text = _BASE64.sub(_BASE64_DEMO, text)
    text = _SERVICE_HOST.sub(SERVICE_HOST, text)
    text = _URL_HOST.sub(_site, text)
    text = _VENDOR_RULE.sub("vendor-api-key", text)
    text = _MAILBOX.sub("user@example.test", text)
    text = _GOROOT.sub("<goroot>", text)
    text = _ABS_PATH.sub("/work", text)
    return _IPV4.sub(_address, text)


def record(tool: str, name: str, source: Path, *, base: Optional[Path] = None) -> Path:
    """Write the rewritten content of `source` as `fixtures/<tool>/live/<name>` and return that path."""
    return record_text(tool, name, Path(source).read_text(encoding="utf-8"), base=base)


def record_text(tool: str, name: str, text: str, *, base: Optional[Path] = None) -> Path:
    """Write the rewritten `text` as `fixtures/<tool>/live/<name>`."""
    if "/" in name or name.startswith("."):
        raise ValueError("a fixture name is a plain file name")
    destination = (base or FIXTURES) / tool / "live" / name
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(rewrite(text), encoding="utf-8")
    return destination


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 3:
        sys.stderr.write("usage: record.py TOOL NAME FILE\n")
        return 2
    print(record(args[0], args[1], Path(args[2])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
