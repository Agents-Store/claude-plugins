"""The brand boundary: one Postiz organization serves every brand, so a brand may use only the channels listed in
its own `channels.json`. Checked before any request to Postiz."""
import json
from pathlib import Path


class ForeignChannel(Exception):
    def __init__(self, ids):
        self.ids = list(ids)
        super().__init__("channels outside this brand's channels.json: " + ", ".join(self.ids))


def allowed_channels(ws: Path) -> dict:
    """{channel id: provider identifier} from `channels.json`; empty when the file is missing."""
    path = Path(ws) / "channels.json"
    if not path.is_file():
        return {}
    data = json.loads(path.read_text())
    return {c["id"]: c.get("identifier", "") for c in data.get("channels", []) if c.get("id")}


def check(channel_ids, allowed: dict) -> None:
    foreign = [c for c in channel_ids if c not in allowed]
    if foreign:
        raise ForeignChannel(foreign)
