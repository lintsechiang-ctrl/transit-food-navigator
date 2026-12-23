"""New-shop detection: baseline vs later scans, filtering, areas, scan throttling, API."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

os.environ["SKIP_WARMUP"] = "1"
os.environ["TESTING"] = "1"

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import backend.config as config  # noqa: E402
import backend.services.new_shop_service as ns  # noqa: E402
from backend.app import app  # noqa: E402
from backend.security import rate_limiter  # noqa: E402

AREA = {"id": "a1", "name": "公司", "lat": 25.0420, "lon": 121.5080, "seen": {}, "baseline_at": None}
DAY = 86400


def place(pid: str, reviews: int, dlat: float = 0.001, status: str = "OPERATIONAL", address: str = "100台灣臺北市中正區測試路 1 號") -> dict:
    return {
        "id": pid,
        "displayName": {"text": f"店{pid}"},
        "formattedAddress": address,
        "location": {"latitude": AREA["lat"] + dlat, "longitude": AREA["lon"]},
        "userRatingCount": reviews,
        "rating": 4.5,
        "businessStatus": status,
    }


def fresh_area() -> dict:
    return {**AREA, "seen": {}, "baseline_at": None}


class DetectionTests(unittest.TestCase):
    def test_baseline_reports_only_text_hits(self) -> None:
        state: dict = {"areas": {}, "shops": {}}
        area = fresh_area()
        found = {"old": place("old", 900), "tiny": place("tiny", 3), "promo": place("promo", 40)}
        reported = ns.apply_scan_results(state, area, found, {"promo"}, now=1000 * DAY)
        self.assertEqual(sorted(reported), ["promo"])
        self.assertEqual(set(area["seen"]), {"old", "tiny", "promo"})
        self.assertTrue(area["baseline_at"])

    def test_later_scan_reports_unseen_shops_with_few_reviews(self) -> None:
        state: dict = {"areas": {}, "shops": {}}
        area = fresh_area()
        ns.apply_scan_results(state, area, {"old": place("old", 900)}, set(), now=1000 * DAY)
        found = {"old": place("old", 905), "new": place("new", 12), "moved_in_big": place("big", 800)}
        found["big"] = found.pop("moved_in_big")
        reported = ns.apply_scan_results(state, area, found, set(), now=1001 * DAY)
        self.assertEqual(reported, ["new"])
        self.assertEqual(state["shops"]["new"]["reason"], "最近才出現在地圖上")

    def test_prank_pins_wait_until_credible(self) -> None:
        state: dict = {"areas": {}, "shops": {}}
        area = fresh_area()
        area["baseline_at"] = 1
        vague = "110台灣臺北市信義區"
        pins = {
            "zero": place("zero", 0),
            "one": place("one", 1),
            "vague": place("vague", 9, address=vague),
            "road": place("road", 9, address="110台灣臺北市信義區松壽路"),
        }
        self.assertEqual(ns.apply_scan_results(state, area, pins, {"zero"}, now=1000 * DAY), [])
        self.assertEqual(ns.apply_scan_results(state, area, {"zero": place("zero", 5)}, set(), now=1003 * DAY), ["zero"])

    def test_street_number_detection(self) -> None:
        for addr in ("110台灣臺北市信義區松壽路12號5F", "3樓, No. 12號松高路信義區臺北市台灣 110420", "2 Songshou road, 信義區臺北市台灣 110"):
            self.assertTrue(ns._has_street_number(addr), addr)
        for addr in ("", "110台灣臺北市信義區", "松壽路信義區臺北市台灣 110"):
            self.assertFalse(ns._has_street_number(addr), addr)

    def test_shops_from_older_rules_are_dropped(self) -> None:
        ok = {"area_id": "a1", "address": "測試路 1 號", "review_count": 40, "reason": "搜尋「新開幕」找到"}
        state = {
            "areas": {"a1": {**AREA, "seen": {"guess": 1, "late": 1, "ok": 1}}},
            "shops": {
                "guess": {**ok, "reason": "評論很少（20 則），可能剛開幕"},
                "late": {**ok, "review_count": 0, "reason": "最近才出現在地圖上"},
                "ok": ok,
            },
        }
        self.assertTrue(ns._drop_unreliable_shops(state))
        self.assertEqual(list(state["shops"]), ["ok"])
        self.assertEqual(set(state["areas"]["a1"]["seen"]), {"guess", "ok"})
        self.assertFalse(ns._drop_unreliable_shops(state))

    def test_reported_shop_is_updated_not_repeated(self) -> None:
        state: dict = {"areas": {}, "shops": {}}
        area = fresh_area()
        area["baseline_at"] = 1
        ns.apply_scan_results(state, area, {"tiny": place("tiny", 3)}, set(), now=1000 * DAY)
        reported = ns.apply_scan_results(state, area, {"tiny": place("tiny", 25)}, set(), now=1001 * DAY)
        self.assertEqual(reported, [])
        self.assertEqual(state["shops"]["tiny"]["review_count"], 25)
        self.assertEqual(state["shops"]["tiny"]["first_seen"], 1000 * DAY)

    def test_closed_and_far_shops_ignored(self) -> None:
        state: dict = {"areas": {}, "shops": {}}
        area = fresh_area()
        found = {"closed": place("closed", 1, status="CLOSED_PERMANENTLY"), "far": place("far", 1, dlat=0.02)}
        self.assertEqual(ns.apply_scan_results(state, area, found, set(), now=1000 * DAY), [])

    def test_temporarily_closed_shop_reopening_is_not_new(self) -> None:
        state: dict = {"areas": {}, "shops": {}}
        area = fresh_area()
        area["baseline_at"] = 1
        ns.apply_scan_results(state, area, {"t": place("t", 1, status="CLOSED_TEMPORARILY")}, set(), now=1000 * DAY)
        self.assertEqual(ns.apply_scan_results(state, area, {"t": place("t", 2)}, set(), now=1003 * DAY), [])

    def test_prune_old_shops_and_removed_areas(self) -> None:
        now = 1000 * DAY
        state = {
            "areas": {"a1": AREA},
            "shops": {
                "recent": {"first_seen": now - 2 * DAY, "area_id": "a1"},
                "old": {"first_seen": now - 40 * DAY, "area_id": "a1"},
                "orphan": {"first_seen": now - DAY, "area_id": "gone"},
            },
        }
        ns.prune_shops(state, now)
        self.assertEqual(list(state["shops"]), ["recent"])


class ServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store: dict = {}
        patches = [
            mock.patch.object(ns.cache_store, "get", side_effect=lambda k: self.store.get(k)),
            mock.patch.object(ns.cache_store, "set", side_effect=lambda k, v, ttl: self.store.__setitem__(k, v)),
            mock.patch.object(config, "GOOGLE_PLACES_API_KEY", "test-key"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.svc = ns.NewShopService()

    def test_area_limits(self) -> None:
        self.svc.add_area("公司", 25.04, 121.51)
        with self.assertRaises(ValueError):
            self.svc.add_area("太近", 25.0401, 121.5101)
        self.svc.add_area("家", 25.00, 121.55)
        self.svc.add_area("第三個", 25.10, 121.60)
        self.svc.add_area("第四個", 24.95, 121.45)
        with self.assertRaises(ValueError):  # MAX_AREAS = 4 keeps 3-day scans within the free budget
            self.svc.add_area("第五個", 25.15, 121.65)

    def test_lazy_scan_runs_once_per_interval(self) -> None:
        self.svc.add_area("公司", AREA["lat"], AREA["lon"])
        fetch = mock.Mock(return_value=({"tiny": place("tiny", 5)}, {"tiny"}))
        with mock.patch.object(ns, "_fetch_area_places", fetch):
            first = self.svc.get_new_shops()
            second = self.svc.get_new_shops()
        self.assertEqual(fetch.call_count, 1)
        self.assertTrue(first["scanned_now"])
        self.assertFalse(second["scanned_now"])
        self.assertEqual([s["place_id"] for s in second["shops"]], ["tiny"])

    def test_failed_scan_retries_in_about_an_hour(self) -> None:
        self.svc.add_area("公司", AREA["lat"], AREA["lon"])
        with mock.patch.object(ns, "_fetch_area_places", side_effect=RuntimeError("quota")):
            res = self.svc.get_new_shops()
        self.assertTrue(res["scan_error"])
        age = ns.time.time() - self.store[ns.STATE_CACHE_KEY]["last_scan"]
        self.assertAlmostEqual(age, ns.SCAN_MIN_INTERVAL_SECONDS - 3600, delta=5)

    def test_no_places_key_never_calls_google(self) -> None:
        self.svc.add_area("公司", AREA["lat"], AREA["lon"])
        with (
            mock.patch.object(config, "GOOGLE_PLACES_API_KEY", ""),
            mock.patch.object(ns, "_fetch_area_places") as fetch,
        ):
            res = self.svc.get_new_shops()
            forced = self.svc.scan()
        fetch.assert_not_called()
        self.assertFalse(res["places_configured"])
        self.assertTrue(forced["scan_error"])

    def test_heals_misplaced_mrt_watch_area_coords(self) -> None:
        # Legacy pre-v20 area named 捷運西門站 accidentally saved at 忠孝復興 (~3.6 km away)
        self.store[ns.STATE_CACHE_KEY] = {
            "areas": {
                "bad1": {
                    "id": "bad1",
                    "name": "捷運西門站",
                    "lat": 25.0416,
                    "lon": 121.5437,
                    "seen": {"old_shop": 100},
                    "baseline_at": 100,
                }
            },
            "shops": {"old_shop": {"place_id": "old_shop", "area_id": "bad1", "first_seen": 100}},
            "last_scan": 9999999999,
        }
        res = self.svc.get_new_shops(allow_scan=False)
        area = res["areas"][0]
        self.assertAlmostEqual(area["lon"], 121.5083, delta=0.002)
        self.assertFalse(area["ready"])
        self.assertEqual(res["shops"], [])

    def test_remove_area_falls_back_to_name_match(self) -> None:
        self.svc.add_area("捷運西門站", 25.0421, 121.5083)
        res = self.svc.remove_area("stale_other_host_id", name="捷運西門站")
        self.assertEqual(res["areas"], [])


class ApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store: dict = {}
        patches = [
            mock.patch.object(ns.cache_store, "get", side_effect=lambda k: self.store.get(k)),
            mock.patch.object(ns.cache_store, "set", side_effect=lambda k, v, ttl: self.store.__setitem__(k, v)),
            mock.patch.object(config, "APP_ACCESS_PIN", ""),
            mock.patch.object(config, "GOOGLE_PLACES_API_KEY", ""),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        for bucket in ("watch_area", "new_shops_scan", "new_shops_force"):
            rate_limiter.clear(bucket, "127.0.0.1")

    def test_add_list_remove_area(self) -> None:
        with app.test_client() as c:
            self.assertEqual(c.post("/api/food/watch-areas", json={"name": "公司", "lat": "nan", "lon": 121.5}).status_code, 400)
            r = c.post("/api/food/watch-areas", json={"name": "公司", "lat": 25.042, "lon": 121.508})
            self.assertEqual(r.status_code, 200)
            area_id = r.get_json()["areas"][0]["id"]
            listed = c.get("/api/food/new-shops").get_json()
            self.assertEqual([a["name"] for a in listed["areas"]], ["公司"])
            self.assertNotIn("seen", listed["areas"][0])  # internal bookkeeping stays server-side
            self.assertEqual(c.delete(f"/api/food/watch-areas/{area_id}").status_code, 200)
            self.assertEqual(c.delete(f"/api/food/watch-areas/{area_id}").status_code, 404)


if __name__ == "__main__":
    unittest.main()
