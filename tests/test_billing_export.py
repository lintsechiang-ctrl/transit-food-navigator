"""Billing export (BigQuery) parsing and the counter-vs-bill check."""

from __future__ import annotations

import os
import sys
import unittest
from datetime import datetime
from pathlib import Path

os.environ["SKIP_WARMUP"] = "1"
os.environ["TESTING"] = "1"

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import backend.billing_export as be  # noqa: E402
import backend.places_budget as pb  # noqa: E402


class SkuKeyTests(unittest.TestCase):
    def test_descriptions_map_to_budget_keys(self) -> None:
        self.assertEqual(be.sku_key("Places API Nearby Search Enterprise"), "nearby_enterprise")
        self.assertEqual(be.sku_key("Nearby Search Enterprise + Atmosphere"), "nearby_atmosphere")
        self.assertEqual(be.sku_key("Text Search Pro"), "text_pro")
        self.assertEqual(be.sku_key("Place Details Enterprise + Atmosphere"), "details_atmosphere")
        self.assertEqual(be.sku_key("Text Search Essentials (IDs Only)"), "text_essentials")
        self.assertTrue(be.sku_key("Autocomplete Requests").startswith("other:"))
        # Every SKU the app can trigger has a billing description that maps back to it
        for key in pb.PLACES_SKUS:
            self.assertIn(key.split("_")[0], ("nearby", "text", "details"))


class SummarizeTests(unittest.TestCase):
    def test_rows_from_bigquery_response(self) -> None:
        resp = {
            "schema": {"fields": [{"name": "sku"}, {"name": "day"}, {"name": "amount"}, {"name": "cost"}, {"name": "credits"}, {"name": "currency"}, {"name": "exported"}]},
            "rows": [
                {"f": [{"v": "Nearby Search Enterprise"}, {"v": "2026-12-01"}, {"v": "30"}, {"v": "1.2"}, {"v": "-1.2"}, {"v": "TWD"}, {"v": "1796000000"}]},
                {"f": [{"v": "Nearby Search Enterprise"}, {"v": "2026-12-02"}, {"v": "20"}, {"v": "0.8"}, {"v": "-0.8"}, {"v": "TWD"}, {"v": "1796100000"}]},
                {"f": [{"v": "Text Search Pro"}, {"v": "2026-12-02"}, {"v": "5"}, {"v": "0"}, {"v": "0"}, {"v": "TWD"}, {"v": "1796100000"}]},
            ],
        }
        out = be.summarize(be._rows(resp))
        self.assertEqual(out["month"]["nearby_enterprise"]["amount"], 50)
        self.assertEqual(out["month"]["text_pro"]["amount"], 5)
        self.assertEqual(out["net_cost"], 0)
        self.assertEqual(out["days"][1], {"day": "2026-12-02", "nearby_enterprise": 20, "text_pro": 5})

    def test_query_reads_places_rows_of_this_month(self) -> None:
        q = be.build_query("p", "billing_export", datetime(2026, 12, 1, tzinfo=be.TAIPEI_TZ))
        self.assertIn("`p.billing_export.gcp_billing_export_v1_*`", q)
        self.assertIn("TIMESTAMP('2026-11-30 16:00:00')", q)  # Taipei midnight in UTC


class ReconcileTests(unittest.TestCase):
    def _status(self, used: int, mode: str = "shared") -> dict:
        return {"skus": {"nearby_enterprise": {"label": "附近", "used_month": used, "mode": mode, "in_use": True}}}

    def test_bill_lagging_behind_is_fine_but_ahead_is_flagged(self) -> None:
        billing = {"status": "ok", "month": {"nearby_enterprise": {"amount": 100}}, "net_cost": 0}
        self.assertFalse(be.reconcile(self._status(120), billing)["rows"][0]["billed_higher"])
        self.assertTrue(be.reconcile(self._status(80), billing)["rows"][0]["billed_higher"])
        # Without the shared counter this host's count can't be compared with the bill
        self.assertFalse(be.reconcile(self._status(80, "local"), billing)["rows"][0]["billed_higher"])

    def test_charges_and_unknown_skus_are_reported(self) -> None:
        billing = {"status": "ok", "month": {"other:Autocomplete": {"amount": 3, "label": "Autocomplete"}}, "net_cost": 12.5, "currency": "TWD"}
        out = be.reconcile(self._status(0), billing)
        self.assertTrue(out["charged"])
        self.assertEqual(out["unexpected"][0]["billed"], 3)
        self.assertIsNone(be.reconcile(self._status(0), {"status": "not_enabled"}))


class AutoCalibrationTests(unittest.TestCase):
    def test_calibrate_counter_settled_replaces_prior_but_keeps_today(self) -> None:
        from backend.shared_budget import calibrate_counter

        # Inflated legacy seed (118) vs settled prior days (8) + today's real-time calls (3) -> 11
        doc = {"month": "2026-12", "day": "2026-12-06", "month_count": 118, "day_count": 3, "hosts": {}}
        new_doc, changed = calibrate_counter(
            doc, day="2026-12-06", month="2026-12", billed_prior=8, billed_today=1, billed_total=9, allow_down=True
        )
        self.assertTrue(changed)
        self.assertEqual(new_doc["month_count"], 11)
        self.assertEqual(new_doc["day_count"], 3)

        # Undercounted counter (158) vs settled prior days (181) + today (4) -> 185
        doc2 = {"month": "2026-12", "day": "2026-12-06", "month_count": 158, "day_count": 4, "hosts": {}}
        new_doc2, changed2 = calibrate_counter(
            doc2, day="2026-12-06", month="2026-12", billed_prior=181, billed_today=0, billed_total=181, allow_down=True
        )
        self.assertTrue(changed2)
        self.assertEqual(new_doc2["month_count"], 185)
        self.assertEqual(new_doc2["day_count"], 4)

    def test_calibrate_counter_unsettled_only_adjusts_upward(self) -> None:
        from backend.shared_budget import calibrate_counter

        # Yesterday not yet fully exported: must NOT drop 118 down to 8
        doc = {"month": "2026-12", "day": "2026-12-06", "month_count": 118, "day_count": 2, "hosts": {}}
        new_doc, changed = calibrate_counter(
            doc, day="2026-12-06", month="2026-12", billed_prior=8, billed_today=0, billed_total=8, allow_down=False
        )
        self.assertFalse(changed)
        self.assertEqual(new_doc["month_count"], 118)

        # But if billed_total > counter, still raises upward to 181
        doc2 = {"month": "2026-12", "day": "2026-12-06", "month_count": 158, "day_count": 2, "hosts": {}}
        new_doc2, changed2 = calibrate_counter(
            doc2, day="2026-12-06", month="2026-12", billed_prior=181, billed_today=0, billed_total=181, allow_down=False
        )
        self.assertTrue(changed2)
        self.assertEqual(new_doc2["month_count"], 181)

    def test_calibrate_shared_counters_uses_exported_until_cutoff(self) -> None:
        from unittest import mock
        from backend.shared_budget import shared_counter

        now_dt = datetime(2026, 12, 6, 19, 30, tzinfo=be.TAIPEI_TZ)
        exported_after_midnight = str(datetime(2026, 12, 6, 17, 0, tzinfo=be.TAIPEI_TZ).timestamp())
        billing = {
            "status": "ok",
            "exported_until": exported_after_midnight,
            "days": [
                {"day": "2026-12-05", "nearby_enterprise": 181, "nearby_atmosphere": 8},
                {"day": "2026-12-06", "text_pro": 1},
            ],
            "month": {
                "nearby_enterprise": {"amount": 181},
                "nearby_atmosphere": {"amount": 8},
                "text_pro": {"amount": 9},
            },
        }
        calls: dict[str, dict] = {}

        def fake_cal(key: str, **kw):
            calls[key] = kw
            return {"month_count": kw["billed_prior"] + kw["billed_today"], "day_count": kw["billed_today"]}, True

        with (
            mock.patch.object(shared_counter, "online", return_value=True),
            mock.patch.object(shared_counter, "calibrate", side_effect=fake_cal),
        ):
            out = be.calibrate_shared_counters(billing, now=now_dt)

        self.assertTrue(calls["places_nearby_enterprise"]["allow_down"])
        self.assertEqual(calls["places_nearby_enterprise"]["billed_prior"], 181)
        self.assertEqual(calls["places_nearby_enterprise"]["billed_today"], 0)
        self.assertEqual(calls["places_text_pro"]["billed_today"], 1)
        self.assertIn("nearby_enterprise", out)


if __name__ == "__main__":
    unittest.main()
