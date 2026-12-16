import json
import tempfile
import unittest
from pathlib import Path

import helpers  # noqa: F401
from socialkit import boundary


class BoundaryTest(unittest.TestCase):
    def test_check_rejects_channel_of_other_brand(self):
        with self.assertRaises(boundary.ForeignChannel) as ctx:
            boundary.check(["ig-putlive", "fb-sumarket"], {"ig-putlive": "instagram"})
        self.assertEqual(ctx.exception.ids, ["fb-sumarket"])

    def test_check_accepts_own_channels(self):
        boundary.check(["ig-putlive", "fb-putlive"], {"ig-putlive": "instagram", "fb-putlive": "facebook"})

    def test_check_rejects_when_channels_json_empty(self):
        with self.assertRaises(boundary.ForeignChannel):
            boundary.check(["ig-putlive"], {})

    def test_allowed_channels_reads_channels_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "channels.json").write_text(json.dumps({
                "brand": "putlive",
                "channels": [{"id": "c1", "identifier": "instagram", "name": "putlive"},
                             {"id": "c2", "identifier": "facebook", "name": "putlive"}],
            }))
            self.assertEqual(boundary.allowed_channels(ws), {"c1": "instagram", "c2": "facebook"})

    def test_allowed_channels_missing_file_is_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(boundary.allowed_channels(Path(tmp)), {})


if __name__ == "__main__":
    unittest.main()
