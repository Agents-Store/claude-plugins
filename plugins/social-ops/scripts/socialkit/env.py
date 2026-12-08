"""Keys: the project's `.env`, then `social/.env`, then the process environment; the later wins."""
import os
from pathlib import Path


class MissingKey(Exception):
    def __init__(self, names):
        self.names = list(names)
        super().__init__("missing keys: " + ", ".join(self.names))


def _read(path: Path) -> dict:
    out = {}
    if not path.is_file():
        return out
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        out[key] = value
    return out


def load_env(ws: Path, environ=None) -> dict:
    environ = os.environ if environ is None else environ
    ws = Path(ws)
    env = {}
    env.update(_read(ws.parent / ".env"))
    env.update(_read(ws / ".env"))
    env.update({k: v for k, v in environ.items() if k in env or k.startswith(("POSTIZ_", "SOCIAL_"))})
    return env


def require(env: dict, *names) -> None:
    missing = [n for n in names if not env.get(n)]
    if missing:
        raise MissingKey(missing)
