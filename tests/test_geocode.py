"""As-you-type geocoding must stay free: Photon only, never Google Places or Nominatim."""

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
import backend.services.geocode_service as gs  # noqa: E402
from backend.app import app  # noqa: E402
from backend.security import rate_limiter  # noqa: E402

PHOTON_HIT = [{"type": "place", "name": "台北101", "address": "", "lat": 25.034, "lon": 121.564, "place_id": None, "google_maps_url": "", "source": "photon"}]


class GeocodeAutocompleteTests(unittest.TestCase):
    def setUp(self) -> None:
        patches = [
            mock.patch.object(gs, "GOOGLE_PLACES_API_KEY", "test-key"),
            mock.patch.object(gs.cache_store, "get", return_value=None),
            mock.patch.object(gs.cache_store, "set"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_autocomplete_uses_photon_only(self) -> None:
        with (
            mock.patch.object(gs, "_call_google_places_text") as google,
            mock.patch.object(gs, "_call_nominatim") as nominatim,
            mock.patch.object(gs, "_call_photon", return_value=PHOTON_HIT) as photon,
        ):
            res = gs.search_address_or_shop("台北101", autocomplete=True)
        google.assert_not_called()
        nominatim.assert_not_called()
        photon.assert_called_once()
        self.assertEqual(res["source"], "photon_autocomplete")

    def test_explicit_search_still_uses_google(self) -> None:
        with mock.patch.object(gs, "_call_google_places_text", return_value=PHOTON_HIT) as google:
            res = gs.search_address_or_shop("台北101")
        google.assert_called_once()
        self.assertEqual(res["source"], "google_places")


class GeocodeEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        patches = [mock.patch.object(config, "APP_ACCESS_PIN", "")]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        for bucket in ("geocode", "geocode_ac"):
            rate_limiter.clear(bucket, "127.0.0.1")
            self.addCleanup(rate_limiter.clear, bucket, "127.0.0.1")

    def test_autocomplete_flag_and_separate_rate_limit(self) -> None:
        with mock.patch("backend.app.search_address_or_shop", return_value={"places": [], "source": "x"}) as search:
            with app.test_client() as c:
                for _ in range(40):  # more than the explicit-search budget of 30
                    self.assertEqual(c.get("/api/geocode/search?q=台北&autocomplete=1").status_code, 200)
                self.assertEqual(c.get("/api/geocode/search?q=台北").status_code, 200)
        self.assertTrue(search.call_args_list[0].kwargs["autocomplete"])
        self.assertFalse(search.call_args_list[-1].kwargs["autocomplete"])


if __name__ == "__main__":
    unittest.main()
