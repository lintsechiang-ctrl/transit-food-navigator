"""Release hygiene: the frontend version and the CSP must agree everywhere they are written."""

from __future__ import annotations

import json
import os
import re
import sys
import unittest
from pathlib import Path

os.environ["SKIP_WARMUP"] = "1"
os.environ["TESTING"] = "1"

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def _directives(csp: str) -> dict[str, list[str]]:
    out = {}
    for part in csp.split(";"):
        words = part.split()
        if words:
            out[words[0]] = sorted(words[1:])
    return out


class VersionConsistencyTests(unittest.TestCase):
    def test_cache_and_stylesheet_versions_match(self) -> None:
        sw = _read("frontend/sw.js")
        cache = re.search(r"tw-transit-food-v(\d+)", sw)
        self.assertIsNotNone(cache, "sw.js CACHE_NAME")
        v = cache.group(1)
        found = {
            "sw.js styles.css": re.findall(r"styles\.css\?v=(\d+)", sw),
            "index.html styles.css": re.findall(r"styles\.css\?v=(\d+)", _read("frontend/index.html")),
        }
        for where, versions in found.items():
            self.assertTrue(versions, f"{where} 沒有版本參數")
            self.assertEqual(set(versions), {v}, f"{where} 應為 v{v}（用 tools/bump_version.py 一次改齊）")
        claude = ROOT / "CLAUDE.md"
        if claude.exists():  # owner's notes; may be missing in a fresh clone
            rule = re.search(r"目前 v(\d+)；`styles\.css\?v=(\d+)`", claude.read_text(encoding="utf-8"))
            if rule:
                self.assertEqual(rule.groups(), (v, v), "CLAUDE.md 規則 5 的版本號")

    def test_every_local_script_is_precached(self) -> None:
        sw = _read("frontend/sw.js")
        for js in sorted((ROOT / "frontend" / "js").glob("*.js")):
            self.assertIn(f"/js/{js.name}", sw, f"sw.js 預快取清單缺 {js.name}")


class CspConsistencyTests(unittest.TestCase):
    def test_firebase_hosting_csp_matches_flask(self) -> None:
        from backend.app import _CSP_HEADER

        flask = _directives(_CSP_HEADER)
        hosting = json.loads(_read("firebase.json"))["hosting"]["headers"]
        csps = [
            (h.get("source"), x["value"])
            for h in hosting
            for x in h.get("headers") or []
            if x.get("key") == "Content-Security-Policy"
        ]
        self.assertTrue(csps, "firebase.json 沒有 CSP")
        for source, value in csps:
            self.assertEqual(_directives(value), flask, f"firebase.json {source} 的 CSP 與 backend/app.py 不一致")


if __name__ == "__main__":
    unittest.main()
