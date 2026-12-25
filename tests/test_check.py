import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import check


SAMPLE_M3U = """#EXTM3U
#EXTINF:-1 tvg-id="demo.1" tvg-logo="https://cdn.example.net/a.png" group-title="News",Demo News
https://streams.example.net/news.m3u8
#EXTINF:-1 group-title="News",Dead News
https://streams.example.net/dead.m3u8
"""

SAMPLE_TXT = """客厅,#genre#
客厅一台,https://streams.example.net/living.m3u8#https://streams.example.net/living-backup.m3u8
"""


class ParseAndValidateTests(unittest.TestCase):
    def test_parse_m3u_keeps_group_name_logo_and_tvg_id(self):
        channels = check.parse_m3u(SAMPLE_M3U)
        self.assertEqual(len(channels), 2)
        self.assertEqual(channels[0]["name"], "Demo News")
        self.assertEqual(channels[0]["group"], "News")
        self.assertEqual(channels[0]["logo"], "https://cdn.example.net/a.png")
        self.assertEqual(channels[0]["tvg_id"], "demo.1")
        self.assertEqual(channels[0]["url"], "https://streams.example.net/news.m3u8")

    def test_parse_txt_splits_backup_urls(self):
        channels = check.parse_txt(SAMPLE_TXT)
        self.assertEqual(
            [item["url"] for item in channels],
            [
                "https://streams.example.net/living.m3u8",
                "https://streams.example.net/living-backup.m3u8",
            ],
        )
        self.assertEqual(channels[0]["group"], "客厅")

    def test_validate_config_rejects_wrong_types(self):
        with self.assertRaises(ValueError):
            check.validate_config({"urls": "not-a-list"})
        with self.assertRaises(ValueError):
            check.validate_config({"live_channels": [{"name": "x"}]})

    def test_validate_config_accepts_empty_lists(self):
        cfg = check.validate_config(
            {
                "pinned_urls": [],
                "urls": [],
                "upstream_multi": [],
                "pinned_live_sources": [],
                "pinned_live_channels": [],
                "live_sources": [],
                "live_channels": [],
            }
        )
        self.assertEqual(cfg["urls"], [])

    def test_dedup_key_ignores_query_param_order(self):
        left = "https://streams.example.net/live.m3u8?b=2&a=1"
        right = "https://streams.example.net/live.m3u8?a=1&b=2"
        self.assertEqual(check.dedup_key(left), check.dedup_key(right))


class HealthCheckTests(unittest.TestCase):
    def test_check_vod_requires_json_object_or_array(self):
        item = {"name": "仓A", "url": "https://repo.example.net/a.json", "pinned": False}

        with patch.object(check, "fetch_bytes", return_value=(200, b"not-json-content-here", 12)):
            dead = check.check_vod(item)
        self.assertFalse(dead["ok"])

        payload = b'{"urls":[{"name":"x","url":"https://repo.example.net/b.json"}]}'
        with patch.object(check, "fetch_bytes", return_value=(200, payload, 9)):
            alive = check.check_vod(item)
        self.assertTrue(alive["ok"])
        self.assertEqual(alive["latency"], 9)

    def test_fetch_live_list_raises_when_status_not_ok(self):
        with patch.object(check, "fetch_bytes", return_value=(503, b"nope", 5)):
            with self.assertRaises(RuntimeError):
                check.fetch_live_list("https://lists.example.net/live.m3u")


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.public = self.root / "public"
        self.public.mkdir()
        self.addCleanup(self.tmp.cleanup)

    def write_sources(self, data: dict):
        (self.root / "sources.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    def run_main(self) -> int:
        with patch.object(check, "ROOT", self.root):
            return check.main()

    def test_empty_config_writes_empty_outputs(self):
        self.write_sources(
            {
                "pinned_urls": [],
                "urls": [],
                "upstream_multi": [],
                "pinned_live_sources": [],
                "pinned_live_channels": [],
                "live_sources": [],
                "live_channels": [],
            }
        )
        code = self.run_main()
        self.assertEqual(code, 0)
        dc = json.loads((self.public / "dc.json").read_text(encoding="utf-8"))
        self.assertEqual(dc, {"urls": []})
        report = json.loads((self.public / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["vod"]["checked_total"], 0)
        self.assertEqual(report["live"]["checked_total"], 0)
        self.assertTrue((self.public / "dc.json").read_text(encoding="utf-8").endswith("\n"))
        self.assertTrue((self.public / "report.json").read_text(encoding="utf-8").endswith("\n"))

    def test_drops_dead_live_channels_and_keeps_alive_ones(self):
        previous = (
            "#EXTM3U\n"
            "#EXTINF:-1 group-title=\"Old\",Old Channel\n"
            "https://streams.example.net/old.m3u8\n"
        )
        (self.public / "live.m3u").write_text(previous, encoding="utf-8")
        (self.public / "live.txt").write_text("Old,#genre#\nOld Channel,https://streams.example.net/old.m3u8\n", encoding="utf-8")
        self.write_sources(
            {
                "pinned_urls": [],
                "urls": [],
                "upstream_multi": [],
                "pinned_live_sources": [],
                "pinned_live_channels": [],
                "live_sources": [],
                "live_channels": [
                    {"group": "News", "name": "Alive", "url": "https://streams.example.net/alive.m3u8"},
                    {"group": "News", "name": "Dead", "url": "https://streams.example.net/dead.m3u8"},
                ],
            }
        )

        def fake_fetch(url, max_bytes=256 * 1024, timeout=10):
            if url.endswith("alive.m3u8"):
                return 200, b"#EXTM3U\n#EXTINF:-1,Alive\n", 11
            raise TimeoutError("dead")

        with patch.object(check, "fetch_bytes", side_effect=fake_fetch):
            code = self.run_main()

        self.assertEqual(code, 0)
        live = (self.public / "live.m3u").read_text(encoding="utf-8")
        self.assertIn("https://streams.example.net/alive.m3u8", live)
        self.assertNotIn("https://streams.example.net/dead.m3u8", live)
        self.assertNotIn("old.m3u8", live)
        report = json.loads((self.public / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["live"]["checked_alive"], 1)
        self.assertEqual(report["live"]["checked_dead"], 1)
        self.assertEqual(report["live"]["dead_list"][0]["name"], "Dead")

    def test_keeps_previous_live_files_when_list_fetch_fails(self):
        previous_m3u = (
            "#EXTM3U\n"
            "#EXTINF:-1 group-title=\"Keep\",Keep Channel\n"
            "https://streams.example.net/keep.m3u8\n"
        )
        previous_txt = "Keep,#genre#\nKeep Channel,https://streams.example.net/keep.m3u8\n"
        previous_dc = '{\n  "urls": [\n    {\n      "name": "旧仓",\n      "url": "https://repo.example.net/old.json"\n    }\n  ]\n}\n'
        (self.public / "live.m3u").write_text(previous_m3u, encoding="utf-8")
        (self.public / "live.txt").write_text(previous_txt, encoding="utf-8")
        (self.public / "dc.json").write_text(previous_dc, encoding="utf-8")
        self.write_sources(
            {
                "pinned_urls": [],
                "urls": [],
                "upstream_multi": [],
                "pinned_live_sources": [],
                "pinned_live_channels": [],
                "live_sources": ["https://lists.example.net/cn.m3u"],
                "live_channels": [],
            }
        )

        with patch.object(check, "fetch_bytes", side_effect=TimeoutError("list down")):
            code = self.run_main()

        self.assertEqual(code, 1)
        self.assertEqual((self.public / "live.m3u").read_text(encoding="utf-8"), previous_m3u)
        self.assertEqual((self.public / "live.txt").read_text(encoding="utf-8"), previous_txt)
        self.assertEqual((self.public / "dc.json").read_text(encoding="utf-8"), previous_dc)

    def test_invalid_sources_json_does_not_rewrite_outputs(self):
        previous_dc = '{\n  "urls": []\n}\n'
        (self.public / "dc.json").write_text(previous_dc, encoding="utf-8")
        (self.root / "sources.json").write_text("{", encoding="utf-8")
        code = self.run_main()
        self.assertEqual(code, 1)
        self.assertEqual((self.public / "dc.json").read_text(encoding="utf-8"), previous_dc)


if __name__ == "__main__":
    unittest.main()
