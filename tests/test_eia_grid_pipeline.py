import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import eia_grid_pipeline as eia  # noqa: E402


def payload(rows):
    return {"response": {"data": rows}}


class Units(unittest.TestCase):
    def test_million_kwh_converts_to_twh(self):
        # What EIA returned on 2026-12-08: 4,429,501.6 million kWh for 2025.
        got = eia.parse_eia(payload([{"period": "2025", "value": "4429501.6", "unit": "Million Kilowatthours"}]))
        self.assertEqual(got, {2025: 4429.5})

    def test_billion_kwh_is_already_twh(self):
        got = eia.parse_eia(payload([{"period": "2024", "value": "4304.2", "unit": "Billion Kilowatthours"}]))
        self.assertEqual(got, {2024: 4304.2})

    def test_unknown_unit_refuses(self):
        with self.assertRaises(ValueError):
            eia.parse_eia(payload([{"period": "2025", "value": "1", "unit": "Quadrillion Btu"}]))


class Main(unittest.TestCase):
    def run_main(self, rows):
        with tempfile.TemporaryDirectory() as d:
            eia.OUT_PATH = Path(d) / "grid.json"
            with mock.patch.dict("os.environ", {"EIA_API_KEY": "k"}), \
                 mock.patch.object(eia, "fetch_eia", return_value=payload(rows)):
                eia.main()
            return json.loads(eia.OUT_PATH.read_text()) if eia.OUT_PATH.exists() else None

    def test_publishes_twh(self):
        g = self.run_main([{"period": "2025", "value": "4429501.6", "unit": "Million Kilowatthours"},
                           {"period": "2024", "value": "4304200.0", "unit": "Million Kilowatthours"}])
        self.assertEqual(g["us_total_twh"], 4429.5)
        self.assertEqual(g["series"][0], {"year": 2024, "twh": 4304.2})

    def test_implausible_total_keeps_last_good(self):
        # A unit the table doesn't know about yet but mislabelled as TWh.
        g = self.run_main([{"period": "2025", "value": "4429501.6", "unit": "Billion Kilowatthours"}])
        self.assertIsNone(g)


if __name__ == "__main__":
    unittest.main()
