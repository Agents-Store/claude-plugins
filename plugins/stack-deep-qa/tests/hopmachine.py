"""A fake leased Docker host for the hop tests (plan 6, B7): no ssh process starts. `remote.SPAWN` runs the command line that `remote.py` would send over ssh in a local bash whose home folder is a temp "remote" root, so the
real scripts that edit `~/.ssh/authorized_keys` and the plugin's own `sandbox.py ports` run for real. The lease's record, its private known-hosts file and the sandbox's `env.json` are planted; nothing here names a real machine."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from pathlib import Path
from unittest import mock

import lease
import remote
import sandbox
from helpers import FIXTURES, PLUGIN

HOP_FIXTURES = FIXTURES / "hop"
LEASE_ID = "lease-1a2b3c4d"
ADDRESS = "203.0.113.9"
LOGIN = "builder"


def vouch_lease(root, record, environ):
    """The key file in the state home that vouches for the address and the login of `record`, as `lease.py create` leaves it (rr-lease: every path that reaches a lease by address takes them from this file and not from
    `leases.json`, which is the project's). Test fakes that save a lease record by hand call this next to `lease.save_record`. The state home is the one `environ` names."""
    full = {"created_at": "2026-12-10T12:00:00Z", "price_per_hour": 0.077, "fee": 0.0, "min_hours": 1, "trusted_id": False, "name": "deepqa-%s-abcd" % record["run_id"], **record}
    return lease.write_env_file(Path(root), full, "scw-secret-demo", "project-demo", environ)


class DockerHost:
    """The Docker host of `LEASE_ID`: `home` is the login's home folder on it, `keys` its `authorized_keys` (one line, the controller's own), `spawns` every ssh command line that was run."""

    def __init__(self, test, root: Path, run_id: str, *, remote_run: str = "20261220-101500-abcd", services=None):
        self.root, self.run_id, self.remote_run = Path(root), run_id, remote_run
        self.spawns = []
        self.spawn_hook = None
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.base = self.home / "deep-qa-run" / LEASE_ID
        (self.base / "project").mkdir(parents=True)
        os.symlink(str(PLUGIN), str(self.base / "plugin"))                      # the machine's plugin copy is this plugin itself: `sandbox.py ports` runs from it
        self.keys = self.home / ".ssh" / "authorized_keys"
        self.keys.parent.mkdir(mode=0o700)
        self.controller_line = (HOP_FIXTURES / "controller_authorized_keys").read_text()
        self.keys.write_text(self.controller_line)
        os.chmod(str(self.keys), 0o600)
        self.rec = {"id": LEASE_ID, "provider": "scaleway", "kind": lease.KIND_METAL, "zone": "fr-par-2", "run_id": run_id, "server_id": "srv-1", "name": "deepqa-%s-abcd" % run_id,
                    "ip": ADDRESS, "ssh_user": LOGIN, "purpose": "docker-host", "engine": "ssh", "surface": "security", "created_at": "2026-12-18T10:00:00Z",
                    "deadline_at": lease.iso(time.time() + 3600), "deleted_at": None, "prepared_at": "2026-12-18T10:20:00Z"}
        lease.save_record(self.root, self.rec)
        hosts = lease._hosts_path(self.root, LEASE_ID)
        hosts.parent.mkdir(parents=True, exist_ok=True)
        hosts.write_text((HOP_FIXTURES / "lease_known_hosts").read_text())
        self.plant_sandbox(remote_run, services if services is not None else {"web": {"3000": 41001}, "api": {"8080": 41002}})
        patcher = mock.patch.object(remote, "SPAWN", self.spawn)
        patcher.start()
        test.addCleanup(patcher.stop)

    def plant_sandbox(self, run: str, services: dict) -> None:
        folder = self.base / "project" / ".deep-qa" / "runs" / run
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "env.json").write_text(json.dumps({"schema": sandbox.ENV_SCHEMA, "project": "demo", "compose_files": [], "services": services, "seeds": [], "forwarder": None, "network": None}))

    def spawn(self, argv, **kwargs):
        self.spawns.append(list(argv))
        assert argv[0] == "ssh" and argv[-2] != "--", argv
        command = argv[-1]
        if self.spawn_hook is not None:
            replaced = self.spawn_hook(command)
            if replaced is not None:
                command = replaced
        env = {"HOME": str(self.home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}
        return subprocess.Popen(["/bin/bash", "-c", command], cwd=str(self.home), env=env, stdin=kwargs.get("stdin"), stdout=kwargs.get("stdout"), stderr=kwargs.get("stderr"))

    def lines(self):
        return self.keys.read_text().splitlines()

    def hop_lines(self, remote_run=None):
        marker = remote.hop_marker(remote_run or self.remote_run, LEASE_ID)
        return [line for line in self.lines() if line.endswith(" " + marker)]
