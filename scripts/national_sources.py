"""National weather-service sources for cities NOAA's GHCN-Daily can't cover.

Every fetcher returns rows in the same long shape the NOAA fetchers do —
columns date (YYYY-MM-DD), datatype ("TMAX"/"TMIN"), value (°F) — so
process(), the cache, the quality guards and the gold build are unchanged.
A fetcher returns None when the source is unreachable or empty; the caller
treats that exactly like a NOAA miss.

Sources
-------
SMN (Mexico, CONAGUA): one "REGISTRO DIARIO HISTÓRICO" text file per
    conventional station: a header block, then tab-separated
    FECHA / PRECIP / EVAP / TMAX / TMIN rows in mm and °C, "NULO" = missing.
    The file is reissued every few months, so the latest rows lag by months.

INMET (Brazil): two pieces at one site, stitched like Toronto.
    * Automatic station (e.g. A701, São Paulo – Mirante de Santana) from
      INMET's yearly bulk ZIPs at portal.inmet.gov.br/dadoshistoricos:
      hourly rows, aggregated here to daily Tmax/Tmin on the local day.
      Only years the station existed are fetched; each year's extract is
      kept under data/bronze/inmet/ so a ZIP is downloaded once per year
      (the current year again when INMET reissues it, roughly monthly).
    * Optional history seed: a one-time BDMEP export of the conventional
      station at the same site (e.g. 83781), saved as
      data/bronze/inmet/<id>.csv. BDMEP is a web form with no API, so the
      file is committed rather than fetched. Seed rows cover dates up to
      the automatic station's first full day; automatic rows win after.

Stdlib + pandas + requests only.
"""
from __future__ import annotations

import csv
import io
import json
import re
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import requests

ROOT = Path(__file__).resolve().parent.parent
BRONZE = ROOT / "data" / "bronze"
UA = {"User-Agent": "ClimatePulse/1.0 (+https://github.com/yashhooda1/climatepulse)"}


def c_to_f(c):
    return c * 9.0 / 5.0 + 32.0


def _long(daily: pd.DataFrame) -> pd.DataFrame | None:
    """date/tmax_c/tmin_c → the long °F shape the pipeline expects."""
    daily = daily.dropna(subset=["tmax_c", "tmin_c"])
    # A max below its min is a transcription error, not weather.
    daily = daily[daily["tmax_c"] >= daily["tmin_c"]]
    if daily.empty:
        return None
    out = pd.concat([
        pd.DataFrame({"date": daily["date"], "datatype": "TMAX", "value": c_to_f(daily["tmax_c"]).round(2)}),
        pd.DataFrame({"date": daily["date"], "datatype": "TMIN", "value": c_to_f(daily["tmin_c"]).round(2)}),
    ], ignore_index=True)
    out["date"] = pd.to_datetime(out["date"]).dt.strftime("%Y-%m-%d")
    return out


def _in_years(df: pd.DataFrame, years) -> pd.DataFrame:
    y = pd.to_datetime(df["date"]).dt.year
    return df[(y >= min(years)) & (y <= max(years))]


def _num(s):
    """'12,5' / '12.5' / 'NULO' / '-9999' / '' → float or None."""
    if s is None:
        return None
    s = str(s).strip().replace(",", ".")
    if not s or s.upper() in {"NULO", "NULL", "NAN", "NA"}:
        return None
    try:
        v = float(s)
    except ValueError:
        return None
    return None if v <= -999 else v


# ── SMN (Mexico) ─────────────────────────────────────────────────────────────
SMN_URLS = (
    "https://smn.conagua.gob.mx/tools/RESOURCES/Normales_Climatologicas/Diarios/{state}/dia{sid:0>5}.txt",
    "https://smn.conagua.gob.mx/tools/RESOURCES/Diarios/{sid}.txt",
)


def parse_smn(text: str) -> tuple[pd.DataFrame, dict]:
    """REGISTRO DIARIO HISTÓRICO text → (daily °C frame, header dict)."""
    meta, rows, in_data = {}, [], False
    for line in text.splitlines():
        if not in_data:
            m = re.match(r"\s*([A-ZÁÉÍÓÚÑ\- ]+?)\s*:\s*(.*)$", line)
            if m and m.group(1).strip() in {"ESTACIÓN", "ESTACION", "NOMBRE", "SITUACIÓN",
                                             "SITUACION", "EMISIÓN", "EMISION"}:
                meta[m.group(1).strip().replace("Ó", "O")] = m.group(2).strip()
            if line.upper().startswith("DATOS DISPONIBLES"):
                meta["DISPONIBLES"] = line.split(":", 1)[-1].strip(" ;")
            if line.strip().upper().startswith("FECHA"):
                in_data = True
            continue
        parts = re.split(r"\t+|\s{2,}", line.strip())
        if len(parts) < 5 or not re.match(r"\d{4}-\d{2}-\d{2}$", parts[0]):
            continue                               # units line, blanks, footers
        rows.append((parts[0], _num(parts[3]), _num(parts[4])))
    df = pd.DataFrame(rows, columns=["date", "tmax_c", "tmin_c"])
    # SMN keys a day once; if a reissue ever duplicates one, keep the last.
    df = df.drop_duplicates(subset="date", keep="last")
    # Physical bounds for a populated station (°C).
    df.loc[~df["tmax_c"].between(-30, 50), "tmax_c"] = None
    df.loc[~df["tmin_c"].between(-40, 40), "tmin_c"] = None
    return df, meta


def fetch_smn(cfg, years):
    sid, state = cfg["smn_id"], cfg["smn_state"]
    for tmpl in SMN_URLS:
        url = tmpl.format(sid=sid, state=state)
        try:
            r = requests.get(url, headers=UA, timeout=90)
            if r.status_code != 200 or "FECHA" not in r.text[:5000].upper():
                print(f"    SMN {url} → HTTP {r.status_code}")
                continue
            try:
                text = r.content.decode("utf-8")
            except UnicodeDecodeError:
                text = r.content.decode("latin-1")
            daily, meta = parse_smn(text)
            print(f"    SMN {sid} {meta.get('NOMBRE', '')}: {len(daily)} days, "
                  f"situación {meta.get('SITUACION', '?')}, data to {meta.get('DISPONIBLES', '?')}")
            out = _long(daily)
            return _in_years(out, years) if out is not None else None
        except Exception as e:                     # network, TLS, parse
            print(f"    SMN fetch failed ({url}): {e}")
    return None


# ── INMET (Brazil) ───────────────────────────────────────────────────────────
INMET_ZIP = "https://portal.inmet.gov.br/uploads/dadoshistoricos/{year}.zip"
INMET_DIR = BRONZE / "inmet"
MIN_HOURS = 20          # hourly max/min readings needed to call a day complete


def parse_inmet_hourly(text: str, utc_offset_h: int = -3) -> pd.DataFrame:
    """One automatic-station CSV from a yearly ZIP → daily Tmax/Tmin (°C).

    The CSV has a few 'KEY:;value' lines, then a header row. Columns are found
    by name because INMET changed the date/hour formats over the years
    ('2018-01-01' / '2024/01/01', '0000' / '0000 UTC' / '00:00')."""
    lines = text.splitlines()
    hdr_i = next(i for i, l in enumerate(lines)
                 if l.upper().startswith(("DATA", "DATE")) and "HORA" in l.upper())
    reader = csv.reader(lines[hdr_i:], delimiter=";")
    header = [h.strip().upper() for h in next(reader)]

    def col(*keys):
        for i, h in enumerate(header):
            if all(k in h for k in keys):
                return i
        raise KeyError(keys)
    i_d, i_h = 0, 1
    i_max = col("MÁXIMA NA HORA") if any("MÁXIMA NA HORA" in h for h in header) else col("MAXIMA NA HORA")
    i_min = col("MÍNIMA NA HORA") if any("MÍNIMA NA HORA" in h for h in header) else col("MINIMA NA HORA")

    recs = []
    for row in reader:
        if len(row) <= max(i_max, i_min):
            continue
        d = row[i_d].strip().replace("/", "-")
        h = re.sub(r"\D", "", row[i_h])[:4].ljust(4, "0")
        try:
            ts = datetime.strptime(f"{d} {h}", "%Y-%m-%d %H%M")
        except ValueError:
            continue
        # Hour-ending readings: the 03 UTC reading covers 02–03 UTC = 23–00 local.
        local = ts + timedelta(hours=utc_offset_h) - timedelta(minutes=1)
        recs.append((local.date(), _num(row[i_max]), _num(row[i_min])))
    h = pd.DataFrame(recs, columns=["date", "hmax", "hmin"])
    if h.empty:
        return pd.DataFrame(columns=["date", "tmax_c", "tmin_c"])
    g = h.groupby("date").agg(tmax_c=("hmax", "max"), tmin_c=("hmin", "min"),
                              n_max=("hmax", "count"), n_min=("hmin", "count")).reset_index()
    ok = (g["n_max"] >= MIN_HOURS) & (g["n_min"] >= MIN_HOURS)
    g.loc[~ok, ["tmax_c", "tmin_c"]] = None
    g["date"] = pd.to_datetime(g["date"]).dt.strftime("%Y-%m-%d")
    return g[["date", "tmax_c", "tmin_c"]]


def _download(url: str, attempts: int = 4, timeout: int = 600) -> bytes | None:
    """GET a large file whole. INMET's ~100 MB ZIPs sometimes drop mid-stream
    (seen live: IncompleteRead at 34 of 88 MB), so a broken transfer resumes
    with a Range request instead of starting over, and the result must match
    Content-Length before anyone tries to unzip it."""
    buf, total = bytearray(), None
    for attempt in range(1, attempts + 1):
        headers = dict(UA)
        if buf:
            headers["Range"] = f"bytes={len(buf)}-"
        try:
            with requests.get(url, headers=headers, timeout=timeout, stream=True) as r:
                if r.status_code == 200 and buf:
                    buf = bytearray()          # server ignored Range — start over
                elif r.status_code not in (200, 206):
                    print(f"    {url} → HTTP {r.status_code} (attempt {attempt})")
                    if r.status_code in (403, 404, 410):
                        return None
                    continue
                if total is None:
                    cl = r.headers.get("Content-Range", "").rpartition("/")[2] or r.headers.get("Content-Length")
                    total = int(cl) if cl and cl.isdigit() else None
                for chunk in r.iter_content(1 << 20):
                    buf.extend(chunk)
            if total is None or len(buf) >= total:
                return bytes(buf)
        except Exception as e:
            print(f"    download interrupted at {len(buf) >> 20} MB (attempt {attempt}): {e}")
    print(f"    gave up on {url} after {attempts} attempts")
    return None


def _inmet_year(auto_id: str, year: int, current_year: int) -> pd.DataFrame | None:
    """Daily rows for one station-year, from the local extract when it is
    still valid, else by downloading that year's ZIP once."""
    INMET_DIR.mkdir(parents=True, exist_ok=True)
    extract = INMET_DIR / f"{auto_id}_{year}.csv"
    meta_p  = INMET_DIR / f"{auto_id}_{year}.meta.json"
    url = INMET_ZIP.format(year=year)
    meta = json.loads(meta_p.read_text()) if meta_p.exists() else {}

    remote_mod = None
    if year >= current_year - 1:                 # INMET reissues recent years
        try:
            hd = requests.head(url, headers=UA, timeout=60, allow_redirects=True)
            remote_mod = hd.headers.get("Last-Modified") or hd.headers.get("ETag")
        except Exception as e:
            print(f"    INMET HEAD {year} failed: {e}")
    if extract.exists() and (remote_mod is None or remote_mod == meta.get("last_modified")):
        return pd.read_csv(extract)

    data = _download(url)
    if data is None:
        return pd.read_csv(extract) if extract.exists() else None
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = [n for n in z.namelist() if f"_{auto_id}_" in n.upper()]
            if not names:
                print(f"    INMET {year}.zip has no {auto_id} file")
                return None
            text = z.read(names[0]).decode("latin-1")
    except Exception as e:
        print(f"    INMET {year}.zip failed: {e}")
        return pd.read_csv(extract) if extract.exists() else None

    daily = parse_inmet_hourly(text)
    daily.to_csv(extract, index=False)
    meta_p.write_text(json.dumps({"last_modified": remote_mod, "source": url,
                                  "fetched": datetime.now(timezone.utc).isoformat(timespec="seconds")}))
    print(f"    INMET {auto_id} {year}: {daily['tmax_c'].notna().sum()} complete days")
    return daily


def parse_bdmep(text: str) -> pd.DataFrame:
    """A BDMEP daily export of a conventional station → daily °C.
    Finds the header by name; accepts ';' or ',' separators, dd/mm/yyyy or
    ISO dates, decimal commas, and 'null' for missing."""
    lines = [l for l in text.splitlines() if l.strip()]
    hdr_i = next(i for i, l in enumerate(lines)
                 if l.upper().startswith("DATA") and "TEMPERATURA" in l.upper())
    sep = ";" if lines[hdr_i].count(";") >= lines[hdr_i].count(",") else ","
    header = [h.strip().upper() for h in lines[hdr_i].split(sep)]
    i_max = next(i for i, h in enumerate(header) if "TEMPERATURA MAXIMA" in h.replace("Á", "A"))
    i_min = next(i for i, h in enumerate(header) if "TEMPERATURA MINIMA" in h.replace("Í", "I"))
    rows = []
    for l in lines[hdr_i + 1:]:
        p = l.split(sep)
        if len(p) <= max(i_max, i_min):
            continue
        d = p[0].strip()
        for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%Y/%m/%d"):
            try:
                d = datetime.strptime(d, fmt).strftime("%Y-%m-%d")
                break
            except ValueError:
                continue
        else:
            continue
        rows.append((d, _num(p[i_max]), _num(p[i_min])))
    return pd.DataFrame(rows, columns=["date", "tmax_c", "tmin_c"])


def inmet_seed_path(cfg) -> Path | None:
    seed = cfg.get("inmet_seed")
    p = INMET_DIR / f"{seed}.csv" if seed else None
    return p if p and p.exists() else None


def fetch_inmet(cfg, years, current_year=None):
    current_year = current_year or datetime.now(timezone.utc).year
    auto_id, auto_start = cfg["inmet_auto"], cfg["inmet_auto_start"]
    parts = []

    seed = inmet_seed_path(cfg)
    if seed is not None:
        s = parse_bdmep(seed.read_text(encoding="latin-1"))
        s = s[s["date"] < auto_start]               # automatic station wins once it runs
        print(f"    INMET seed {seed.name}: {s['tmax_c'].notna().sum()} days before {auto_start}")
        parts.append(s)

    # Every year since the automatic station started, not just the ones the
    # caller asked for: saved years load from data/bronze/inmet for free, and a
    # year whose download failed earlier is retried instead of staying a hole
    # behind the cache. Callers dedupe on date, so the overlap is harmless.
    first_auto = int(auto_start[:4])
    for y in range(first_auto, max(years) + 1):
        d = _inmet_year(auto_id, y, current_year)
        if d is not None and not d.empty:
            parts.append(d[d["date"] >= auto_start])

    if not parts:
        return None
    # Local days straddle the yearly files (a day starts at 03 UTC), so the
    # next file holds a 3-hour stub of Dec 31. Drop incomplete days first so a
    # stub never replaces the complete day.
    daily = (pd.concat(parts, ignore_index=True)
               .dropna(subset=["tmax_c", "tmin_c"])
               .drop_duplicates(subset="date", keep="last"))
    out = _long(daily)
    return out   # all years: see the loop comment above


def fetch_national(cfg, years):
    src = cfg.get("source")
    if src == "smn":
        return fetch_smn(cfg, years)
    if src == "inmet":
        return fetch_inmet(cfg, years)
    raise ValueError(f"unknown source {src!r}")
