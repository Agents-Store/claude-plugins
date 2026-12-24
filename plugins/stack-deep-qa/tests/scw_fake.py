"""A fake Scaleway API for the lease tests: the `opener` seam of `scw_api.Client`, a fake clock, and a fake command runner.

Nothing here touches the network, systemd or ssh. The answers are built from the recorded fixtures in `fixtures/scaleway/`
(offers, OS list, SSH keys) and from the hand-written server shapes (`server-ready.json`, `apple-server.json`).
"""
from __future__ import annotations

import copy
import json
import re
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import scw_api

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "scaleway"
SECRET = "scw-secret-key-for-tests-0001"
PROJECT = "project-demo"
RUN = "20261210-101500-abcd"


def fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class Clock:
    """Time that only moves when something sleeps."""

    def __init__(self, start: float) -> None:
        self.now_s = start
        self.slept: List[float] = []

    def now(self) -> float:
        return self.now_s

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now_s += seconds


class FakeScaleway:
    """The API, as far as `lease.py` uses it. Every request is recorded in `calls` as `(method, path, query, body)`."""

    def __init__(self, *, ready_after: int = 2, install_error: bool = False, fail_post: Optional[int] = None, post_lost: bool = False,
                 delete_failures: int = 0, secret: str = SECRET, project: str = PROJECT, offers: Optional[dict] = None,
                 delete_stays_alive: bool = False, late_list: int = 0, answer_tags: Optional[list] = None, answer_name: Optional[str] = None,
                 fail_body: Optional[dict] = None) -> None:
        self.calls: List[Tuple[str, str, Dict[str, List[str]], Optional[dict]]] = []
        self.servers: Dict[str, dict] = {}
        self.zone_of: Dict[str, str] = {}
        self.polls: Dict[str, int] = {}
        self.deleted: List[str] = []
        self.leaks: List[str] = []
        self.ready_after, self.install_error, self.fail_post, self.post_lost = ready_after, install_error, fail_post, post_lost
        self.delete_failures, self.delete_stays_alive = delete_failures, delete_stays_alive
        self.late_list, self.answer_tags, self.answer_name = late_list, answer_tags, answer_name       # lookups by name that answer nothing first; a POST answer with other tags or name
        self.secret, self.project = secret, project
        self.fail_body = fail_body                                      # the body of the refused order (`fail_post`, `apple_post_status`); None: `{"message": "the order failed"}`
        self.offers = offers if offers is not None else fixture("offers.json")
        self.os = fixture("os.json")
        self.keys = fixture("iam-ssh-keys.json")
        self.counter = 0
        self.apple: Dict[str, dict] = {}
        self.apple_zone: Dict[str, str] = {}
        self.patched: List[Tuple[str, dict]] = []
        self.stock: Dict[Tuple[str, str], str] = {}                       # (zone, type) -> stock word, over the recorded server types
        self.apple_ready_after = 2
        self.apple_polls: Dict[str, int] = {}
        self.apple_now: Callable[[], float] = lambda: 0.0                 # the test sets the fake clock: `deletable_at` is a day after the order
        self.apple_post_status: Optional[int] = None
        self.public_headers: List[Dict[str, str]] = []

    # ------------------------------------------------------------ seeding

    def add_metal(self, server_id: str, zone: str = "fr-par-2", tags: Optional[list] = None, name: str = "deepqa-x", project: Optional[str] = None,
                  status: str = "ready") -> dict:
        server = copy.deepcopy(fixture("server-ready.json"))
        server.update(id=server_id, zone=zone, tags=list(tags if tags is not None else []), name=name, status=status,
                      project_id=project or self.project)
        self.servers[server_id] = server
        self.zone_of[server_id] = zone
        self.polls[server_id] = 99
        return server

    def add_apple(self, server_id: str, zone: str = "fr-par-3", name: str = "deepqa-%s-4d5e6f" % RUN, deletable_at: Optional[str] = None) -> dict:
        server = copy.deepcopy(fixture("apple-server.json"))
        server.update(id=server_id, zone=zone, name=name)
        if deletable_at is not None:
            server["deletable_at"] = deletable_at
        self.apple[server_id] = server
        self.apple_zone[server_id] = zone
        return server

    # ------------------------------------------------------------ the seam

    def methods(self, method: str) -> List[Tuple[str, str, Dict[str, List[str]], Optional[dict]]]:
        return [c for c in self.calls if c[0] == method]

    def __call__(self, method: str, url: str, headers: Dict[str, str], body: Optional[bytes], timeout: float) -> Tuple[int, bytes]:
        parts = urllib.parse.urlsplit(url)
        query = urllib.parse.parse_qs(parts.query)
        data = json.loads(body.decode("utf-8")) if body else None
        self.calls.append((method, parts.path, query, data))
        assert parts.scheme == "https" and parts.netloc == "api.scaleway.com", url
        if parts.path.startswith("/product-catalog/"):                    # the public price list: no key goes with it
            self.public_headers.append(dict(headers))
            return 200, json.dumps(fixture("catalogue-apple.json")).encode("utf-8")
        if headers.get("X-Auth-Token") != self.secret:
            return 401, json.dumps({"message": "denied"}).encode()
        for text in (url, body.decode("utf-8") if body else ""):
            if self.secret in text:
                self.leaks.append(text[:80])
        status, answer = self._route(method, parts.path, query, data)
        return status, json.dumps(answer).encode("utf-8")

    # ------------------------------------------------------------ routes

    def _route(self, method: str, path: str, query: Dict[str, List[str]], data: Optional[dict]) -> Tuple[int, dict]:
        found = re.fullmatch(r"/baremetal/v1/zones/([a-z0-9-]+)/(offers|os|servers)(?:/([A-Za-z0-9._-]+))?", path)
        if found:
            zone, what, ident = found.groups()
            if what == "offers":
                return self._offers(zone, query)
            if what == "os":
                return 200, copy.deepcopy(self.os)
            return self._servers(method, zone, ident, query, data)
        if path == "/iam/v1alpha1/ssh-keys":
            return 200, copy.deepcopy(self.keys)
        found = re.fullmatch(r"/%s/zones/([a-z0-9-]+)/(server-types|os)" % re.escape(scw_api.APPLE), path)
        if found:
            return self._apple_catalogue(found.group(1), found.group(2))
        found = re.fullmatch(r"/%s/zones/([a-z0-9-]+)/servers(?:/([A-Za-z0-9._-]+))?" % re.escape(scw_api.APPLE), path)
        if found:
            return self._apple(method, found.group(1), found.group(2), data)
        return 404, {"message": "no route %s" % path}

    def _offers(self, zone: str, query: Dict[str, List[str]]) -> Tuple[int, dict]:
        block = self.offers.get(zone, {"total_count": 0, "offers": []})
        size = int(query.get("page_size", ["100"])[0])
        page = int(query.get("page", ["1"])[0])
        items = block["offers"][(page - 1) * size: page * size]
        return 200, {"total_count": block["total_count"], "offers": copy.deepcopy(items)}

    def _servers(self, method: str, zone: str, ident: Optional[str], query: Dict[str, List[str]], data: Optional[dict]) -> Tuple[int, dict]:
        if ident is None and method == "POST":
            if self.fail_post is not None:
                return self.fail_post, dict(self.fail_body) if self.fail_body is not None else {"message": "the order failed"}
            self.counter += 1
            server = copy.deepcopy(fixture("server-ready.json"))
            new_id = "server-fake-%d" % self.counter
            server.update(id=new_id, name=data["name"], tags=data["tags"], zone=zone, status="delivering", project_id=data["project_id"],
                          offer_id=data["offer_id"], description=data["description"], ips=[])
            server["install"] = {**server["install"], "status": "to_install", "os_id": data["install"]["os_id"],
                                 "ssh_key_ids": data["install"]["ssh_key_ids"], "hostname": data["install"]["hostname"]}
            self.servers[new_id] = server
            self.zone_of[new_id] = zone
            self.polls[new_id] = 0
            if self.post_lost:
                return 503, {"message": "upstream"}
            answer = copy.deepcopy(server)
            if self.answer_tags is not None:
                answer["tags"] = list(self.answer_tags)
            if self.answer_name is not None:
                answer["name"] = self.answer_name
            return 200, answer
        if ident is None:
            wanted_tags = query.get("tags", [])
            name = query.get("name", [None])[0]
            if name is not None and self.late_list > 0:                 # a machine just ordered is not listed yet
                self.late_list -= 1
                return 200, {"total_count": 0, "servers": []}
            items = [self._view(i) for i, s in self.servers.items() if self.zone_of[i] == zone and i not in self.deleted
                     and all(t in s["tags"] for t in wanted_tags) and (name is None or s["name"] == name)
                     and s["project_id"] == query.get("project_id", [s["project_id"]])[0]]
            return 200, {"total_count": len(items), "servers": items}
        if ident not in self.servers or self.zone_of[ident] != zone:
            return 404, {"message": "server not found"}
        if method == "DELETE":
            if self.delete_failures > 0:
                self.delete_failures -= 1
                return 503, {"message": "busy"}
            if ident in self.deleted:
                return 404, {"message": "server not found"}
            if not self.delete_stays_alive:
                self.deleted.append(ident)
            return 200, {}
        if ident in self.deleted:
            return 404, {"message": "server not found"}
        return 200, self._view(ident)

    def _view(self, ident: str) -> dict:
        server = copy.deepcopy(self.servers[ident])
        self.polls[ident] += 1
        if self.polls[ident] > self.ready_after and server["status"] in ("delivering", "ready"):
            server["status"] = "ready"
            server["install"]["status"] = "error" if self.install_error else "completed"
            server["ips"] = copy.deepcopy(fixture("server-ready.json")["ips"])
        return server

    def _apple_catalogue(self, zone: str, what: str) -> Tuple[int, dict]:
        if what == "os":
            return 200, copy.deepcopy(fixture("apple-os.json").get(zone, {"total_count": 0, "os": []}))
        block = copy.deepcopy(fixture("server-types.json").get(zone, {"server_types": []}))
        for item in block["server_types"]:
            item["stock"] = self.stock.get((zone, item["name"]), item["stock"])
        return 200, block

    def _apple(self, method: str, zone: str, ident: Optional[str], data: Optional[dict]) -> Tuple[int, dict]:
        if ident is None and method == "POST":
            if self.apple_post_status is not None:
                return self.apple_post_status, dict(self.fail_body) if self.fail_body is not None else {"message": "the order failed"}
            self.counter += 1
            new_id = "mac-fake-%d" % self.counter
            server = copy.deepcopy(fixture("apple-server.json"))
            created = self.apple_now()
            server.update(id=new_id, name=data["name"], zone=zone, type=data["type"], project_id=data["project_id"], status="starting", ip="",
                          deletable_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(created + 24 * 3600)),
                          created_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(created)), deletion_scheduled=False)
            server["commitment"] = {"type": data.get("commitment_type", ""), "cancelled": False}
            if "os_id" in data:
                server["os"] = {**server["os"], "id": data["os_id"]}
            self.apple[new_id] = server
            self.apple_zone[new_id] = zone
            self.apple_polls[new_id] = 0
            return 200, copy.deepcopy(server)
        if ident is None:
            items = [copy.deepcopy(s) for i, s in self.apple.items() if self.apple_zone[i] == zone]
            return 200, {"total_count": len(items), "servers": items}
        if ident not in self.apple or self.apple_zone[ident] != zone:
            return 404, {"message": "server not found"}
        if method == "PATCH":
            self.patched.append((ident, data or {}))
            self.apple[ident]["deletion_scheduled"] = bool((data or {}).get("schedule_deletion"))
            return 200, copy.deepcopy(self.apple[ident])
        if method == "DELETE":
            self.deleted.append(ident)
            del self.apple[ident]
            return 200, {}
        if ident in self.apple_polls:
            self.apple_polls[ident] += 1
            if self.apple_polls[ident] > self.apple_ready_after and self.apple[ident]["status"] == "starting":
                self.apple[ident]["status"] = "ready"
                self.apple[ident]["ip"] = fixture("apple-server.json")["ip"]
        return 200, copy.deepcopy(self.apple[ident])


class FakeRunner:
    """The command runner seam of `lease.py`: records every argv, answers 0 unless told otherwise, never runs anything."""

    def __init__(self) -> None:
        self.calls: List[List[str]] = []
        self.envs: List[Optional[dict]] = []
        self.inputs: List[Optional[str]] = []                          # the standard input each call was given (a sudo password goes only here)
        self.rules: List[Tuple[Callable[[List[str]], bool], List[int], str]] = []
        self.explosions: List[Tuple[Callable[[List[str]], bool], BaseException]] = []

    def explode(self, when: Callable[[List[str]], bool], error: BaseException) -> None:
        """For argv that `when` matches, raise `error` (a runner that cannot be run, or a manager that fails in an unexpected way)."""
        self.explosions.append((when, error))

    def fail(self, when: Callable[[List[str]], bool], codes: List[int], out: str = "") -> None:
        """For argv that `when` matches, answer the codes in order (the last one is repeated), with `out` as standard output."""
        self.rules.append((when, list(codes), out))

    def __call__(self, argv, *, env=None, cwd=None, timeout=60.0, input=None):
        argv = list(argv)
        self.calls.append(argv)
        self.envs.append(env)
        self.inputs.append(input)
        for when, error in self.explosions:
            if when(argv):
                raise error
        for when, codes, out in self.rules:
            if when(argv):
                code = codes.pop(0) if len(codes) > 1 else codes[0]
                return code, out, "stderr of a failing command" if code else ""
        return 0, "", ""

    def of(self, name: str) -> List[List[str]]:
        return [c for c in self.calls if c and c[0] == name]


def ssh_command(argv: List[str]) -> str:
    """The remote command of an ssh argv built by `lease.ssh_argv` (its last word)."""
    return argv[-1]


class FakeNsc:
    """The `nsc` command line as `lease.py` runs it, on demo data: one table of instances, every call recorded in `calls`. The shapes follow the documented ones (the fixtures of a
    live run replace them where the live output differs): a `create` writes the cidfile and the JSON file it was given, `list` and `describe` print JSON, `destroy` removes."""

    CLUSTER = "demo1-a"
    DOMAIN = "demo1-a.cluster.example.test"

    def __init__(self) -> None:
        self.calls: List[List[str]] = []
        self.envs: List[Optional[dict]] = []
        self.instances: Dict[str, dict] = {}
        self.counter = 0
        self.create_code = 0
        self.create_makes_instance = True
        self.drop_labels = False                  # the instance is created without the labels that were asked for
        self.label_style = "dict"                 # how `describe` and `list` print the labels: dict (the live shape), list (key/value objects), or strings
        self.destroy_stays = False
        self.describe_code = 0
        self.describe_text = ""
        self.list_code = 0
        self.show_labels = True                   # False: `describe` and `list` print no labels (only the server-side filter of `list` tells them)
        self.on_create: Optional[Callable[[], None]] = None       # runs inside a successful `create`, after the instance was made (a test sends a signal from here)
        self.cid_on_failure = False               # a failing `create` still wrote its cidfile (the instance was made)
        self.create_raises: Optional[BaseException] = None        # the runner itself raises after the instance was made (a timeout kill, a signal)
        self.describe_null = True                 # live behaviour of 2026-12-12: `describe` prints `null` for a running ephemeral instance (the list is what shows it)
        self.create_json_has_domain = True        # False: the JSON file of `create` has no ingress_domain (`describe` has it)

    def _labels(self, labels: Dict[str, str]) -> Any:
        if self.label_style == "dict":
            return dict(labels)
        if self.label_style == "strings":
            return ["%s=%s" % item for item in labels.items()]
        return [{"key": k, "value": v} for k, v in labels.items()]

    def _view(self, ident: str) -> dict:
        data = self.instances[ident]
        view: Dict[str, Any] = {"cluster_id": ident, "created_at": "2026-12-12T21:39:40.000000000Z", "ingress_domain": self.DOMAIN}     # the shape `nsc list -o json` printed live
        if self.show_labels:
            view["labels"] = self._labels(data["labels"])
        return view

    def add(self, labels: Dict[str, str], ident: Optional[str] = None) -> str:
        self.counter += 1
        ident = ident or "xx%010d" % self.counter
        self.instances[ident] = {"labels": dict(labels)}
        return ident

    def __call__(self, argv, *, env=None, cwd=None, timeout=60.0, input=None):
        argv = list(argv)
        self.calls.append(argv)
        self.envs.append(env)
        assert argv[0] == "nsc", argv
        verb, rest = argv[1], argv[2:]
        if verb == "create":
            return self._create(rest)
        if verb == "list":
            wanted = {}
            for index, word in enumerate(rest):
                if word == "--label":
                    key, _eq, value = rest[index + 1].partition("=")
                    wanted[key] = value
            if self.list_code:
                return self.list_code, "", "stderr of a failing list"
            items = [self._view(i) for i, d in self.instances.items() if all(d["labels"].get(k) == v for k, v in wanted.items())]
            return 0, json.dumps(items) if items else "null", ""
        if verb == "describe":
            if self.describe_code:
                return self.describe_code, self.describe_text, "stderr"
            ident = rest[0]
            if ident not in self.instances:
                return 1, "", "Failed: %s: does not exist." % ident
            if self.describe_null:
                return 0, "null", ""
            return 0, json.dumps({"instance": self._view(ident), "containers": [{"name": "main"}]}), ""
        if verb == "destroy":
            ident = rest[0]
            assert "--force" in rest, rest
            if not self.destroy_stays:
                self.instances.pop(ident, None)
            return 0, "", ""
        raise AssertionError("unexpected nsc command %s" % argv)

    def _create(self, rest: List[str]) -> Tuple[int, str, str]:
        flags: Dict[str, Any] = {"label": {}}
        index = 0
        while index < len(rest):
            word = rest[index]
            if word == "--label":
                key, _eq, value = rest[index + 1].partition("=")
                flags["label"][key] = value
                index += 2
            elif word == "--ephemeral":
                flags["ephemeral"] = True
                index += 1
            else:
                flags[word.lstrip("-")] = rest[index + 1]
                index += 2
        self.last_create = flags
        if self.create_raises is not None:
            made = self.add({} if self.drop_labels else flags["label"])
            Path(flags["cidfile"]).write_text(made + "\n", encoding="utf-8")
            raise self.create_raises
        if self.create_code:
            if self.create_makes_instance:
                made = self.add({} if self.drop_labels else flags["label"])
                if self.cid_on_failure:
                    Path(flags["cidfile"]).write_text(made + "\n", encoding="utf-8")
            return self.create_code, "", "stderr of a failing create"
        ident = self.add({} if self.drop_labels else flags["label"])
        Path(flags["cidfile"]).write_text(ident + "\n", encoding="utf-8")
        if self.on_create is not None:
            self.on_create()
        document = {"cluster_id": ident, "labels": self._labels(self.instances[ident]["labels"])}
        if self.create_json_has_domain:
            document["ingress_domain"] = self.DOMAIN
        Path(flags["output_json_to"]).write_text(json.dumps(document), encoding="utf-8")
        return 0, "created %s\n" % ident, ""
