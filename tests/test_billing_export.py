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

        # Inflated legacy seed (118) vs settled prior days (8) + today's real-time calls (3) -> 11 + margin 3
        doc = {"month": "2026-12", "day": "2026-12-06", "month_count": 118, "day_count": 3, "hosts": {}}
        new_doc, changed = calibrate_counter(
            doc, day="2026-12-06", month="2026-12", billed_prior=8, billed_today=1, billed_total=9, allow_down=True
        )
        self.assertTrue(changed)
        self.assertEqual(new_doc["month_count"], 14)
        self.assertEqual(new_doc["day_count"], 3)
        self.assertEqual(new_doc["calibrated_down_day"], "2026-12-06")
        self.assertEqual(new_doc["calibrated_down_from"], 118)

        # At most once a day: a second lowering the same day is refused
        again, changed_again = calibrate_counter(
            {**new_doc, "month_count": 60}, day="2026-12-06", month="2026-12",
            billed_prior=8, billed_today=1, billed_total=9, allow_down=True,
        )
        self.assertFalse(changed_again)
        self.assertEqual(again["month_count"], 60)

        # Undercounted counter (158) vs settled prior days (181) + today (4) -> 185
        doc2 = {"month": "2026-12", "day": "2026-12-06", "month_count": 158, "day_count": 4, "hosts": {}}
        new_doc2, changed2 = calibrate_counter(
            doc2, day="2026-12-06", month="2026-12", billed_prior=181, billed_today=0, billed_total=181, allow_down=True
        )
        self.assertTrue(changed2)
        self.assertEqual(new_doc2["month_count"], 185)
        self.assertEqual(new_doc2["day_count"], 4)

    def test_small_gaps_are_not_lowered(self) -> None:
        from backend.shared_budget import calibrate_counter

        # 262 vs bill 199 + today 55 (+ margin 6 = 260): within max(5, 5%) -> leave it alone
        doc = {"month": "2026-12", "day": "2026-12-07", "month_count": 262, "day_count": 55, "hosts": {}}
        _new, changed = calibrate_counter(
            doc, day="2026-12-07", month="2026-12", billed_prior=199, billed_today=47, billed_total=246, allow_down=True
        )
        self.assertFalse(changed)

    def test_counter_calls_keep_the_calibration_notes(self) -> None:
        from backend.shared_budget import next_counter

        doc = {"month": "2026-12", "day": "2026-12-06", "month_count": 14, "day_count": 3, "hosts": {},
               "calibrated_down_day": "2026-12-06", "calibrated_at": 1}
        _ok, new_doc, _write = next_counter(doc, 1, day="2026-12-06", month="2026-12", daily_limit=99, monthly_limit=999)
        self.assertEqual(new_doc["calibrated_down_day"], "2026-12-06")
        self.assertEqual(new_doc["month_count"], 15)

    def test_calibrate_counter_unsettled_only_adjusts_upward(self) -> None:
        from backend.shared_budget import calibrate_counter

        # Yesterday not yet fully exported: must NOT drop 118 down to 8
        doc = {"month": "2026-12", "day": "2026-12-06", "month_count": 118, "day_count": 2, "hosts": {}}
        new_doc, changed = calibrate_counter(
            doc, day="2026-12-06", month="2026-12", billed_prior=8, billed_today=0, billed_total=8, allow_down=False
        )
        self.assertFalse(changed)
        self.assertEqual(new_doc["month_count"], 118)

        # But if the bill is ahead, still raises: billed days 181 + today's live 2 -> 183
        doc2 = {"month": "2026-12", "day": "2026-12-06", "month_count": 158, "day_count": 2, "hosts": {}}
        new_doc2, changed2 = calibrate_counter(
            doc2, day="2026-12-06", month="2026-12", billed_prior=181, billed_today=0, billed_total=181, allow_down=False
        )
        self.assertTrue(changed2)
        self.assertEqual(new_doc2["month_count"], 183)

    @staticmethod
    def _billing(now_dt: datetime, **over) -> dict:
        b = {
            "status": "ok",
            "exported_until": str(now_dt.replace(hour=17, minute=0).timestamp()),
            "usage_until": str(now_dt.replace(hour=13, minute=0).timestamp()),
            "days": [
                {"day": "2026-12-05", "nearby_enterprise": 181, "nearby_atmosphere": 8},
                {"day": "2026-12-06", "text_pro": 1},
            ],
            "month": {
                "nearby_enterprise": {"amount": 181},
                "nearby_atmosphere": {"amount": 8},
                "text_pro": {"amount": 9},
            },
            "net_cost": 0,
            "charge": 0,
        }
        b.update(over)
        return b

    def _run(self, billing: dict, now_dt: datetime, official: int = 0) -> tuple[dict, dict]:
        from unittest import mock
        from backend.shared_budget import shared_counter

        calls: dict[str, dict] = {}

        def fake_cal(key: str, **kw):
            calls[key] = kw
            return {"month_count": kw["billed_prior"] + kw["billed_today"], "day_count": kw["billed_today"]}, True

        with (
            mock.patch.object(shared_counter, "online", return_value=True),
            mock.patch.object(shared_counter, "calibrate", side_effect=fake_cal),
            mock.patch.object(shared_counter, "read", return_value={}),
            mock.patch.object(pb.places_budget, "method_usage", return_value={"today": 0, "month": official}),
        ):
            out = be.calibrate_shared_counters(billing, now=now_dt)
        return calls, out

    def test_calibrate_shared_counters_splits_settled_days(self) -> None:
        now_dt = datetime(2026, 12, 6, 19, 30, tzinfo=be.TAIPEI_TZ)
        calls, out = self._run(self._billing(now_dt), now_dt, official=0)
        self.assertTrue(calls["places_nearby_enterprise"]["allow_down"])
        self.assertEqual(calls["places_nearby_enterprise"]["billed_prior"], 181)
        self.assertEqual(calls["places_nearby_enterprise"]["billed_today"], 0)
        self.assertEqual(calls["places_text_pro"]["billed_today"], 1)
        self.assertIn("nearby_enterprise", out)

    def test_each_guard_blocks_lowering_but_not_raising(self) -> None:
        now_dt = datetime(2026, 12, 6, 19, 30, tzinfo=be.TAIPEI_TZ)
        early = datetime(2026, 12, 6, 2, 0, tzinfo=be.TAIPEI_TZ)
        old_export = str(datetime(2026, 12, 4, 6, 0, tzinfo=be.TAIPEI_TZ).timestamp())
        cases = {
            "yesterday not fully in the bill": (self._billing(now_dt, usage_until=str(now_dt.replace(hour=1).timestamp())), now_dt),
            "no coverage info (older cloud)": (self._billing(now_dt, usage_until=None), now_dt),
            "bill older than 36 h": (self._billing(now_dt, exported_until=old_export), now_dt),
            "first days of the month": (self._billing(now_dt), now_dt.replace(day=2)),
            "unknown SKU": (self._billing(now_dt, month={"other:Autocomplete": {"amount": 4}}), now_dt),
            "charged": (self._billing(now_dt, charge=3.2), now_dt),
            "before 03:00": (self._billing(early, usage_until=str(early.timestamp())), early),
        }
        for name, (billing, when) in cases.items():
            with self.subTest(name):
                calls, _ = self._run(billing, when, official=0)
                self.assertTrue(calls, name)
                self.assertFalse(any(kw["allow_down"] for kw in calls.values()), name)

    def test_lowering_never_goes_below_cloud_monitoring(self) -> None:
        now_dt = datetime(2026, 12, 6, 19, 30, tzinfo=be.TAIPEI_TZ)
        # Google's own count says 400 calls per method, the bill far less: don't lower anything
        calls, _ = self._run(self._billing(now_dt), now_dt, official=400)
        self.assertFalse(any(kw["allow_down"] for kw in calls.values()))


class ChargeStopTests(unittest.TestCase):
    def test_summary_counts_trial_credits_as_charge(self) -> None:
        rows = [{"sku": "Nearby Search Enterprise", "day": "2026-12-05", "amount": "1200", "cost": "40",
                 "credits": "-40", "credits_kept": "0", "currency": "TWD", "exported": "1", "usage_until": "1796500000"}]
        out = be.summarize(rows)
        self.assertEqual(out["net_cost"], 0)
        self.assertEqual(out["charge"], 40)
        self.assertEqual(out["usage_until"], 1796500000.0)
        self.assertTrue(be.places_charged({"status": "ok", **out}))
        self.assertFalse(be.places_charged({"status": "ok", "net_cost": 0, "charge": 0}))
        self.assertTrue(be.places_charged({"status": "ok", "net_cost": 2}))  # older cloud without "charge"

    def test_charge_stops_every_places_call(self) -> None:
        from unittest import mock

        with mock.patch.object(pb, "places_billing_stop", return_value=True):
            self.assertFalse(pb.places_budget.try_consume(1, sku="text_pro"))
            self.assertFalse(pb.places_budget.blocked_here("nearby_enterprise"))
            with self.assertRaises(pb.PlacesBudgetExceeded) as ctx:
                pb.places_budget.require(1, sku="nearby_enterprise")
            self.assertIn("帳單", str(ctx.exception))
        self.assertTrue(pb.places_budget.try_consume(0))


class ServiceCostTests(unittest.TestCase):
    """All services this month: free tier, free-trial credit and what is really owed."""

    def test_free_tier_trial_and_owed_are_split(self) -> None:
        rows = [
            {"service": "Cloud Run", "cost": "3.2564", "trial": "-0.0239", "free_tier": "-3.2325", "currency": "TWD"},
            {"service": "Artifact Registry", "cost": "0.0001", "trial": "-0.0001", "free_tier": "0"},
            {"service": "Places API (New)", "cost": "0", "trial": "0", "free_tier": "0"},
        ]
        out = be.summarize_services(rows)
        self.assertEqual(out["currency"], "TWD")
        self.assertAlmostEqual(out["beyond_free"], 0.024, places=4)
        self.assertAlmostEqual(out["trial_used"], 0.024, places=4)
        self.assertEqual(out["owed"], 0.0)
        self.assertTrue(out["beyond_alert"])
        self.assertFalse(out["owed_alert"])
        self.assertEqual([r["service"] for r in out["rows"]], ["Cloud Run", "Artifact Registry"])

    def test_all_within_free_tier_raises_nothing(self) -> None:
        out = be.summarize_services([{"service": "Cloud Run", "cost": "1.5", "trial": "0", "free_tier": "-1.5"}])
        self.assertFalse(out["beyond_alert"])
        self.assertFalse(out["owed_alert"])
        self.assertEqual(out["beyond_free"], 0.0)

    def test_cost_not_covered_by_any_credit_is_owed(self) -> None:
        out = be.summarize_services([{"service": "Cloud Run", "cost": "2", "trial": "-0.5", "free_tier": "-1"}])
        self.assertTrue(out["owed_alert"])
        self.assertAlmostEqual(out["owed"], 0.5)

    def test_query_covers_every_service(self) -> None:
        q = be.build_services_query("p", "billing_export", datetime(2026, 12, 1, tzinfo=be.TAIPEI_TZ))
        self.assertNotIn("places", q.lower())
        self.assertIn("GROUP BY service", q)
        self.assertIn("type = 'PROMOTION'", q)

    def test_trial_end_date_is_added_to_the_cached_bill(self) -> None:
        from unittest import mock

        with mock.patch.object(be, "_cached", {"status": "ok"}), mock.patch.object(be, "_next_refresh", float("inf")),                 mock.patch.object(be.config, "FREE_TRIAL_ENDS", "2027-03-01"), mock.patch.dict(os.environ, {"BILLING_EXPORT": "1"}):
            self.assertEqual(be.get_billing_usage()["trial_ends"], "2027-03-01")


if __name__ == "__main__":
    unittest.main()
