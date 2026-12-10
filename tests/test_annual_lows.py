"""Offline tests for the yearly-low block in scripts/climate_pipeline.py.
No network. Run: python -m unittest discover -s tests -v"""
import sys
import unittest
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import climate_pipeline as cp  # noqa: E402


def daily_for(year, tmin_by_date, base=50.0, full=True):
    """A year of daily rows at `base` °F, with chosen dates overridden."""
    dates = pd.date_range(f"{year}-01-01", f"{year}-12-31" if full else f"{year}-03-31")
    df = pd.DataFrame({"date": dates})
    df["year"], df["month"] = df["date"].dt.year, df["date"].dt.month
    df["tmin"] = base
    for d, v in tmin_by_date.items():
        df.loc[df["date"] == pd.Timestamp(d), "tmin"] = v
    df["tmax"] = df["tmin"] + 20
    df["tmean"] = (df["tmax"] + df["tmin"]) / 2
    return df[cp.DAILY_COLS]


class AnnualLows(unittest.TestCase):
    def test_low_date_and_both_units(self):
        d = daily_for(2021, {"2021-02-16": 13.0, "2021-01-05": 30.0})
        [r] = cp.compute_annual_lows(d, current_year=2026)
        self.assertEqual((r["year"], r["tmin_f"], r["date"]), (2021, 13.0, "2021-02-16"))
        self.assertEqual(r["tmin_c"], -10.6)
        self.assertTrue(r["complete"])
        self.assertFalse(r["partial"])

    def test_ties_report_first_date_and_count(self):
        d = daily_for(2020, {"2020-12-20": 10.0, "2020-01-03": 10.0})
        [r] = cp.compute_annual_lows(d, current_year=2026)
        self.assertEqual(r["date"], "2020-01-03")
        self.assertEqual(r["tied_days"], 2)

    def test_partial_and_incomplete_years_kept_but_flagged(self):
        d = pd.concat([daily_for(2025, {}), daily_for(2026, {"2026-01-20": 5.0}, full=False)])
        rows = {r["year"]: r for r in cp.compute_annual_lows(d, current_year=2026)}
        self.assertEqual(sorted(rows), [2025, 2026])
        self.assertTrue(rows[2026]["partial"])
        self.assertFalse(rows[2026]["complete"])
        self.assertEqual(rows[2026]["tmin_c"], -15.0)

    def test_metric_conversion_freezing_point(self):
        self.assertEqual(cp.f_to_c(32), 0.0)
        self.assertEqual(cp.f_to_c(-40), -40.0)

    def test_summary_sorted_coldest_first_with_missing(self):
        result = {
            "IAH": {"name": "Houston, TX", "annual_lows": [
                {"year": 2026, "tmin_f": 25.0, "tmin_c": -3.9, "date": "2026-01-25"}]},
            "ANC": {"name": "Anchorage, AK", "annual_lows": [
                {"year": 2026, "tmin_f": -12.0, "tmin_c": -24.4, "date": "2026-02-02"}]},
        }
        s = cp.summarize_year_lows(result, 2026)
        self.assertEqual([r["code"] for r in s["stations"]], ["ANC", "IAH"])
        self.assertEqual(s["coldest"], "ANC")
        self.assertEqual(len(s["missing"]), len(cp.STATIONS) - 2)


class KansasCityStation(unittest.TestCase):
    def test_segments_are_contiguous_and_live_id_last(self):
        cfg = cp.STATIONS["MCI"]
        (old, _, old_end), (new, new_start, new_end) = cfg["segments"]
        self.assertEqual((old, new), ("USW00013988", "USW00003947"))
        gap = pd.Timestamp(new_start) - pd.Timestamp(old_end)
        self.assertEqual(gap, pd.Timedelta(days=1))   # no overlap, no hole
        self.assertIsNone(new_end)
        self.assertEqual(cfg["id"], new)
        self.assertEqual(len(cp.STATIONS), 26)


if __name__ == "__main__":
    unittest.main()
