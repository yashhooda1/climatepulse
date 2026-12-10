"""Offline tests for the Lisbon GSOD gap-fill (merge_fill / fetch_gsod)."""
import sys
import unittest
from pathlib import Path
from unittest import mock

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import climate_pipeline as cp  # noqa: E402


def long(rows):
    """rows: (date, tmax, tmin) with None for a missing half."""
    out = []
    for d, tx, tn in rows:
        if tx is not None:
            out.append({"date": d, "datatype": "TMAX", "value": tx})
        if tn is not None:
            out.append({"date": d, "datatype": "TMIN", "value": tn})
    return pd.DataFrame(out)


class MergeFill(unittest.TestCase):
    def test_ghcn_days_win_and_gaps_are_filled(self):
        base = long([("2020-01-01", 60.0, 45.0)])
        fill = long([("2020-01-01", 99.0, 99.0), ("2020-01-02", 58.0, 44.0)])
        out, n = cp.merge_fill(base, fill)
        self.assertEqual(n, 1)
        tx = out[out["datatype"] == "TMAX"].set_index("date")["value"]
        self.assertEqual(tx["2020-01-01"], 60.0)      # GHCN-D kept, never overwritten
        self.assertEqual(tx["2020-01-02"], 58.0)      # gap filled

    def test_half_day_is_replaced_whole_never_mixed(self):
        base = long([("2020-03-05", 70.0, None)])      # GHCN-D has only Tmax
        fill = long([("2020-03-05", 68.0, 52.0)])
        out, n = cp.merge_fill(base, fill)
        self.assertEqual(n, 1)
        day = out[out["date"] == "2020-03-05"].set_index("datatype")["value"]
        self.assertEqual((day["TMAX"], day["TMIN"]), (68.0, 52.0))
        self.assertEqual(len(out[out["date"] == "2020-03-05"]), 2)

    def test_incomplete_fill_day_is_ignored(self):
        out, n = cp.merge_fill(long([("2020-01-01", 60.0, 45.0)]), long([("2020-01-02", 58.0, None)]))
        self.assertEqual(n, 0)
        self.assertNotIn("2020-01-02", set(out["date"]))

    def test_cdo_timestamps_and_no_base(self):
        base = long([("2020-01-01T00:00:00", 60.0, 45.0)])
        out, n = cp.merge_fill(base, long([("2020-01-01", 1.0, 1.0)]))
        self.assertEqual(n, 0)                        # same day despite the T00:00:00
        out, n = cp.merge_fill(None, long([("2020-01-02", 58.0, 44.0)]))
        self.assertEqual(n, 1)
        self.assertIs(cp.merge_fill(base, None)[0], base)

    def test_fill_flows_through_process(self):
        base = long([("2020-01-01", 60.0, 45.0)])
        out, _ = cp.merge_fill(base, long([("2020-01-02", 58.0, 44.0)]))
        daily = cp.process(out)
        self.assertEqual(list(daily["date"].dt.strftime("%Y-%m-%d")), ["2020-01-01", "2020-01-02"])


class FetchGSOD(unittest.TestCase):
    CSV = ('"STATION","DATE","MAX","MIN"\n'
           '"08535099999","2020-01-01","  57.6","  44.6"\n'
           '"08535099999","2020-01-02","9999.9","  46.4"\n')

    def test_parses_and_drops_missing(self):
        with mock.patch.object(cp.requests, "get",
                               return_value=mock.Mock(status_code=200, text=self.CSV)):
            out = cp.fetch_gsod("08535099999", [2020])
        self.assertEqual(sorted(out["date"].unique()), ["2020-01-01"])
        self.assertEqual(out[out["datatype"] == "TMAX"]["value"].iloc[0], 57.6)

    def test_failure_is_soft(self):
        with mock.patch.object(cp.requests, "get", side_effect=OSError("down")):
            self.assertIsNone(cp.fetch_gsod("08535099999", [2020]))

    def test_lisbon_config_same_site_and_rebuilds(self):
        cfg = cp.STATIONS["LIS"]
        self.assertEqual(cfg["gsod_fill"], "08535099999")   # Geofísica, not the airport (08536)
        self.assertNotEqual(cfg["cache_id"], cfg["id"])       # new key → one full rebuild


if __name__ == "__main__":
    unittest.main()
