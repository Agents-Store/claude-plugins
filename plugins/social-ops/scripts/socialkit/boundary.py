"""The brand boundary: one Postiz organization serves every brand, so a brand may use only the channels listed in
its own `channels.json`. Checked before any request to Postiz."""
import json
from pathlib import Path


class ForeignChannel(Exception):
    def __init__(self, ids, where="outside this brand's channels.json"):
        self.ids = list(ids)
        super().__init__(f"channels {where}: " + ", ".join(self.ids))


class ForeignBrand(ForeignChannel):
    def __init__(self, week_brand, ws_brand):
        self.ids = []
        Exception.__init__(self, f"the week file is of brand {week_brand!r}, this workspace's channels.json of "
                                 f"{ws_brand!r}")


def allowed_channels(ws: Path) -> dict:
    """{channel id: provider identifier} from `channels.json`; empty when the file is missing."""
    path = Path(ws) / "channels.json"
    if not path.is_file():
        return {}
    data = json.loads(path.read_text())
    return {c["id"]: c.get("identifier", "") for c in data.get("channels", []) if c.get("id")}


def brand(ws: Path) -> str:
    """The brand `channels.json` belongs to (its Postiz group); empty when the file is missing."""
    path = Path(ws) / "channels.json"
    return json.loads(path.read_text()).get("brand", "") if path.is_file() else ""


def check_in_postiz(channel_ids, integrations: list, brand_name: str) -> None:
    """Every channel must sit in the brand's own group in Postiz itself: channels.json is a file an agent can edit,
    Postiz is not."""
    group = {i.get("id"): (i.get("customer") or {}).get("name") for i in integrations}
    foreign = sorted({c for c in channel_ids if not brand_name or group.get(c) != brand_name})
    if foreign:
        raise ForeignChannel(foreign, f"not in the Postiz group {brand_name!r}")


def check(channel_ids, allowed: dict) -> None:
    foreign = [c for c in channel_ids if c not in allowed]
    if foreign:
        raise ForeignChannel(foreign)
