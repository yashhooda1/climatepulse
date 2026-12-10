"""Offline tests for scripts/national_sources.py (SMN Mexico, INMET Brazil).
Fixtures mirror each source's published format; no network."""
import sys
import unittest
from pathlib import Path
from unittest import mock

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import national_sources as ns  # noqa: E402

SMN_TEXT = """COMISIÓN NACIONAL DEL AGUA
COORDINACIÓN GENERAL DEL SERVICIO METEOROLÓGICO NACIONAL
BASE DE DATOS CLIMATOLÓGICA NACIONAL

REGISTRO DIARIO HISTÓRICO
EMISIÓN   : 10/07/2026

DATOS DISPONIBLES EN LA BASE DE DATOS A: JULY DE 2026;
CON LA INFORMACIÓN SUMINISTRADA POR LAS UNIDADES ADMINISTRATIVAS

 ESTACIÓN  : 9048
 NOMBRE    : TACUBAYA CENTRAL (OBS)
 ESTADO    : CIUDAD DE MÉXICO
 SITUACIÓN : OPERANDO
 ALTITUD   : 2309 msnm

FECHA\t\tPRECIP\tEVAP\tTMAX\tTMIN
\t\t(mm)\t(mm)\t(°C )\t(°C)
2024-01-01\t0\tNULO\t21.5\t4
2024-01-02\t0.3\t3.1\t22\t3.5
2024-01-03\t0\tNULO\tNULO\t5
2024-01-04\t0\tNULO\t10\t12
2024-01-05\t0\tNULO\t20\t-1.5
"""


def inmet_csv(rows, iso=False):
    head = ("REGIAO:;SE\nUF:;SP\nESTACAO:;SAO PAULO - MIRANTE\nCODIGO (WMO):;A701\n"
            "LATITUDE:;-23,49\nLONGITUDE:;-46,62\nALTITUDE:;785,16\nDATA DE FUNDACAO:;25/07/06\n")
    cols = ("Data;Hora UTC;PRECIPITAÇÃO TOTAL, HORÁRIO (mm);TEMPERATURA DO AR - BULBO SECO, HORARIA (°C);"
            "TEMPERATURA MÁXIMA NA HORA ANT. (AUT) (°C);TEMPERATURA MÍNIMA NA HORA ANT. (AUT) (°C);\n")
    if iso:
        cols = cols.replace("Data;Hora UTC", "DATA (YYYY-MM-DD);HORA (UTC)")
    body = "".join(f"{d};{h};0;{t};{mx};{mn};\n" for d, h, t, mx, mn in rows)
    return head + cols + body


def full_day(date_utc_next, base_max, base_min, iso=False, missing=()):
    """24 hour-ending readings covering one local day (03 UTC → 02 UTC next day)."""
    rows = []
    d0 = pd.Timestamp(date_utc_next)
    for k in range(24):
        ts = d0 + pd.Timedelta(hours=4 + k)         # hours ending 04..03 UTC
        if k in missing:
            mx = mn = "-9999"
        else:
            mx, mn = f"{base_max + (k == 12):.1f}".replace(".", ","), f"{base_min - (k == 5):.1f}".replace(".", ",")
        d = ts.strftime("%Y-%m-%d") if iso else ts.strftime("%Y/%m/%d")
        h = ts.strftime("%H%M") if iso else ts.strftime("%H%M") + " UTC"
        rows.append((d, h, "20,0", mx, mn))
    return rows


class SMN(unittest.TestCase):
    def test_parse_header_and_rows(self):
        df, meta = ns.parse_smn(SMN_TEXT)
        self.assertEqual(meta["ESTACION"], "9048")
        self.assertEqual(meta["SITUACION"], "OPERANDO")
        self.assertEqual(meta["DISPONIBLES"], "JULY DE 2026")
        self.assertEqual(len(df), 5)
        self.assertTrue(pd.isna(df.loc[df["date"] == "2024-01-03", "tmax_c"]).all())

    def test_long_shape_drops_bad_rows_and_converts(self):
        df, _ = ns.parse_smn(SMN_TEXT)
        out = ns._long(df)
        days = sorted(out["date"].unique())
        # 01-03 has a NULO max; 01-04 has max < min → both dropped.
        self.assertEqual(days, ["2024-01-01", "2024-01-02", "2024-01-05"])
        v = out[(out["date"] == "2024-01-05") & (out["datatype"] == "TMIN")]["value"].iloc[0]
        self.assertAlmostEqual(v, 29.3)

    def test_fetch_smn_filters_years_and_survives_outage(self):
        ok = mock.Mock(status_code=200, content=SMN_TEXT.encode("utf-8"), text=SMN_TEXT)
        with mock.patch.object(ns.requests, "get", return_value=ok):
            out = ns.fetch_smn({"smn_id": "9048", "smn_state": "df"}, [2024])
        self.assertEqual(set(out["datatype"]), {"TMAX", "TMIN"})
        with mock.patch.object(ns.requests, "get", side_effect=OSError("down")):
            self.assertIsNone(ns.fetch_smn({"smn_id": "9048", "smn_state": "df"}, [2024]))


class INMET(unittest.TestCase):
    def test_hourly_to_local_daily_both_formats(self):
        for iso in (False, True):
            text = inmet_csv(full_day("2024-01-10", 28.0, 18.0, iso=iso), iso=iso)
            d = ns.parse_inmet_hourly(text).dropna()
            self.assertEqual(list(d["date"]), ["2024-01-10"], iso)
            self.assertEqual((d["tmax_c"].iloc[0], d["tmin_c"].iloc[0]), (29.0, 17.0))

    def test_day_with_too_few_hours_is_empty(self):
        text = inmet_csv(full_day("2024-01-10", 28.0, 18.0, missing=range(6)))
        d = ns.parse_inmet_hourly(text)
        self.assertTrue(d[d["date"] == "2024-01-10"][["tmax_c", "tmin_c"]].isna().all().all())

    def test_bdmep_seed_formats(self):
        semi = ("Nome: SAO PAULO(MIRANTE)\nCodigo Estacao: 83781\n\n"
                "Data Medicao;TEMPERATURA MAXIMA, DIARIA(°C);TEMPERATURA MINIMA, DIARIA(°C);\n"
                "1970-01-01;27,3;17,9;\n1970-01-02;null;18,0;\n")
        d = ns.parse_bdmep(semi)
        self.assertEqual(d["tmax_c"].iloc[0], 27.3)
        self.assertTrue(pd.isna(d["tmax_c"].iloc[1]))
        comma = "Data,TEMPERATURA MAXIMA (°C),TEMPERATURA MINIMA (°C)\n02/01/1970,26.5,17.0\n"
        self.assertEqual(ns.parse_bdmep(comma)["date"].iloc[0], "1970-01-02")

    def test_fetch_inmet_stitches_seed_and_auto(self):
        seed = ns.parse_bdmep("Data;TEMPERATURA MAXIMA;TEMPERATURA MINIMA\n"
                              "2006-06-30;20,0;10,0\n2006-07-01;99,0;98,0\n")
        auto = pd.DataFrame({"date": ["2006-07-01", "2006-07-02"], "tmax_c": [21.0, 22.0], "tmin_c": [11.0, 12.0]})
        cfg = {"inmet_auto": "A701", "inmet_auto_start": "2006-07-01", "inmet_seed": "83781"}
        fake_seed = mock.Mock(read_text=lambda encoding: "", name="83781.csv")
        with mock.patch.object(ns, "inmet_seed_path", return_value=fake_seed), \
             mock.patch.object(ns, "parse_bdmep", return_value=seed), \
             mock.patch.object(ns, "_inmet_year", return_value=auto):
            out = ns.fetch_inmet(cfg, [2006], current_year=2026)
        tmax = out[out["datatype"] == "TMAX"].set_index("date")["value"]
        self.assertEqual(list(tmax.index), ["2006-06-30", "2006-07-01", "2006-07-02"])
        self.assertAlmostEqual(tmax["2006-07-01"], 69.8)   # automatic wins, not the seed's 99

    def test_year_boundary_stub_does_not_replace_full_day(self):
        full = pd.DataFrame({"date": ["2024-12-31"], "tmax_c": [30.0], "tmin_c": [20.0]})
        stub = pd.DataFrame({"date": ["2024-12-31"], "tmax_c": [None], "tmin_c": [None]})
        cfg = {"inmet_auto": "A701", "inmet_auto_start": "2024-01-01"}
        with mock.patch.object(ns, "inmet_seed_path", return_value=None), \
             mock.patch.object(ns, "_inmet_year", side_effect=[full, stub]):
            out = ns.fetch_inmet(cfg, [2024, 2025], current_year=2026)
        self.assertEqual(len(out[out["datatype"] == "TMAX"]), 1)


class INMETResilience(unittest.TestCase):
    def test_years_before_the_request_are_retried(self):
        """A year that failed earlier (a hole behind the cache) is asked for
        again on an incremental run that only requests the latest years."""
        seen = []
        def fake_year(auto_id, y, cur):
            seen.append(y)
            return pd.DataFrame({"date": [f"{y}-03-01"], "tmax_c": [25.0], "tmin_c": [15.0]})
        cfg = {"inmet_auto": "A701", "inmet_auto_start": "2006-07-01"}
        with mock.patch.object(ns, "inmet_seed_path", return_value=None), \
             mock.patch.object(ns, "_inmet_year", side_effect=fake_year):
            out = ns.fetch_inmet(cfg, [2025, 2026], current_year=2026)
        self.assertEqual(seen, list(range(2006, 2027)))
        self.assertIn("2009-03-01", set(out["date"]))

    def _resp(self, status, body, headers):
        r = mock.MagicMock(status_code=status, headers=headers)
        r.__enter__.return_value = r
        r.iter_content.return_value = [body] if isinstance(body, bytes) else body
        return r

    def test_download_resumes_after_broken_stream(self):
        def broken():
            yield b"abcd"
            raise OSError("Connection broken: IncompleteRead")
        calls = []
        def get(url, headers, timeout, stream):
            calls.append(headers.get("Range"))
            if len(calls) == 1:
                return self._resp(200, broken(), {"Content-Length": "10"})
            return self._resp(206, b"efghij", {"Content-Range": "bytes 4-9/10"})
        with mock.patch.object(ns.requests, "get", side_effect=get):
            self.assertEqual(ns._download("u"), b"abcdefghij")
        self.assertEqual(calls, [None, "bytes=4-"])

    def test_download_gives_up_and_rejects_short_files(self):
        with mock.patch.object(ns.requests, "get",
                               return_value=self._resp(200, b"abc", {"Content-Length": "10"})):
            self.assertIsNone(ns._download("u", attempts=2))
        with mock.patch.object(ns.requests, "get",
                               return_value=self._resp(404, b"", {})):
            self.assertIsNone(ns._download("u"))


class PipelineWiring(unittest.TestCase):
    def test_national_stations_are_optional_with_own_sources(self):
        import climate_pipeline as cp
        self.assertEqual(cp.STATIONS["MEX"]["source"], "smn")
        self.assertEqual(cp.STATIONS["SAO"]["source"], "inmet")
        self.assertTrue(cp.STATIONS["MEX"]["optional"] and cp.STATIONS["SAO"]["optional"])
        required = [c for c, s in cp.STATIONS.items() if not s.get("optional")]
        self.assertEqual(len(required), 29)


if __name__ == "__main__":
    unittest.main()
