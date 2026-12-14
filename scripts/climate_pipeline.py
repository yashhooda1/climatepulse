"""
ClimatePulse v2 — Bronze → Silver → Gold pipeline
24 stations: Houston (home), Austin, Newark, Delhi, London, Dallas, Denver,
Helsinki, Rome, Brussels, Paris, Amsterdam, Chicago, Los Angeles,
San Francisco, Seattle, New York City, Boston, Miami, Atlanta,
Washington DC, Orlando, Anchorage, and Toronto (stitched across a 2013
station-ID change; see fetch_segmented).

Big fetches (monthly FULL_REFRESH, a new station's first load) use NOAA's
access-services API — one request per station, no CDO quota. The daily
incremental uses CDO; either falls back to the other.

Houston, New York City and Austin also carry a humidity layer (dew point, mean
RH, afternoon RH) from NOAA's access-services API, plus a computed Houston-vs-
New York City block (`home_vs`) contrasting winters and moisture.

Incremental by default: years <= STABLE_THROUGH are read from cache/*.parquet,
only the trailing 2-year window is refetched from NOAA CDO. Set FULL_REFRESH=true
to ignore the cache and refetch 1970–present (runs monthly to pick up revisions).

Writes public_data_climate_gold.json at repo root.
"""

import os, io, sys, json, time, requests, numpy as np, pandas as pd
from pathlib import Path
from datetime import datetime, timezone

sys.path.insert(0, str(Path(__file__).resolve().parent))
from national_sources import fetch_national, inmet_seed_path  # noqa: E402

NOAA_TOKEN = os.environ.get("NOAA_TOKEN", "")
START_YEAR = 1970
END_YEAR   = datetime.now(timezone.utc).year

ROOT       = Path(__file__).parent.parent
OUT_PATH   = ROOT / "public_data_climate_gold.json"
CACHE_DIR  = ROOT / "cache"

FULL_REFRESH   = os.environ.get("FULL_REFRESH", "").lower() == "true"
STABLE_THROUGH = END_YEAR - 2          # cached; anything after is refetched every run
MAX_LAG_DAYS   = 75                    # international: covers normal EU exchange latency
MAX_LAG_US     = 14                    # U.S. ASOS sites update within days — anything more is a fault
KNOWN_STALE = {"FCO", "DEL", "ATH"} # dead upstream since Aug 2025 — shrink as fixed
MIN_DAYS_PER_MONTH = 12   # a monthly mean needs ~40% of the month to be stable

# ── NOAA quota guard ─────────────────────────────────────────────────────────
# CDO allows 1,000 requests/day. A per-second 429 clears in seconds; a daily-cap
# 429 does not clear at all. We back off 5s → 20s → 60s; if it's still 429 the
# cap is gone, and we stop fetching for the rest of the run instead of
# silently caching partial years.
QUOTA_BACKOFF_S = (5, 20, 60)
QUOTA_EXHAUSTED = False
NOAA_CALLS      = 0

class QuotaExhausted(Exception):
    pass

# ── NOAA outage breaker ──────────────────────────────────────────────────────
# On 2026-12-14 (NCEI cloud migration) every NOAA endpoint — CDO, access-
# services, GSOD — answered 503 for the whole run. Each city then fell back to
# its cache (≤ STABLE_THROUGH), read as "ends 2024-12-31", and the regression
# guard reported 29 separate regressions for what was one upstream outage.
# After NOAA_DOWN_AFTER server errors in a row, stop calling NOAA for the rest
# of the run, carry last run's gold forward for NOAA cities, and report the
# outage once. Any successful NOAA response resets the streak.
NOAA_DOWN_AFTER = 8
NOAA_5XX_STREAK = 0
NOAA_5XX_TOTAL  = 0
NOAA_DOWN       = False

def noaa_get(url, **kw):
    """requests.get for NOAA endpoints; feeds the outage breaker."""
    global NOAA_5XX_STREAK, NOAA_5XX_TOTAL, NOAA_DOWN
    r = requests.get(url, **kw)
    if r.status_code >= 500:
        NOAA_5XX_STREAK += 1
        NOAA_5XX_TOTAL  += 1
        if NOAA_5XX_STREAK >= NOAA_DOWN_AFTER and not NOAA_DOWN:
            NOAA_DOWN = True
            print(f"  ✗ NOAA/NCEI: {NOAA_5XX_STREAK} server errors in a row "
                  f"(last HTTP {r.status_code}) — treating NOAA as down for this run")
    elif r.status_code == 200:
        NOAA_5XX_STREAK = 0
    return r

# Home station: drives the dashboard's KPI strip, default comparison and the
# home_vs block. New York City is the reference: the two largest U.S. cities,
# Gulf Coast vs Northeast. Austin stays in the set as an ordinary station.
HOME_STATION = "IAH"
HOME_REF     = "NYC"

# Humidity (ADPT/RHAV/RHMN) comes from NOAA's access-services API, not CDO:
# no token, no 1,000/day quota, and one request covers the whole window. GHCN-D
# only carries these elements for U.S. first-order sites from the late 2000s,
# so asking for earlier years just returns blanks.
HUMIDITY_URL   = "https://www.ncei.noaa.gov/access/services/data/v1"
HUMIDITY_START = 2000
HUMIDITY_COLS  = ["adpt", "rhav", "rhmn"]

STATIONS = {
    "AUS": {
        "id":       "USW00013958",     # Camp Mabry — Austin's official record
        "name":     "Austin, TX",
        "metric":   False,
        "color":    "#f97316",
        "humidity": True,
    },
    "IAH": {
        "id":       "USW00012960",
        "name":     "Houston, TX",
        "metric":   False,
        "color":    "#f87171",
        "humidity": True,
    },
    "EWR": {
        "id":       "USW00014734",
        "name":     "Newark, NJ",
        "metric":   False,
        "color":    "#60a5fa",
    },
    "DAL": {
        "id":       "USW00013960",
        "name":     "Dallas, TX",
        "metric":   False,
        "color":    "#facc15",
    },
    "DEN": {
        "id":       "USW00003017",     # Denver Intl — GHCN-D record starts 1996
        "name":     "Denver, CO",
        "metric":   False,
        "color":    "#4ade80",
    },
    "LAX": {
        "id":       "USW00023174",
        "name":     "Los Angeles, CA",
        "metric":   False,
        "color":    "#f472b6",
    },
    "HEL": {
        "id":       "FI000000304",
        "name":     "Helsinki, Finland",
        "metric":   True,
        "color":    "#22d3ee",
    },
    "ORD": {
        "id":       "USW00094846",
        "name":     "Chicago, IL",
        "metric":   False,
        "color":    "#2dd4bf",
    },
    "LHR": {
        "id":       "UKE00105900",
        "name":     "London, UK",
        "metric":   True,
        "color":    "#c084fc",
    },
    "AMS": {
        "id":       "NLE00152485",     # Schiphol
        "name":     "Amsterdam, NL",
        "metric":   True,
        "color":    "#a3e635",
    },
    "CDG": {
        "id":       "FRM00007149",     # Orly
        "name":     "Paris, France",
        "metric":   True,
        "color":    "#818cf8",
    },
    "BRU": {
        "id":       "BE000006447",     # Uccle (Royal Observatory)
        "name":     "Brussels, Belgium",
        "metric":   True,
        "color":    "#e879f9",
    },
    "FCO": {
        "id":       "IT000016239",     # Roma Ciampino
        "name":     "Rome, Italy",
        "metric":   True,
        "color":    "#fb7185",
    },
    "DEL": {
        "id":       "IN022021900",
        "name":     "Delhi, India",
        "metric":   True,
        "color":    "#fb923c",
    },
    "SFO": {
        "id":       "USW00023234",     # San Francisco Intl
        "name":     "San Francisco, CA",
        "metric":   False,
        "color":    "#38bdf8",
    },
    "SEA": {
        "id":       "USW00024233",     # Seattle-Tacoma Intl
        "name":     "Seattle, WA",
        "metric":   False,
        "color":    "#94a3b8",
    },
    "NYC": {
        "id":       "USW00094728",     # Central Park — official NYC record
        "name":     "New York City, NY",
        "metric":   False,
        "color":    "#fde68a",
        "humidity": True,              # reference station for home_vs
    },
    "BOS": {
        "id":       "USW00014739",     # Boston Logan
        "name":     "Boston, MA",
        "metric":   False,
        "color":    "#c4b5fd",
    },
    "MIA": {
        "id":       "USW00012839",     # Miami Intl
        "name":     "Miami, FL",
        "metric":   False,
        "color":    "#f9a8d4",
    },
    "ATL": {
        "id":       "USW00013874",     # Hartsfield-Jackson
        "name":     "Atlanta, GA",
        "metric":   False,
        "color":    "#bef264",
    },
    "DCA": {
        "id":       "USW00013743",     # Reagan National — official DC record
        "name":     "Washington, DC",
        "metric":   False,
        "color":    "#e2e8f0",
    },
    "MCO": {
        "id":       "USW00012815",     # Orlando Intl
        "name":     "Orlando, FL",
        "metric":   False,
        "color":    "#fdba74",
    },
    "ANC": {
        "id":       "USW00026451",     # Ted Stevens Anchorage Intl
        "name":     "Anchorage, AK",
        "metric":   False,
        "color":    "#7dd3fc",
    },
    "YYZ": {
        # Toronto Pearson, one site under two IDs: Environment Canada re-IDed
        # it on 2013-06-13. "id" is the live segment (cache key, roster).
        "id":       "CAN06158731",
        "segments": [("CAN06158733", None, "2013-06-12"),
                     ("CAN06158731", "2013-06-13", None)],
        "name":     "Toronto, Canada",
        "metric":   True,
        "color":    "#fca5a5",
    },
    "MCI": {
        # Kansas City's official threaded record: the Downtown Airport until
        # NWS moved to Kansas City Intl in Oct 1972. Both IDs verified against
        # NCEI (TMAX/TMIN): 13988 ends 1972-10-31, 03947 starts 1972-10-01.
        # "id" is the live segment (cache key, roster).
        "id":       "USW00003947",
        "segments": [("USW00013988", None, "1972-10-31"),
                     ("USW00003947", "1972-11-01", None)],
        "name":     "Kansas City, MO",
        "metric":   False,
        "color":    "#34d399",
    },
    "FRA": {
        # Frankfurt Airport (GHCN name "RHEIN MAIN", WMO 10637). Verified
        # against NCEI: TMAX/TMIN 1934 → present, full years spot-checked.
        # Like the other European feeds it lags ~40 days.
        "id":       "GMW00035032",
        "name":     "Frankfurt, Germany",
        "metric":   True,
        "color":    "#a78bfa",
    },
    # Verified against NCEI's catalog and sampled years (Dec 2026).
    "ATH": {
        # Hellinikon — the only Athens-area GHCN-D station with TMAX/TMIN.
        # Full years historically, but its feed is on the same NCEI relay
        # that died in Aug 2025 (Rome, Delhi), hence KNOWN_STALE.
        "id":       "GR000016716",
        "name":     "Athens, Greece",
        "metric":   True,
        "color":    "#93c5fd",
    },
    "MAD": {
        "id":       "SP000003195",     # Madrid Retiro — city-centre record since 1920
        "name":     "Madrid, Spain",
        "metric":   True,
        "color":    "#f59e0b",
    },
    "LIS": {
        # GHCN-D's copy of Geofísica is nearly empty 2020–2025 (73/78/157/0/0/2
        # days). The same station's Global Summary of the Day fills 2020–2022.
        # Same site only — the airport (08536) was considered and rejected.
        "gsod_fill": "08535099999",
        "cache_id":  "PO000008535+GSOD08535099999",   # forces one rebuild with the fill
        "id":       "PO000008535",     # Lisboa Geofísica — record since 1900
        "name":     "Lisbon, Portugal",
        "metric":   True,
        "color":    "#5eead4",
    },
    # Not in GHCN-D usably (Dec 2026 check) — national-service sources, see
    # national_sources.py. "optional": a source outage skips the city for that
    # run (warning) instead of aborting all of them.
    "MEX": {
        "id":          "SMN-9048",
        "source":      "smn",
        "smn_id":      "9048",
        "smn_state":   "df",
        "name":        "Mexico City, Mexico",
        "metric":      True,
        "color":       "#fb923c",
        "country":     "Mexico",
        "optional":    True,
        "max_lag_days": 300,       # SMN reissues its daily files every few months
        "catalog_url": "https://smn.conagua.gob.mx/tools/RESOURCES/Normales_Climatologicas/catalogo/cat_df.html",
    },
    "SAO": {
        "id":               "INMET-A701",   # becomes INMET-83781+A701 with the seed
        "source":           "inmet",
        "inmet_auto":       "A701",
        "inmet_auto_start": "2006-07-01",
        "inmet_seed":       "83781",
        "name":             "São Paulo, Brazil",
        "metric":           True,
        "color":            "#facc15",
        "country":          "Brazil",
        "optional":         True,
        "catalog_url":      "https://portal.inmet.gov.br/dadoshistoricos",
    },
}

# The cache key changes when the BDMEP history seed is added, so the cache
# rebuilds with the pre-2006 years instead of keeping the automatic-only run.
if inmet_seed_path(STATIONS["SAO"]):
    STATIONS["SAO"]["id"] = "INMET-83781+A701"

DAILY_COLS = ["date", "year", "month", "tmax", "tmin", "tmean"]

GHCN_COUNTRY = {
    "US": "United States", "UK": "United Kingdom", "NL": "Netherlands",
    "BE": "Belgium",       "FR": "France",         "IT": "Italy",
    "FI": "Finland",       "IN": "India",          "CA": "Canada",
    "GM": "Germany",       "GR": "Greece",         "SP": "Spain",
    "PO": "Portugal",
}
 
# Curated, human-readable context. Kept short: the UI shows this under the row.
STATION_NOTES = {
    "IAH": "Home station. Bush Intercontinental — Houston's Gulf Coast record.",
    "AUS": "Camp Mabry — Austin's official climate record since 1897.",
    "DEN": "GHCN-D record begins 1996 — 29 complete years vs 56 elsewhere.",
    "BRU": "Uccle: record since 1833, but 19 years rejected — trend fits 38 of 56.",
    "HEL": "Kaisaniemi, 60°N — the high-latitude amplification case.",
    "FCO": "Ciampino: last complete year 2011, feed dead since Aug 2025.",
    "DEL": "0.79 coverage, 12 years rejected; NCEI relay dead since Aug 2025.",
    "LHR": "Swapped to UKE00105900 after the Heathrow feed thinned out.",
    "NYC": "Reference station. Central Park — New York City's official record station.",
    "SFO": "San Francisco Intl — bayside airport, not downtown.",
    "DCA": "Reagan National — Washington DC's official record station.",
    "YYZ": "Toronto Pearson — stitched across Environment Canada's 2013 ID change (CAN06158733 → CAN06158731); the pre-2013 ID alone gives an even steeper trend, so the seam isn't driving it.",
    "MCI": "Kansas City Intl since Nov 1972, Downtown Airport before — the NWS threaded record, stitched like Toronto.",
    "FRA": "Frankfurt Airport (Rhein-Main) — Germany's main hub, inland in the Rhine-Main basin; the record runs unbroken from 1934.",
    "ATH": "Hellinikon, on the Saronic coast. Full record to 2024; NCEI relay dead since Aug 2025, like Rome and Delhi.",
    "MAD": "Retiro Park — central Madrid at 667 m; the Meseta's hot, dry summers and cold nights.",
    "LIS": "Lisboa Geofísica — record since 1900. GHCN-D's copy is nearly empty 2020–2025, so 2020–2022 are filled from the same station's NOAA daily summaries (GSOD); 2023–2024 have no Geofísica data anywhere at NOAA.",
    "MEX": "Tacubaya Observatory (SMN 9048), Mexico City's record since 1877, at 2,309 m. From SMN's daily files, which lag by months; not in NOAA's GHCN-D.",
    "SAO": "Mirante de Santana: INMET automatic station A701 since 2006 (hourly, aggregated to daily). 1970–2005 needs the one-time BDMEP seed for conventional station 83781 at the same site.",
    "MCO": "Orlando Intl — NOAA has no complete years 1971–1974, so the trend fits 52 of 56.",
}
 
CATALOG_URL = ("https://www.ncei.noaa.gov/access/search/data-search/"
               "daily-summaries?stations={sid}")
 
 
def build_station_roster(result):
    """UI-ready per-station status list. Call AFTER the freshness audit, so
    last_data_date / lag_days / stale are already populated on each block."""
    roster = []
    for code, cfg in STATIONS.items():
        blk = result.get(code)
        if not blk or not blk.get("yearly"):
            continue
 
        yrs = blk["yearly"]
        cov = [y["coverage"] for y in yrs if y.get("coverage") is not None]
 
        # Three states, not a boolean. "stale" is an alert; "known_stale" is a
        # documented dead upstream we've already triaged — the UI should not
        # flag it red every run, but it must not read as healthy either.
        if blk.get("stale"):
            status = "known_stale" if code in KNOWN_STALE else "stale"
        else:
            status = "active"
 
        sid = blk["station"]
        roster.append({
            "code":            code,
            "home":            code == HOME_STATION,
            "ghcn_id":         sid,
            "name":            blk["name"],
            "country":         cfg.get("country") or GHCN_COUNTRY.get(sid[:2], sid[:2]),
            "color":           blk["color"],
            "status":          status,
            "active":          status == "active",
            "last_data_date":  blk["last_data_date"],
            "lag_days":        blk["lag_days"],
            "record_start":    yrs[0]["year"],
            "record_end":      yrs[-1]["year"],
            "record_current":  yrs[-1]["year"] >= END_YEAR - 1,
            "complete_years":  blk["n_years"],
            "rejected_years":  len(blk.get("rejected_years") or []),
            "mean_coverage":   round(sum(cov) / len(cov), 3) if cov else None,
            "slope_annual":    blk["slope_annual"],
            "trend_reliable":  blk.get("trend_reliable", False),
            "note":            STATION_NOTES.get(code),
            "catalog_url":     cfg.get("catalog_url") or CATALOG_URL.format(sid=sid),
            "source":          cfg.get("source", "ghcnd"),
        })
 
    # Healthy first, then by how far behind they are — the list doubles as a
    # triage queue.
    roster.sort(key=lambda r: (r["status"] != "active", r["lag_days"]))
    return roster
 
 
def summarize_roster(roster):
    counts = {"active": 0, "stale": 0, "known_stale": 0}
    for r in roster:
        counts[r["status"]] += 1
    return {
        "total":           len(roster),
        **counts,
        "countries":       len({r["country"] for r in roster}),
        "record_start":    min(r["record_start"] for r in roster),
        "record_end":      max(r["record_end"] for r in roster),
        "station_years":   sum(r["complete_years"] for r in roster),
        "max_lag_days":    max(r["lag_days"] for r in roster),
        "freshest":        min(roster, key=lambda r: r["lag_days"])["code"],
        "lag_threshold":   MAX_LAG_DAYS,
    }


# ── Cache ────────────────────────────────────────────────────────────────────
def load_cache(code, station_id):
    """Return cached daily rows for years <= STABLE_THROUGH, or None.
    Invalidates the cache if it was built from a different station ID."""
    p = CACHE_DIR / f"{code}.parquet"
    if FULL_REFRESH or not p.exists():
        return None
    try:
        df = pd.read_parquet(p)
        cached_id = df["station_id"].iloc[0] if "station_id" in df.columns else None
        if cached_id != station_id:
            print(f"  cache built from {cached_id!r}, config says {station_id!r} "
                  f"— discarding and refetching")
            return None
        df["date"] = pd.to_datetime(df["date"])
        df = df[df["year"] <= STABLE_THROUGH]
        return df if not df.empty else None
    except Exception as e:
        print(f"  cache unreadable for {code}: {e} — full refetch")
        return None


def save_cache(code, daily, station_id):
    """Persist only the stable (immutable) portion of the series."""
    CACHE_DIR.mkdir(exist_ok=True)
    stable = daily[daily["year"] <= STABLE_THROUGH].sort_values("date").copy()
    if stable.empty:
        return
    stable["station_id"] = station_id
    stable[DAILY_COLS + ["station_id"]].to_parquet(CACHE_DIR / f"{code}.parquet",
                                                    index=False)

## Bronze layer
def fetch_year(station_id, year):
    global NOAA_CALLS
    url     = "https://www.ncei.noaa.gov/cdo-web/api/v2/data"
    headers = {"token": NOAA_TOKEN}
    rows, offset = [], 1
    rate_limited = 0

    while True:
        params = {
            "datasetid":  "GHCND",
            "stationid":  f"GHCND:{station_id}",
            "datatypeid": "TMAX,TMIN",
            "startdate":  f"{year}-01-01",
            "enddate":    f"{year}-12-31",
            "limit":      1000,
            "offset":     offset,
            "units":      "standard",   # CDO returns °F for all stations
        }

        page = None
        for attempt in range(3):
            try:
                NOAA_CALLS += 1
                r = noaa_get(url, params=params, headers=headers, timeout=30)
                if r.status_code == 429:
                    if rate_limited >= len(QUOTA_BACKOFF_S):
                        raise QuotaExhausted(f"{station_id} {year}: still 429 after "
                                             f"{sum(QUOTA_BACKOFF_S)}s backoff — daily cap likely hit")
                    wait = QUOTA_BACKOFF_S[rate_limited]
                    rate_limited += 1
                    print(f"    NOAA 429 — backing off {wait}s ({rate_limited}/{len(QUOTA_BACKOFF_S)})")
                    time.sleep(wait)
                    continue
                if r.status_code != 200:
                    print(f"    NOAA {r.status_code} for {year}")
                    return rows
                page = r.json().get("results", [])
                break
            except QuotaExhausted:
                raise
            except Exception as e:
                print(f"    Retry {attempt + 1} for {year}: {e}")
                time.sleep(2)

        # Bounded: 3 failed attempts ends the year instead of looping forever.
        if page is None:
            print(f"    Giving up on {year} after 3 attempts")
            return rows

        rows.extend(page)
        if len(page) < 1000:
            return rows
        offset += 1000
        time.sleep(0.25)


def fetch_bulk(station_cfg, years):
    """Whole year range in ONE request from NOAA's access-services API — the
    same GHCN-Daily data, but no token and no CDO 1,000/day quota. Used for
    big fetches (monthly full rebuild, a new station's first load), which at
    21 stations would otherwise need ~1,200 CDO calls. Returns rows in CDO's
    shape (date, datatype, value) so process() is unchanged, or None so the
    caller can fall back to CDO."""
    params = {
        "dataset":   "daily-summaries",
        "stations":  station_cfg["id"],
        "startDate": f"{min(years)}-01-01",
        "endDate":   f"{max(years)}-12-31",
        "dataTypes": "TMAX,TMIN",
        "format":    "csv",
        "units":     "standard",       # °F, same as CDO units=standard
    }
    for attempt in range(3):
        if NOAA_DOWN:
            return None
        try:
            r = noaa_get(HUMIDITY_URL, params=params, timeout=180)
            if r.status_code != 200:
                print(f"    bulk HTTP {r.status_code} (attempt {attempt + 1})")
                if NOAA_DOWN:
                    return None
                time.sleep(5 * (attempt + 1))
                continue
            df = pd.read_csv(io.StringIO(r.text))
            df.columns = [c.strip().lower() for c in df.columns]
            if df.empty or "date" not in df.columns:
                return None
            cols = [c for c in ("tmax", "tmin") if c in df.columns]
            long = df.melt(id_vars="date", value_vars=cols,
                           var_name="datatype", value_name="value").dropna(subset=["value"])
            long["datatype"] = long["datatype"].str.upper()
            print(f"    bulk: {len(long)} records {min(years)}–{max(years)} in 1 request")
            return long if not long.empty else None
        except Exception as e:
            print(f"    bulk fetch failed (attempt {attempt + 1}): {e}")
            time.sleep(5 * (attempt + 1))
    return None


BULK_MIN_YEARS = 3   # fetches longer than this go through fetch_bulk first


def fetch_gsod(gsod_id, years):
    """NOAA Global Summary of the Day for one station, in the long TMAX/TMIN
    shape. GSOD is built from transmitted synoptic reports, a different path
    from GHCN-D, so it can hold days GHCN-D lost. Values are already °F;
    9999.9 means missing. None on any failure — a fill is best-effort."""
    params = {
        "dataset":   "global-summary-of-the-day",
        "stations":  gsod_id,
        "startDate": f"{min(years)}-01-01",
        "endDate":   f"{max(years)}-12-31",
        "dataTypes": "MAX,MIN",
        "format":    "csv",
    }
    if NOAA_DOWN:
        print(f"    GSOD {gsod_id}: NOAA down this run — skipped")
        return None
    try:
        r = noaa_get(HUMIDITY_URL, params=params, timeout=180)
        if r.status_code != 200:
            print(f"    GSOD {gsod_id} HTTP {r.status_code}")
            return None
        df = pd.read_csv(io.StringIO(r.text))
        df.columns = [c.strip().lower() for c in df.columns]
        if df.empty or "date" not in df.columns:
            return None
        for c in ("max", "min"):
            df[c] = pd.to_numeric(df[c], errors="coerce")
            df.loc[df[c] >= 9999, c] = None
        df = df.dropna(subset=["max", "min"])
        return pd.concat([
            pd.DataFrame({"date": df["date"], "datatype": "TMAX", "value": df["max"]}),
            pd.DataFrame({"date": df["date"], "datatype": "TMIN", "value": df["min"]}),
        ], ignore_index=True)
    except Exception as e:
        print(f"    GSOD {gsod_id} failed: {e}")
        return None


def merge_fill(base, fill):
    """Add `fill` days that `base` doesn't have as a complete TMAX+TMIN pair.
    A day `base` has in full is never touched. A day it has only half of is
    replaced whole by the fill's pair, so process() never mixes sources
    within a day. Both frames are long (date, datatype, value)."""
    if fill is None or fill.empty:
        return base, 0
    def keyed(df):
        df = df[["date", "datatype", "value"]].copy()
        df["date"] = df["date"].astype(str).str[:10]
        return df
    fill = keyed(fill)
    if base is None or base.empty:
        days = fill.groupby("date")["datatype"].nunique()
        return fill, int((days == 2).sum())
    base = keyed(base)
    have = base.groupby("date")["datatype"].nunique()
    complete = set(have[have == 2].index)
    fdays = fill.groupby("date")["datatype"].nunique()
    add = set(fdays[fdays == 2].index) - complete
    out = pd.concat([base[~base["date"].isin(add)], fill[fill["date"].isin(add)]],
                    ignore_index=True)
    return out, len(add)


def fetch_segmented(station_cfg, years):
    """One physical site whose GHCN-D record is split across IDs (Toronto
    Pearson: Environment Canada re-IDed it on 2013-06-13). Each segment is
    (ghcn_id, first_date_or_None, last_date_or_None); rows outside a
    segment's window are dropped so the pieces cannot overlap. A segment
    that returns nothing makes the whole fetch fail — a silently
    half-stitched record would read as real."""
    lo, hi = f"{min(years)}-01-01", f"{max(years)}-12-31"
    parts = []
    for sid, start, end in station_cfg["segments"]:
        s, e = max(lo, start or lo), min(hi, end or hi)
        if s > e:
            continue                      # segment outside the requested years
        part = fetch_bulk({"id": sid}, list(range(int(s[:4]), int(e[:4]) + 1)))
        if part is None:
            print(f"    segment {sid} returned nothing — not stitching a partial record")
            return None
        d = pd.to_datetime(part["date"])
        part = part[(d >= s) & (d <= e)]
        print(f"    segment {sid}: {len(part)} records {s} → {e}")
        parts.append(part)
    return pd.concat(parts, ignore_index=True) if parts else None


def fetch_noaa(station_cfg, years):
    if station_cfg.get("source"):
        # National weather service, not NOAA: no CDO quota, no token.
        return fetch_national(station_cfg, years)
    if NOAA_DOWN:
        print("  NOAA down this run — skipping fetch.")
        return None
    if station_cfg.get("segments"):
        # Bulk-only: CDO's per-year fetch can't know which ID owns which dates.
        return fetch_segmented(station_cfg, years)
    if len(years) > BULK_MIN_YEARS:
        bulk = fetch_bulk(station_cfg, years)
        if bulk is not None:
            return bulk
        print("    bulk unavailable — falling back to CDO year-by-year")

    if not NOAA_TOKEN:
        print("  No NOAA_TOKEN — skipping fetch.")
        return None

    global QUOTA_EXHAUSTED
    if QUOTA_EXHAUSTED:
        print("  NOAA quota exhausted earlier this run — skipping fetch.")
        return None

    all_rows = []
    errs_before = NOAA_5XX_TOTAL
    for year in years:
        if NOAA_DOWN:
            break
        try:
            rows = fetch_year(station_cfg["id"], year)
        except QuotaExhausted as e:
            # Discard this station's partial rows entirely: a half-fetched year
            # must never reach the cache or the gold file.
            print(f"  ✗ {e}")
            QUOTA_EXHAUSTED = True
            return None
        all_rows.extend(rows)
        print(f"    {year}: {len(rows)} records")
        time.sleep(0.5)

    # CDO answered with server errors and gave nothing: try the same years
    # through access-services, a separate NOAA front door (no token, no quota).
    if not all_rows and NOAA_5XX_TOTAL > errs_before and not NOAA_DOWN:
        print("    CDO server errors — trying access-services for the same years")
        return fetch_bulk(station_cfg, years)

    return pd.DataFrame(all_rows) if all_rows else None


# ── Silver: clean, reshape ───────────────────────────────────────────────────
# We request units=standard from NOAA, which returns Fahrenheit for ALL
# stations including international ones. No manual conversion needed — the
# per-station "metric" flag is retained for documentation only.
def process(df):
    df = df.copy()
    df["date"]  = pd.to_datetime(df["date"])
    df["year"]  = df["date"].dt.year
    df["month"] = df["date"].dt.month
    df["value"] = pd.to_numeric(df["value"], errors="coerce")

    cols  = ["date", "year", "month", "value"]
    tmax  = df[df["datatype"] == "TMAX"][cols].rename(columns={"value": "tmax"})
    tmin  = df[df["datatype"] == "TMIN"][cols].rename(columns={"value": "tmin"})
    daily = tmax.merge(tmin, on=["date", "year", "month"], how="inner")
    daily["tmean"] = (daily["tmax"] + daily["tmin"]) / 2

    # Sanity guard: drop physically impossible values (bad NOAA records)
    daily = daily[(daily["tmax"] > -60) & (daily["tmax"] < 140)]
    daily = daily[(daily["tmin"] > -80) & (daily["tmin"] < 120)]
    return daily[DAILY_COLS]


def compute_heat_ytd(daily, latest_year):
    """Heat-days year-to-date for latest_year, paced by day-of-year vs prior years.
    Returns None if the latest year is effectively complete or too sparse."""
    d = daily.copy()
    d["date"] = pd.to_datetime(d["date"])
    d["doy"]  = d["date"].dt.dayofyear

    ld = d[d["year"] == latest_year]
    if ld.empty:
        return None
    cutoff_doy = int(ld["doy"].max())
    # if the latest year is basically complete, there's no "pace" to show
    if cutoff_doy >= 365:
        return None

    so_far = int((ld["tmax"] >= 80).sum())

    prior       = d[(d["year"] < latest_year) & (d["doy"] <= cutoff_doy)]
    same_window = prior[prior["tmax"] >= 80].groupby("year").size()
    full        = (d[d["year"] < latest_year]
                   .assign(hot=lambda x: x["tmax"] >= 80)
                   .groupby("year")["hot"].sum())

    last_year = latest_year - 1
    vs_last = (so_far - int(same_window.loc[last_year])
               if last_year in same_window.index else None)

    ratios = [full.loc[y] / same_window.loc[y]
              for y in same_window.index
              if same_window.loc[y] >= 5 and y in full.index]
    projected = round(so_far * float(np.mean(ratios))) if ratios else None

    return {
        "year":                   latest_year,
        "count_so_far":           so_far,
        "through_doy":            cutoff_doy,
        "last_date":              ld["date"].max().strftime("%Y-%m-%d"),
        "vs_last_year_same_date": vs_last,
        "last_year_same_date":    (int(same_window.loc[last_year])
                                   if last_year in same_window.index else None),
        "projected_full_year":    projected,
        "partial":                True,
    }

# ── Humidity layer (AUS + IAH) ───────────────────────────────────────────────
def fetch_humidity(station_id):
    """Daily dew point / RH since HUMIDITY_START. Returns a DataFrame with
    date + HUMIDITY_COLS, or None. Fails soft: humidity is additive context and
    must never take the temperature pipeline down with it."""
    params = {
        "dataset":   "daily-summaries",
        "stations":  station_id,
        "startDate": f"{HUMIDITY_START}-01-01",
        "endDate":   datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "dataTypes": "ADPT,RHAV,RHMN",
        "format":    "csv",
        "units":     "standard",       # ADPT in °F
    }
    for attempt in range(3):
        if NOAA_DOWN:
            print("    humidity: NOAA down this run — skipped")
            return None
        try:
            r = noaa_get(HUMIDITY_URL, params=params, timeout=90)
            if r.status_code != 200:
                print(f"    humidity HTTP {r.status_code} (attempt {attempt + 1})")
                time.sleep(5 * (attempt + 1))
                continue
            df = pd.read_csv(io.StringIO(r.text))
            df.columns = [c.strip().lower() for c in df.columns]
            if df.empty or "date" not in df.columns:
                return None
            df["date"] = pd.to_datetime(df["date"])
            for c in HUMIDITY_COLS:
                df[c] = pd.to_numeric(df[c], errors="coerce") if c in df.columns else np.nan
            # Physical guards: dew point °F, RH in percent
            df.loc[(df["adpt"] < -40) | (df["adpt"] > 90), "adpt"] = np.nan
            for c in ("rhav", "rhmn"):
                df.loc[(df[c] < 0) | (df[c] > 100), c] = np.nan
            df = df.dropna(subset=HUMIDITY_COLS, how="all")
            return df[["date"] + HUMIDITY_COLS] if not df.empty else None
        except Exception as e:
            print(f"    humidity fetch failed (attempt {attempt + 1}): {e}")
            time.sleep(5 * (attempt + 1))
    return None


def compute_humidity(hum):
    """Gold humidity block: monthly climatology, per-winter (DJF) means and
    seasonal summaries. Months need MIN_DAYS_PER_MONTH valid days to count."""
    h = hum.copy()
    h["year"]  = h["date"].dt.year
    h["month"] = h["date"].dt.month

    def r2(v):
        return None if v is None or pd.isna(v) else round(float(v), 2)

    monthly = []
    for mo in range(1, 13):
        md = h[h["month"] == mo]
        monthly.append({
            "month":     mo,
            "avg_dewpt": r2(md["adpt"].mean()),
            "avg_rh":    r2(md["rhav"].mean()),
            "avg_rhmn":  r2(md["rhmn"].mean()),
            "days":      int(md["adpt"].notna().sum()),
        })

    # Per-winter (DJF): Dec belongs to the following year's season, same as temps
    w = h[h["month"].isin([12, 1, 2])].copy()
    w["winter_year"] = w["year"] + (w["month"] == 12).astype(int)
    per_month = (w.groupby(["winter_year", "month"])["adpt"].count()
                  .unstack(fill_value=0))
    ok = per_month[(per_month >= MIN_DAYS_PER_MONTH).sum(axis=1) == 3].index
    wg = (w[w["winter_year"].isin(ok)].groupby("winter_year")
            .agg(avg_dewpt=("adpt", "mean"), avg_rh=("rhav", "mean"),
                 avg_rhmn=("rhmn", "mean")))
    winters = [{"year": int(y), "avg_dewpt": r2(r.avg_dewpt),
                "avg_rh": r2(r.avg_rh), "avg_rhmn": r2(r.avg_rhmn)}
               for y, r in wg.iterrows()]

    def season(months):
        sd = h[h["month"].isin(months)]
        return {"avg_dewpt": r2(sd["adpt"].mean()), "avg_rh": r2(sd["rhav"].mean()),
                "avg_rhmn": r2(sd["rhmn"].mean())}

    valid = h.dropna(subset=["adpt"])
    return {
        "record_start": valid["date"].min().strftime("%Y-%m-%d") if not valid.empty else None,
        "record_end":   valid["date"].max().strftime("%Y-%m-%d") if not valid.empty else None,
        "n_days":       int(len(valid)),
        "monthly":      monthly,
        "winters":      winters,
        "djf":          season([12, 1, 2]),
        "jja":          season([6, 7, 8]),
        "units":        {"dewpt": "°F", "rh": "%"},
    }


def compare_home(home, ref):
    """Home-vs-reference (Houston-vs-New York City) contrast, computed from the two gold blocks only, so
    every number the dashboard shows traces back to this file. Diffs are
    home minus ref (negative = Houston colder / drier)."""
    def mean(xs):
        xs = [x for x in xs if x is not None]
        return round(float(np.mean(xs)), 2) if xs else None

    def diff(a, b):
        return None if a is None or b is None else round(a - b, 2)

    out = {"home": HOME_STATION, "ref": HOME_REF,
           "home_name": home["name"], "ref_name": ref["name"]}

    # Winters (temperature) — overlapping complete DJF seasons only
    hw = {r["year"]: r for r in home.get("winter") or []}
    rw = {r["year"]: r for r in ref.get("winter") or []}
    yrs = sorted(set(hw) & set(rw))
    if yrs:
        h_tmin = mean([hw[y]["avg_tmin"] for y in yrs])
        r_tmin = mean([rw[y]["avg_tmin"] for y in yrs])
        h_frz  = mean([hw[y].get("freeze_nights") for y in yrs])
        r_frz  = mean([rw[y].get("freeze_nights") for y in yrs])
        recent = yrs[-10:]
        out["winter"] = {
            "window": [yrs[0], yrs[-1]], "n": len(yrs),
            "home_tmin": h_tmin, "ref_tmin": r_tmin, "tmin_diff": diff(h_tmin, r_tmin),
            "home_freeze_nights": h_frz, "ref_freeze_nights": r_frz,
            "freeze_ratio": (round(h_frz / r_frz, 1) if h_frz and r_frz else None),
            "home_freeze_recent": mean([hw[y].get("freeze_nights") for y in recent]),
            "ref_freeze_recent":  mean([rw[y].get("freeze_nights") for y in recent]),
            "recent_window": [recent[0], recent[-1]],
            "home_slope": home.get("slope_winter"), "ref_slope": ref.get("slope_winter"),
        }

    # Daily swing (tmax − tmin) — dry air cools faster at night
    hy = {r["year"]: r for r in home.get("yearly") or []}
    ry = {r["year"]: r for r in ref.get("yearly") or []}
    yy = sorted(set(hy) & set(ry))
    if yy:
        h_rng = mean([hy[y]["avg_tmax"] - hy[y]["avg_tmin"] for y in yy])
        r_rng = mean([ry[y]["avg_tmax"] - ry[y]["avg_tmin"] for y in yy])
        last10 = yy[-10:]
        out["annual"] = {
            "window": [yy[0], yy[-1]], "n": len(yy),
            "home_tmean": mean([hy[y]["avg_tmean"] for y in yy]),
            "ref_tmean":  mean([ry[y]["avg_tmean"] for y in yy]),
            "home_range": h_rng, "ref_range": r_rng, "range_diff": diff(h_rng, r_rng),
            "home_heat_days_recent": mean([hy[y]["count_80f"] for y in last10]),
            "ref_heat_days_recent":  mean([ry[y]["count_80f"] for y in last10]),
            "recent_window": [last10[0], last10[-1]],
        }

    # Humidity — overlapping complete winters, plus summer climatology
    hh, rh = home.get("humidity"), ref.get("humidity")
    if hh and rh:
        hwin = {r["year"]: r for r in hh.get("winters") or []}
        rwin = {r["year"]: r for r in rh.get("winters") or []}
        wy = sorted(set(hwin) & set(rwin))
        hum = {"record_start": max(hh["record_start"] or "", rh["record_start"] or "") or None}
        if wy:
            for k in ("avg_dewpt", "avg_rh", "avg_rhmn"):
                a, b = mean([hwin[y][k] for y in wy]), mean([rwin[y][k] for y in wy])
                hum[f"djf_home_{k[4:]}"], hum[f"djf_ref_{k[4:]}"] = a, b
                hum[f"djf_{k[4:]}_diff"] = diff(a, b)
            hum["djf_window"], hum["djf_n"] = [wy[0], wy[-1]], len(wy)
        for k in ("avg_dewpt", "avg_rh", "avg_rhmn"):
            a, b = hh["jja"][k], rh["jja"][k]
            hum[f"jja_home_{k[4:]}"], hum[f"jja_ref_{k[4:]}"] = a, b
            hum[f"jja_{k[4:]}_diff"] = diff(a, b)
        out["humidity"] = hum

    return out


def monthly_stats(yd):
    """Per-month aggregates for one calendar year."""
    return yd.groupby("month").agg(
        days      = ("tmean", "size"),
        avg_tmean = ("tmean", "mean"),
        avg_tmax  = ("tmax",  "mean"),
        avg_tmin  = ("tmin",  "mean"),
        hot_days  = ("tmax",  lambda s: int((s >= 80).sum())),
    )


def year_is_usable(ms):
    return len(ms) == 12 and bool((ms["days"] >= MIN_DAYS_PER_MONTH).all())


def f_to_c(f):
    return round((float(f) - 32.0) * 5.0 / 9.0, 1)


def compute_annual_lows(daily, current_year=None):
    """Coldest daily minimum (TMIN) observed in each calendar year, in both
    °F and °C, with the date it happened.

    Unlike `yearly`, every year with data is kept, including the in-progress
    year. `complete` says whether the year passed the same 12-month coverage
    guard as `yearly`; a sparse year can have missed its coldest night, so the
    UI should mark it rather than hide it. Ties report the first date and the
    number of days that hit the same low."""
    current_year = END_YEAR if current_year is None else current_year
    out = []
    for y, yd in daily.groupby("year"):
        yd = yd.dropna(subset=["tmin"])
        if yd.empty:
            continue
        lo = float(yd["tmin"].min())
        hits = yd[yd["tmin"] == lo].sort_values("date")
        out.append({
            "year":       int(y),
            "tmin_f":     round(lo, 1),
            "tmin_c":     f_to_c(lo),
            "date":       pd.Timestamp(hits["date"].iloc[0]).strftime("%Y-%m-%d"),
            "tied_days":  int(len(hits)),
            "days":       int(len(yd)),
            "complete":   year_is_usable(monthly_stats(yd)),
            "partial":    int(y) >= current_year,
        })
    return out


def summarize_year_lows(result, year):
    """Top-level `year_lows`: every station's coldest reading in `year`,
    coldest first. Built from the station blocks so it can never disagree
    with them; a station with no data that year is listed under `missing`."""
    rows, missing = [], []
    for code in STATIONS:
        blk = result.get(code) or {}
        hit = next((r for r in blk.get("annual_lows") or [] if r["year"] == year), None)
        if hit is None:
            missing.append(code)
            continue
        rows.append({"code": code, "name": blk.get("name", STATIONS[code]["name"]),
                     "color": blk.get("color"), **hit})
    rows.sort(key=lambda r: r["tmin_f"])
    return {
        "year":     year,
        "partial":  year >= END_YEAR,
        "stations": rows,
        "missing":  missing,
        "coldest":  rows[0]["code"] if rows else None,
        "mildest":  rows[-1]["code"] if rows else None,
        "units":    {"tmin_f": "°F", "tmin_c": "°C"},
    }


# ── Gold: compute stats ──────────────────────────────────────────────────────
def compute_gold(daily, station_cfg):
    years = sorted(daily["year"].unique())

    yearly, rejected = [], []
    for y in years:
        yd = daily[daily["year"] == y]
        ms = monthly_stats(yd)
        if not year_is_usable(ms):
            rejected.append(int(y))
            continue
        days = int(ms["days"].sum())
        yearly.append({
            "year":      int(y),
            # Equal weight per month, NOT per day. A year that under-samples
            # winter no longer reads as warmer than one that doesn't — this is
            # the fix for the inflated BRU/FCO slopes.
            "avg_tmean": round(float(ms["avg_tmean"].mean()), 2),
            "avg_tmax":  round(float(ms["avg_tmax"].mean()),  2),
            "avg_tmin":  round(float(ms["avg_tmin"].mean()),  2),
            "count_80f": int(ms["hot_days"].sum()),
            "days":      days,
            "coverage":  round(days / 365.25, 3),
        })
    if rejected:
        print(f"  dropped {len(rejected)} low-coverage yrs: {rejected}")

    ydf = pd.DataFrame(yearly)
    if ydf.empty:
        raise ValueError(
            f"{station_cfg['name']}: no complete calendar years — cannot fit a trend"
        )

    MONTH_NAMES = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
                   "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    ytd = None
    all_years = sorted(int(y) for y in daily["year"].unique())
    heat_ytd = compute_heat_ytd(daily, all_years[-1]) if all_years else None
    if all_years:
        latest = all_years[-1]
        ld = daily[daily["year"] == latest]
        # incomplete = missing a month (in-progress year OR a stale feed like Rome)
        if ld["month"].nunique() < 12 and len(ld) >= 30:
            through = int(ld["month"].max())
            ytd = {
                "year":          latest,
                "avg_tmean":     round(float(ld["tmean"].mean()), 2),
                "count_80f":     int((ld["tmax"] >= 80).sum()),
                "days":          int(len(ld)),
                "through_month": through,
                "through_label": MONTH_NAMES[through - 1],
                "last_date":     ld["date"].max().strftime("%Y-%m-%d"),
                "partial":       True,
            }

    x  = np.array(ydf["year"], dtype=float)
    y  = np.array(ydf["avg_tmean"], dtype=float)
    xc = x - x.mean()

    if len(x) >= 4:
        coef, cov = np.polyfit(xc, y, 1, cov=True)
        m, se = float(coef[0]), float(np.sqrt(cov[0, 0]))
    else:
        m, se = float(np.polyfit(xc, y, 1)[0]), float("nan")

    ydf["trend"]      = np.round(m * xc + y.mean(), 2)
    slope_annual      = round(m * 10, 3)
    slope_annual_se   = None if np.isnan(se) else round(se * 10, 3)
    slope_annual_ci95 = (None if np.isnan(se)
                         else [round((m - 1.96 * se) * 10, 3),
                               round((m + 1.96 * se) * 10, 3)])

    MIN_TREND_YEARS = 25
    trend_reliable = len(ydf) >= MIN_TREND_YEARS

    w = daily[daily["month"].isin([12, 1, 2])].copy()
    # Dec belongs to the FOLLOWING year's DJF season
    w["winter_year"] = w["year"] + (w["month"] == 12).astype(int)
    wg = (w.groupby("winter_year")
            .agg(months=("month", "nunique"),
                 days=("tmin", "size"),
                 avg_tmin=("tmin", "mean"),
                 # Freeze nights — the sharpest Austin/Houston winter contrast
                 freeze_nights=("tmin", lambda s: int((s <= 32).sum()))))
    wg = wg[(wg["months"] == 3) & (wg["days"] >= 3 * MIN_DAYS_PER_MONTH)]

    if len(wg) > 1:
        wyr = (wg.reset_index()
                 .rename(columns={"winter_year": "year"})
                 [["year", "avg_tmin", "freeze_nights"]])
        wx, wy       = np.array(wyr["year"], dtype=float), np.array(wyr["avg_tmin"])
        wm, _        = np.polyfit(wx - wx.mean(), wy, 1)
        wyr["trend"] = np.round(wm * (wx - wx.mean()) + wy.mean(), 2)
        slope_winter = round(float(wm) * 10, 3)
    else:
        wyr, slope_winter = pd.DataFrame(columns=["year", "avg_tmin", "freeze_nights", "trend"]), 0.0

    good_years = set(ydf["year"])
    febmar = daily[daily["month"].isin([2, 3]) & daily["year"].isin(good_years)]
    fm_yr  = (febmar.assign(hot=febmar["tmax"] >= 80)
                    .groupby("year")["hot"].sum().reset_index())
    fm_yr.columns = ["year", "count_80f"]
    slope_80f = 0.0
    if len(fm_yr) > 1:
        fx, fy      = np.array(fm_yr["year"]), np.array(fm_yr["count_80f"], dtype=float)
        fm_slope, _ = np.polyfit(fx - fx.mean(), fy, 1)
        slope_80f   = round(float(fm_slope) * 10, 3)

    monthly = []
    for mo in range(1, 13):
        md = daily[daily["month"] == mo]
        monthly.append({
            "month":     mo,
            "avg_tmax":  round(float(md["tmax"].mean()),  2),
            "avg_tmin":  round(float(md["tmin"].mean()),  2),
            "avg_tmean": round(float(md["tmean"].mean()), 2),
            "avg_range": round(float((md["tmax"] - md["tmin"]).mean()), 2),
        })

    return {
        "station":          station_cfg["id"],
        "name":             station_cfg["name"],
        "color":            station_cfg["color"],
        "slope_annual":     slope_annual,
        "slope_annual_se":   slope_annual_se,
        "slope_annual_ci95": slope_annual_ci95,
        "trend_reliable": trend_reliable,
        "n_years":           int(len(ydf)),
        "rejected_years":    rejected,
        "slope_winter":     slope_winter,
        "slope_80f_febmar": slope_80f,
        "yearly":           ydf.to_dict(orient="records"),
        "ytd":              ytd,
        "heat_ytd":         heat_ytd,
        "monthly":          monthly,
        "winter":           wyr.to_dict(orient="records"),
        "annual_lows":      compute_annual_lows(daily),
    }


# ── Main ─────────────────────────────────────────────────────────────────────
def main():
    mode = "FULL REFRESH" if FULL_REFRESH else f"incremental (cache ≤{STABLE_THROUGH})"
    print(f"ClimatePulse — {mode}, target year {END_YEAR}")

    existing = None
    if OUT_PATH.exists():
        try:
            existing = json.loads(OUT_PATH.read_text())
            print(f"Loaded existing gold ({OUT_PATH})")
        except Exception as e:
            print(f"Could not load existing: {e}")

    result = {}
    for code, cfg in STATIONS.items():
        print(f"\n── {code} — {cfg['name']} ──")
        cache_id = cfg.get("cache_id", cfg["id"])
        cached = load_cache(code, cache_id)
        if cached is not None:
            cached = cached[DAILY_COLS]          # drop station_id before concat
            cached_max = int(cached["year"].max())
            years = list(range(cached_max + 1, END_YEAR + 1))
            print(f"  cache: {len(cached)} rows through {cached_max} — fetching {years}")
        else:
            years = list(range(START_YEAR, END_YEAR + 1))
            print(f"  cache miss — full fetch {START_YEAR}–{END_YEAR}")

        df_raw = fetch_noaa(cfg, years)
        if cfg.get("gsod_fill"):
            df_raw, n_fill = merge_fill(df_raw, fetch_gsod(cfg["gsod_fill"], years))
            print(f"    GSOD {cfg['gsod_fill']}: filled {n_fill} days GHCN-D was missing")

        # Quota hit: keep last run's gold block for this station untouched.
        # Nothing is cached, so the next run with quota refetches cleanly.
        # A station the bulk API served is unaffected by the CDO quota.
        if QUOTA_EXHAUSTED and df_raw is None:
            if existing and code in existing:
                print(f"  Quota exhausted — carrying forward existing gold block for {code}")
                result[code] = dict(existing[code], quota_truncated=True)
            else:
                print(f"  Quota exhausted and no existing block for {code} — skipping")
            continue

        # NOAA down: same as the quota case — last run's block stays as it was,
        # the cache is not rewritten, and the next healthy run catches up.
        if NOAA_DOWN and df_raw is None and not cfg.get("source") \
                and existing and existing.get(code, {}).get("yearly"):
            print(f"  NOAA down — carrying forward existing gold block for {code}")
            result[code] = dict(existing[code], noaa_down=True)
            continue

        fresh  = (process(df_raw)
                  if df_raw is not None and not df_raw.empty else None)

        if cached is not None and fresh is not None:
            daily = pd.concat([cached, fresh], ignore_index=True)
        elif cached is not None:
            print("  no new rows — cache only (feed may be dead)")
            daily = cached
        elif fresh is not None:
            daily = fresh
        else:
            if existing and code in existing:
                print(f"  Keeping existing gold block for {code}")
                result[code] = existing[code]
            else:
                print(f"  No data for {code} — skipping")
            continue

        # Refetched rows win over cached ones, so NOAA revisions inside the
        # trailing window are applied correctly.
        daily = (daily.drop_duplicates(subset="date", keep="last")
                      .sort_values("date")
                      .reset_index(drop=True))

        try:
            result[code] = compute_gold(daily, cfg)
        except ValueError as e:
            print(f"  {e}")
            if existing and code in existing:
                print(f"  Keeping existing gold block for {code}")
                result[code] = existing[code]
            save_cache(code, daily, cache_id)
            continue
        save_cache(code, daily, cache_id)
        yrs = sorted(daily["year"].unique())
        print(f"  {code}: {len(daily)} rows, {yrs[0]}–{yrs[-1]}")

    # ── Humidity layer — separate API, fails soft per station ────────────────
    for code, cfg in STATIONS.items():
        if not cfg.get("humidity") or code not in result:
            continue
        print(f"\n── {code} humidity ──")
        hum = fetch_humidity(cfg["id"])
        if hum is not None:
            result[code]["humidity"] = compute_humidity(hum)
            hb = result[code]["humidity"]
            print(f"  {hb['n_days']} days, {hb['record_start']} → {hb['record_end']}, "
                  f"{len(hb['winters'])} complete winters")
        else:
            prev = ((existing or {}).get(code) or {}).get("humidity")
            result[code]["humidity"] = prev
            print("  no humidity this run — "
                  + ("carrying forward previous block" if prev else "none available"))

    if not result:
        sys.exit("Nothing computed — aborting.")

    # A national-source city that couldn't be fetched (and has no previous
    # block) is left out of this run rather than aborting the other cities.
    skipped = [c for c in STATIONS if c not in result and STATIONS[c].get("optional")]
    for c in skipped:
        print(f"::warning title=Source unavailable::{c} ({STATIONS[c]['name']}) skipped this run")
        STATIONS.pop(c)
    result["skipped_stations"] = skipped

    for code in STATIONS:
        if code not in result:
            sys.exit(f"Missing {code} — aborting.")
        if not result[code].get("yearly"):
            sys.exit(f"Empty yearly for {code} — aborting.")

    # ── Freshness audit ──────────────────────────────────────────────────────
    today, unexpected, regressed = datetime.now(timezone.utc).date(), [], []

    def last_date_of(blk):
        return ((blk.get("ytd") or blk.get("heat_ytd") or {}).get("last_date")
                or f"{blk['yearly'][-1]['year']}-12-31")

    # U.S. stations are judged against the U.S. network head (the freshest U.S.
    # station), not against today. When NOAA stops publishing for everyone at
    # once — e.g. the NCEI cloud migration that froze GHCN-Daily at mid-Nov 2026 —
    # every U.S. station crosses MAX_LAG_US on the same day and the dashboard
    # would flag 20 healthy cities red. That is one upstream event, reported
    # once in `upstream`, not 20 station faults. A single dead U.S. feed still
    # trips: it falls behind the stations that are still reporting.
    # Coverage should never move backwards. When a fetch comes back ending
    # earlier than what we already published, the upstream feed served fewer
    # rows than it did last run (seen during the NCEI cloud migration: London
    # and Helsinki flipped Oct 30 → Sep 29 → Oct 30 across runs). Publishing
    # that would drop a month off the dashboard, so keep the previous block
    # for this station and report the regression instead.
    for code in STATIONS:
        prev_blk = (existing or {}).get(code) or {}
        prev = prev_blk.get("last_data_date")
        new  = last_date_of(result[code])
        if prev and prev > new and prev_blk.get("yearly"):
            lost = (datetime.strptime(prev, "%Y-%m-%d").date()
                    - datetime.strptime(new, "%Y-%m-%d").date()).days
            regressed.append(f"{code} ({prev} → {new}, -{lost}d)")
            print(f"  {code}: fetch ends {new}, earlier than published {prev} "
                  f"— carrying forward existing gold block")
            result[code] = dict(prev_blk, regression_held=True)

    us_codes = [c for c in STATIONS if STATIONS[c]["id"].startswith("USW")]
    us_head  = max((last_date_of(result[c]) for c in us_codes), default=None)
    us_head_d = datetime.strptime(us_head, "%Y-%m-%d").date() if us_head else today
    us_head_lag = (today - us_head_d).days
    upstream_delayed = us_head_lag > MAX_LAG_US

    for code in STATIONS:
        blk  = result[code]
        last = last_date_of(blk)
        last_d = datetime.strptime(last, "%Y-%m-%d").date()
        lag  = (today - last_d).days
        blk["last_data_date"] = last
        blk["lag_days"]       = lag
        if code in us_codes:
            blk["behind_network_days"] = (us_head_d - last_d).days
            blk["stale"] = blk["behind_network_days"] > MAX_LAG_US
        else:
            blk["stale"] = lag > STATIONS[code].get("max_lag_days", MAX_LAG_DAYS)
        if blk["stale"] and code not in KNOWN_STALE:
            unexpected.append(f"{code} ({last}, {lag}d)")

        # Regressions were already caught and held above.
        blk["prev_data_date"] = (existing or {}).get(code, {}).get("last_data_date")

    fresh_codes = [c for c in STATIONS if not result[c]["stale"]]
    fresh_dates = sorted(result[c]["last_data_date"] for c in fresh_codes)
    # data_through is what the dashboard can honestly claim to show: the
    # freshest reporting station. The min is the laggard — published separately
    # so one sparse feed can't make the whole file read two months stale.
    result["data_through"]     = fresh_dates[-1] if fresh_dates else None
    result["data_through_min"] = fresh_dates[0]  if fresh_dates else None
    result["laggard"]          = (min(fresh_codes,
                                      key=lambda c: result[c]["last_data_date"])
                                  if fresh_codes else None)
    result["stale_stations"] = [c for c in STATIONS if result[c]["stale"]]
    result["upstream"] = {
        "us_network_through": us_head,
        "lag_days":           us_head_lag,
        "delayed":            upstream_delayed,
        "threshold_days":     MAX_LAG_US,
    }
    result["generated_at"]   = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    result["station_codes"]  = list(STATIONS.keys())
    result["home_station"]   = HOME_STATION
    result["home_vs"]        = (compare_home(result[HOME_STATION], result[HOME_REF])
                                if HOME_STATION in result and HOME_REF in result else None)
    # Coldest reading of the current year, every station, °F and °C.
    result["year_lows"]        = summarize_year_lows(result, END_YEAR)
    result["stations"]         = build_station_roster(result)
    result["stations_summary"] = summarize_roster(result["stations"])

    result["unexpected_stale"] = [u.split()[0] for u in unexpected]
    result["regressed"]        = regressed
    result["quota_exhausted"]  = QUOTA_EXHAUSTED
    result["noaa_calls"]       = NOAA_CALLS
    result["noaa_down"]        = NOAA_DOWN

    # Write BEFORE any staleness exit — the healthy cities should still update.

    # Write BEFORE any staleness exit — the healthy cities should still update.
    OUT_PATH.write_text(json.dumps(result, separators=(",", ":")))
    print(f"\n✅ Written to {OUT_PATH} (data_through={result['data_through']})")
    for code in STATIONS:
        blk = result[code]
        print(f"   {code}: {blk['slope_annual']}°F/decade, "
              f"{len(blk['yearly'])} yrs, through "
              f"{blk['last_data_date']} ({blk['lag_days']}d)"
              f"{'  ⚠ STALE' if blk['stale'] else ''}")
    yl = result["year_lows"]
    if yl["stations"]:
        c = yl["stations"][0]
        print(f"   {yl['year']} coldest: {c['name']} {c['tmin_f']}°F / {c['tmin_c']}°C "
              f"on {c['date']} ({len(yl['stations'])} cities, missing: {yl['missing'] or 'none'})")

    if unexpected:
        msg = "NEW STALE STATIONS: " + ", ".join(unexpected)
        print(f"::warning title=New stale stations::{msg}")
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a") as fh:
                fh.write(f"### ⚠ {msg}\n")

    if upstream_delayed:
        msg = (f"NOAA UPSTREAM DELAY — no U.S. station has data after {us_head} "
               f"({us_head_lag}d). NOAA/NCEI publishing has stalled; the pipeline is fine.")
        print(f"::warning title=NOAA upstream delay::{msg}")
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a") as fh:
                fh.write(f"### ⚠ {msg}\n")

    # One outage, one line. Cities fetched before the breaker tripped show up
    # in `regressed`; during an outage those are the same event, not 29 faults.
    if NOAA_DOWN:
        held = [c for c in STATIONS
                if result[c].get("noaa_down") or result[c].get("regression_held")]
        msg = (f"NOAA/NCEI UNAVAILABLE — {NOAA_5XX_TOTAL} server errors, previous data "
               f"kept for {len(held)} cities ({', '.join(held) or 'none'}). Nothing was "
               f"lost; rerun once NOAA is back.")
        print(f"::warning title=NOAA unavailable::{msg}")
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a") as fh:
                fh.write(f"### ⚠ {msg}\n")

    if regressed and not NOAA_DOWN:
        msg = ("COVERAGE REGRESSED (previous data kept) — "
               + ", ".join(regressed))
        print(f"::warning title=Coverage regression::{msg}")
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a") as fh:
                fh.write(f"### ⚠ {msg}\n")

    if QUOTA_EXHAUSTED:
        carried = [c for c in STATIONS if result.get(c, {}).get("quota_truncated")]
        msg = (f"NOAA QUOTA EXHAUSTED after {NOAA_CALLS} calls — "
               f"carried forward: {', '.join(carried) or 'none'}")
        print(f"::warning title=NOAA quota::{msg}")
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a") as fh:
                fh.write(f"### ⚠ {msg}\n")


if __name__ == "__main__":
    main()
