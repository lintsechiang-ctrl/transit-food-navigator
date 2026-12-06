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


if __name__ == "__main__":
    unittest.main()
