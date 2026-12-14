"""Offline tests for the NOAA outage breaker in scripts/climate_pipeline.py.
Replays 2026-12-14, when CDO and access-services both answered 503 all run.
No network. Run: python -m unittest discover -s tests -v"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import climate_pipeline as cp  # noqa: E402


class Resp:
    def __init__(self, status, text="", payload=None):
        self.status_code, self.text, self._payload = status, text, payload or {}

    def json(self):
        return self._payload


CSV_OK = ("DATE,TMAX,TMIN\n2025-01-01,60,45\n2025-01-02,62,44\n")
STATION = {"id": "USW00012960", "name": "Houston, TX"}


class Breaker(unittest.TestCase):
    def setUp(self):
        cp.NOAA_DOWN, cp.NOAA_5XX_STREAK, cp.NOAA_5XX_TOTAL = False, 0, 0
        cp.QUOTA_EXHAUSTED = False
        cp.NOAA_TOKEN = "t"
        self.sleep = mock.patch.object(cp.time, "sleep").start()
        self.addCleanup(mock.patch.stopall)

    def test_all_503_trips_breaker_and_stops_calling_noaa(self):
        get = mock.patch.object(cp.requests, "get", return_value=Resp(503)).start()
        for _ in range(4):                       # 4 cities' incremental [2025, 2026]
            self.assertIsNone(cp.fetch_noaa(STATION, [2025, 2026]))
        self.assertTrue(cp.NOAA_DOWN)
        calls = get.call_count
        self.assertLessEqual(calls, cp.NOAA_DOWN_AFTER)
        # Once down, nothing else goes out: temps, GSOD fill, humidity.
        self.assertIsNone(cp.fetch_noaa(STATION, [2025, 2026]))
        self.assertIsNone(cp.fetch_gsod("08535099999", [2025, 2026]))
        self.assertIsNone(cp.fetch_humidity(STATION["id"]))
        self.assertEqual(get.call_count, calls)

    def test_national_sources_are_not_blocked(self):
        cp.NOAA_DOWN = True
        with mock.patch.object(cp, "fetch_national", return_value="smn") as nat:
            self.assertEqual(cp.fetch_noaa({"id": "x", "source": "smn"}, [2026]), "smn")
        nat.assert_called_once()

    def test_cdo_503_falls_back_to_access_services(self):
        def get(url, **kw):
            return Resp(503) if "cdo-web" in url else Resp(200, CSV_OK)
        mock.patch.object(cp.requests, "get", side_effect=get).start()
        out = cp.fetch_noaa(STATION, [2025, 2026])
        self.assertIsNotNone(out)
        self.assertEqual(len(out), 4)            # 2 days × TMAX/TMIN
        self.assertFalse(cp.NOAA_DOWN)

    def test_success_resets_streak(self):
        seq = [Resp(503)] * (cp.NOAA_DOWN_AFTER - 1) + [Resp(200)] + [Resp(503)] * 3
        mock.patch.object(cp.requests, "get", side_effect=seq).start()
        for _ in seq:
            cp.noaa_get("https://www.ncei.noaa.gov/x")
        self.assertFalse(cp.NOAA_DOWN)
        self.assertEqual(cp.NOAA_5XX_STREAK, 3)


if __name__ == "__main__":
    unittest.main()
