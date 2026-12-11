# ClimatePulse 🌎

The data-engineering backend for [yashhooda.ai](https://www.yashhooda.ai) — six scheduled pipelines that fetch public climate, energy, and activity data, distill it into "gold" JSON, and push it to the site repo for the live dashboards and the AI agent.

**This repo runs the pipelines. It is not deployed.** Only JSON data files ever cross into the site repo (`yashhooda1/yashhooda`) — no scripts, no workflows — so nothing here can affect the site's Vercel build.

```
   NOAA · NASA · EIA · Strava · GitHub          ← public sources
                  ↓
   climatepulse/scripts/*.py                    ← Bronze → Silver → Gold
                  ↓
   *_gold.json                                  ← committed to yashhooda repo
                  ↓
   yashhooda/api/*.js  →  live dashboards + AI agent
```

---

## 🔧 Pipelines

| Pipeline | Source | Output | Cadence |
|---|---|---|---|
| `climate_pipeline.py` | NOAA GHCN-Daily (29 stations) + SMN/INMET (2) + humidity (AUS/IAH) | `public_data_climate_gold.json` | Daily |
| `hurricane_pipeline.py` | HURDAT2 + NHC ATCF best track · NOAA PSL SST · NASA GISTEMP | `public_data_hurricanes_gold.json` | Daily |
| `sealevel_pipeline.py` | NOAA/STAR satellite altimetry + NOAA CO-OPS tide gauges | `public_data_sealevel_gold.json` | Daily |
| `eia_grid_pipeline.py` | EIA API v2 (`ELETPUS`) | `public_data_us_grid_gold.json` | Daily |
| `agent_context_pipeline.py` | Strava · GitHub | `agent_context_gold.json` | Weekly |
| `agent_embed.py` | ↑ + OpenAI embeddings | Upstash Vector upsert | Weekly |
| `dc_staleness_check.py` | IEA · LBNL pages | GitHub issue (reminder only) | Quarterly |

### 🌡 Climate — the core pipeline

**Bronze → Silver → Gold** across **29 NOAA stations plus 2 national-service stations (31 cities)**, 1970–present. **Houston is the home station**; New York City (Central Park) is its reference — the two largest U.S. cities:

| Code | Station | GHCN ID | Climate |
|---|---|---|---|
| **IAH** | **Houston, TX (home)** | `USW00012960` | Humid subtropical, Gulf Coast |
| **NYC** | **New York City, NY (reference)** | `USW00094728` | Humid subtropical/continental edge (Central Park) |
| AUS | Austin, TX | `USW00013958` | Humid subtropical, drier inland edge (Camp Mabry) |
| EWR | Newark, NJ | `USW00014734` | Humid continental |
| DAL | Dallas, TX | `USW00013960` | Humid subtropical |
| DEN | Denver, CO | `USW00003017` | Semi-arid, 5,280 ft |
| ORD | Chicago, IL | `USW00094846` | Humid continental |
| LAX | Los Angeles, CA | `USW00023174` | Coastal Mediterranean |
| LHR | London, UK | `UKM00003772` | Maritime temperate |
| AMS | Amsterdam, NL | `NLE00152485` | Maritime (Schiphol, below sea level) |
| BRU | Brussels, BE | `BE000006447` | Maritime (Uccle — record since 1833) |
| CDG | Paris, FR | `FRM00007149` | Oceanic / continental (Orly) |
| FCO | Rome, IT | `IT000016239` | Mediterranean (Ciampino) |
| HEL | Helsinki, FI | `FI000000304` | Subarctic, 60°N (Kaisaniemi) |
| DEL | Delhi, India | `IN022021900` | Semi-arid monsoon |
| SFO | San Francisco, CA | `USW00023234` | Cool-summer Mediterranean, marine layer (SFO airport) |
| SEA | Seattle, WA | `USW00024233` | Marine west coast (Sea-Tac) |
| BOS | Boston, MA | `USW00014739` | Humid continental, coastal (Logan) |
| MIA | Miami, FL | `USW00012839` | Tropical monsoon (Miami Intl) |
| ATL | Atlanta, GA | `USW00013874` | Humid subtropical, ~1,000 ft (Hartsfield-Jackson) |
| DCA | Washington, DC | `USW00013743` | Humid subtropical (Reagan National) |
| MCO | Orlando, FL | `USW00012815` | Humid subtropical, inland Florida (Orlando Intl) |
| ANC | Anchorage, AK | `USW00026451` | Subarctic, 61°N (Ted Stevens Intl) |
| YYZ | Toronto, Canada | `CAN06158733` → `CAN06158731` | Humid continental (Pearson — stitched, see below) |
| MCI | Kansas City, MO | `USW00013988` → `USW00003947` | Humid continental, Great Plains (Downtown → KCI, stitched like Toronto) |
| FRA | Frankfurt, Germany | `GMW00035032` | Temperate oceanic with a continental tilt, Rhine-Main basin (Frankfurt Airport) |
| ATH | Athens, Greece | `GR000016716` | Hot-summer Mediterranean (Hellinikon — feed dead since Aug 2025, known stale) |
| MAD | Madrid, Spain | `SP000003195` | Continental Mediterranean, 667 m (Retiro, since 1920) |
| LIS | Lisbon, Portugal | `PO000008535` | Atlantic Mediterranean (Lisboa Geofísica, since 1900) |
| MEX | Mexico City, Mexico | SMN `9048` | Subtropical highland, 2,309 m (Tacubaya Observatory — national source, see below) |
| SAO | São Paulo, Brazil | INMET `A701` (+ `83781` seed) | Humid subtropical, Southern Hemisphere (Mirante de Santana — national source, see below) |

#### 🏠 Houston vs New York City — winters and humidity

Houston (IAH) is the home station and New York City (Central Park) its reference: the two largest U.S. cities, one on the humid Gulf Coast, one on the Northeast's subtropical/continental edge. Austin stays in the set as an ordinary station. The gold file carries a `home_vs` block computed from the two station series:

- **Winters** — mean DJF night lows and **freeze nights** (Tmin ≤ 32°F) per winter, over every overlapping complete winter since 1970, plus the last 10 winters.
- **Humidity** — dew point, mean RH and afternoon (minimum) RH for winter (DJF) and summer (JJA). Pulled from NOAA's access-services API (`ADPT`, `RHAV`, `RHMN`): no token, no CDO quota, one request per station. GHCN-D only carries these for U.S. first-order sites from the late 2000s, so the humidity window is shorter than the temperature one — the block reports its own start date.
- **Daily swing** — mean Tmax − Tmin. Drier air radiates heat away faster at night, so a wider swing is the temperature-record signature of lower humidity.

Humidity fails soft: if the API is down, the previous run's humidity block is carried forward and the temperature pipeline is unaffected.

- **Bronze** — raw NOAA daily records, fetched year by year (`units=standard`, so NOAA returns °F for international stations too)
- **Silver** — cleaned + feature-engineered: `tmean`, `winter_year`, 80°F-day flags, plus a sanity guard dropping physically impossible values
- **Gold** — annual/seasonal aggregations + linear-regression trend metrics per station

#### 🧊 Coldest reading of the year — all 31 cities

Every station block carries `annual_lows`: the lowest daily minimum (Tmin) recorded in each calendar year, in **both °F (`tmin_f`) and °C (`tmin_c`)**, with the date, how many days tied that low, and two flags. `partial` marks the in-progress year; `complete` says whether the year passed the same 12-month coverage guard as `yearly`. A sparse year can have missed its coldest night, so it is flagged, not dropped. The top-level `year_lows` block ranks all 31 cities by their coldest reading of the current year (coldest first), built from those station blocks so the two can't disagree.

The dashboard reads both, and its imperial/metric switcher converts every temperature on the page, so the pipeline itself stays in °F (plus the °C column here).

#### ⚠️ Adding a station: verify the ID first

**GHCN station IDs cannot be guessed.** The network-code letter varies by country — Finland uses `FI0…`, the Netherlands `NLE…`, France `FRM…`, Belgium `BE000…`, Italy `IT000…`. Many international stations also report only precipitation or mean temperature, with no `TMAX`/`TMIN`, which this pipeline requires. And a bad ID makes the run **abort for every city**, not just the new one.

So run the finder before touching `STATIONS`:

```bash
export NOAA_TOKEN=your_token
python find_stations.py        # discovers + TMAX-verifies candidates, prints paste-ready IDs
```

It queries NOAA's station catalog by country, filters to stations spanning 1970→now, probes each for `TMAX` at the start/middle/end of the record, and falls through to the next candidate if one has gaps.

#### 📦 Bulk fetches and the NOAA quota

NOAA's CDO API allows 1,000 calls/day and is fetched one station-year per call, so a full 1970→present rebuild of 21 stations would need ~1,200 calls. Big fetches (the monthly `FULL_REFRESH` and a new station's first load) therefore go through NOAA's access-services API instead: the same GHCN-Daily records, one request per station, no token, no quota. The daily incremental (2 years per station) stays on CDO. Each path falls back to the other if it fails.

#### 🧵 Toronto: one airport, two station IDs

Environment Canada re-IDed Toronto Pearson on **2013-06-13** when it moved the site to automated observing: `CAN06158733` holds 1937 → 2013-06-12 and `CAN06158731` holds 2013-06-13 → now. Neither covers 1970–present alone, so the station config lists both as `segments` and `fetch_segmented` stitches them with non-overlapping date windows. If either segment fails to return, the fetch fails rather than publishing half a record. The change of instrumentation at the seam can introduce a small step, so treat Toronto's trend with that caveat — it's flagged in the station roster.

#### 📉 Data-quality guards

- **Partial years are excluded.** A year needs data in all 12 months to produce an annual mean. Without this guard the in-progress current year is averaged over only the elapsed months — biasing the most recent point low by 1.5–3.5°F and creating a fake "cooling" hook at the end of the trend line that also drags the regression slope down.
- **Mexico City and São Paulo come from national weather services, not NOAA.** Checked Dec 2026: in GHCN-D, Mexico City's airport station (`MXM00076680`) has only 0–7 months a year with 20+ days of data, and São Paulo's (`BR00E3-0520`) none in any sampled year (dead since Aug 2025 too). So `scripts/national_sources.py` reads them straight from the source, in the same row shape as NOAA, so caching and every guard downstream are unchanged:
  - **Mexico City — SMN** (CONAGUA) daily file for **Tacubaya Observatory, station 9048**: °C, `NULO` = missing. SMN reissues the file every few months, so this city's lag limit is 300 days instead of 75.
  - **São Paulo — INMET.** The **Mirante de Santana automatic station A701** (mid-2006 on) comes from INMET's yearly bulk ZIPs, hourly → daily Tmax/Tmin on the local day (≥20 hourly readings or the day is empty). Per-year extracts are committed under `data/bronze/inmet/` so each ~100 MB ZIP downloads once. For **1970–2006**, add a one-time BDMEP export of the **conventional station 83781** at the same site as `data/bronze/inmet/83781.csv` (steps in that folder's README); until then São Paulo runs from 2006 with its trend flagged as a short record.
  - Both are **optional**: if a source is down and the city has no previous block, that run skips it with a warning instead of aborting the other 29. The workflow's count check covers the 29 NOAA cities.
- **Lisbon's 2020–2022 gap is filled from the same station.** GHCN-D's copy of Lisboa Geofísica (`PO000008535`) is nearly empty for 2020–2025 (73, 78, 157, 0, 0 and 2 days). NOAA's Global Summary of the Day for the *same* station (`08535099999`) has 2020–2022, so `merge_fill` adds those days. A GHCN-D day is never overwritten, and a half-reported day is replaced whole, so no day mixes sources. Lisbon Airport (`08536`) has 2023–2024, but it's a different site ~3 km away, so it isn't used (same-site rule). 2023–2024 have no Geofísica data anywhere at NOAA and stay out of the trend. `cache_id` changed, so Lisbon rebuilds once with the fill applied.
- **Rome (Ciampino) has a stale feed.** Its GHCN record currently ends 2025-08-24, so Rome's latest complete year lags the others. The partial-year guard means it shows a missing point rather than a distorted one.
- **Sparse stations may show gaps.** Orly's data coverage is ~0.79, so some of its historical years fail the 12-month test. Charts use `spanGaps: true`, so gaps render cleanly — a missing point is more honest than a six-month "annual" average.

### 🌀 Hurricanes
HURDAT2 storm records joined to tropical-Atlantic SST and global temperature; computes ACE, major-hurricane counts, rapid-intensification events, and correlations since 1950. Framed as **association, not attribution**.

- **Counts follow NHC convention:** a storm is named / hurricane / major on its peak wind while tropical or subtropical. Counting peaks from extratropical stages had over-counted some seasons (2025 showed 6 hurricanes; NHC's total is 5). Stages over East Pacific water are left out too: HURDAT2 keeps the full track of storms that cross Central America, and Bonnie 2022's Pacific major-hurricane stage had pushed 2022 to 9/3 and ACE 110 (NHC: 8/2, ACE 95). The divide follows the Pacific coastline, so a storm crossing land stays Atlantic.
- **Current season:** HURDAT2 is reanalysed and published once a year, so seasons after its last year come from NHC's operational ATCF b-decks, flagged `preliminary` and excluded from every correlation until HURDAT2 replaces them. A b-deck outage only drops the preliminary season.
- **Season rollover:** NHC keeps only the current season in `atcf/btk/`; last season moves to `atcf/archive/<year>/` as `.dat.gz`, months before HURDAT2 adds it (usually spring). The pipeline falls back to the archive, so after 2026 rolls out of `btk/` it stays on the dashboard as the latest (complete, preliminary) season until 2027's first storm, and HURDAT2's 2026 release retires the preliminary flag on its own. Each stage is covered in `tests/test_hurricane_pipeline.py`.
- **1991–2020 normals** for named storms, hurricanes, majors and ACE, so a season can be read against NOAA's baseline.
- **Featured Houston storms:** Ike (2008), Harvey (2017) and Beryl (2024) — peak, pressure, fastest 24-h intensification, landfalls and season/SST rank computed from the best track, plus curated NHC and attribution-study notes with sources (`FEATURED` in the script).
- Tests: `python -m unittest discover -s tests -v` (synthetic HURDAT2 and b-deck text, no network).

### 🌊 Sea level
NOAA/STAR satellite altimetry (GMSL since 1993), re-anchoring the 2100 projection fan to the latest observed rate. NOAA-2022 scenario targets (0.3–2.0 m) stay curated — they only change when NOAA issues a new technical report.

**Houston Coast** (`houston` block) — live from NOAA CO-OPS, no key:
- **Tide gauges:** Galveston Pier 21 (`8771450`, record since 1904), Morgans Point (`8770613`, mouth of the Houston Ship Channel) and Eagle Point (`8771013`, subsiding west shore of Galveston Bay). Annual mean sea level from monthly means (≥10 months; the year in progress needs all 12, since Gulf water runs high in autumn), plus NOAA's official linear trend and the rise since Hurricane Ike (2008) implied by it.
- **Local projections:** NOAA's 2022 scenarios for Galveston Pier 21 (Low → High, metres above the 2005 baseline).
- **Places:** curated, sourced notes for Galveston Island, Buffalo Bayou & the Ship Channel, and Houston (storm surge, tidal reach, compound flooding, subsidence).
- Each gauge fails soft; if CO-OPS is entirely down the block is omitted and GMSL still publishes. Tests: `tests/test_sealevel_houston.py`.

### ⚡ U.S. grid + data centers
The EIA feed keeps the *denominator* live (U.S. total net generation) so the Data Centers dashboard's "share of the grid" figure stays current. The data-center figures themselves are **curated by necessity** — no machine-readable feed exists (IEA/LBNL publish PDFs, CBRE is subscription). Rather than fake a pipeline that could inject wrong numbers, `dc_staleness_check.py` automates the *reminder*: it opens a GitHub issue when the figures pass a 6-month window or a source publishes a newer edition.

### 🤖 Agent context
Distills the last 7 days of Strava runs and GitHub commits into a compact summary, pushed to the site and embedded into the Upstash Vector index the site's AI chat already retrieves from — so the agent always knows what's currently being built and run, with no changes to `chat.js`.

---

## 📊 Key insights (climate)

From the current gold data (57 years, 1970–present):

| Metric | Value |
|---|---|
| Houston annual warming | **+0.79 °F / decade** |
| Newark annual warming | **+0.39 °F / decade** |
| Houston winter nighttime warming | **+1.02 °F / decade** |
| Houston extra 80°F days (Feb–Mar) | **+2.07 days / decade** |

Two patterns hold across stations: **winter nighttime lows warm faster than annual averages** — a greenhouse-gas fingerprint distinct from urban heat island effects — and low-latitude cities show the sharpest growth in extreme-heat days.

With 31 cities the dataset now spans a genuine climatic range: **Helsinki at 60°N** (high-latitude amplification, where warming should be fastest), through the **maritime European cluster** (Amsterdam, Brussels, Paris, London — sea-moderated, narrow seasonal swings), **inland Frankfurt**, to **Mediterranean Rome, Athens and Lisbon**, **high, dry Madrid**, **continental Chicago** and **Kansas City**, **coastal Los Angeles**, **high-altitude Mexico City**, **subtropical São Paulo** in the Southern Hemisphere, and **monsoon Delhi**. That spread is the point: the same regression run against very different climates.

> Dashboard "Signal" lines are **computed from this gold data at render time**, not hardcoded — so no figure in the UI can drift from what the pipeline actually produced. Per-decade numbers for newly added stations populate on their first full run.

---

## ⚙️ Automation (GitHub Actions)

| Workflow | Schedule | Does |
|---|---|---|
| `climate-refresh.yml` | Daily, 04:00 UTC | Climate + hurricane + sea level + EIA → push gold JSON to site repo |
| `agent-context.yml` | Mondays, 05:00 UTC | Strava + GitHub → push context JSON + embed into Upstash Vector |
| `datacenter-staleness.yml` | Quarterly | Opens a refresh-reminder issue if the curated figures are aging |

All pipeline steps are `continue-on-error` — one source having an outage never blocks the others — and every push is guarded by `git diff --staged --quiet`, so no empty commits.

### ⚡ Incremental fetching (why the quota matters)

NOAA's CDO API allows **1,000 requests/day**. A naive full refetch costs `stations × years` per run:

| Stations | Full refetch | Runtime |
|---|---|---|
| 6 | 342 calls | ~9 min |
| 9 | 513 calls | ~13 min |
| **13** | **741 calls** | **~19 min** |

At 13 stations on a daily cron that fits — but with almost no headroom. One manual re-run in the same day would blow the cap, and since the pipeline aborts when a station returns nothing, *every* city would stop refreshing.

The fix: **historical NOAA records are immutable.** Only the current year changes. So the pipeline caches daily rows in the gold file, reuses everything before the current year, and refetches only the current year — **741 calls → 13**, and runtime drops from ~19 minutes to under a minute. Set `FORCE_FULL=1` to force a complete rebuild (needed once after adding a station).

The current year is always refetched *in full* rather than "just the new days," because NOAA revises recent data for 45–60 days after month close.

**Cadence note:** NOAA GHCN updates roughly daily, so it's the real beneficiary of the daily cron. Sea level (~10-day cadence), EIA (monthly), and hurricanes (seasonal) no-op most days. The bigger win from running daily is **faster failure detection** — if a source changes format, we hear about it within a day instead of a week.

---

## 🔑 Secrets

Set as repository secrets (Settings → Secrets and variables → Actions):

| Secret | Used by |
|---|---|
| `NOAA_TOKEN` | Climate pipeline ([free token](https://www.ncdc.noaa.gov/cdo-web/token)) |
| `EIA_API_KEY` | U.S. grid feed ([free key](https://www.eia.gov/opendata/)) |
| `STRAVA_CLIENT_ID` / `STRAVA_CLIENT_SECRET` / `STRAVA_REFRESH_TOKEN` | Agent context — refresh token **must** carry the `activity:read_all` scope |
| `OPENAI_API_KEY` | Embeddings (`text-embedding-3-small`, 1536-dim) |
| `UPSTASH_VECTOR_REST_URL` / `UPSTASH_VECTOR_REST_TOKEN` | RAG upsert — must point at the **same index** the site's `chat.js` queries |
| `YASHHOODA_PAT` | Pushing gold JSON to the site repo |

---

## 🛠 Tech stack

Python · pandas · scikit-learn (linear regression) · stdlib-only pipelines where possible · GitHub Actions · Bronze–Silver–Gold architecture

## 🚀 Run locally

`scripts/run_local.sh` does the whole refresh on a Mac or Linux box: Python
3.11+ venv with the workflow's pins, the pipelines, and optionally a push of the
gold JSON to the site repo (expected at `../yashhooda`, or `SITE_REPO=`).
Secrets go in `~/.config/climatepulse.env` (`NOAA_TOKEN=…`, `EIA_API_KEY=…`).

```bash
bash scripts/run_local.sh                    # climate + hurricane + sealevel + eia
bash scripts/run_local.sh hurricane --publish   # one pipeline, then push to yashhooda.ai
FULL_REFRESH=true bash scripts/run_local.sh climate   # ignore the cache, refetch 1970-present
bash scripts/run_local.sh climate --preview   # refresh, then open yashhooda.ai locally on the new data
```

`--preview` serves the site repo on `http://127.0.0.1:8787/#climate` and answers
`/api/climate`, `/api/co2`, `/api/hurricanes` and `/api/sealevel` from this run's gold
(falling back to the site's copy), so you can check the dashboard before `--publish`.
No Vercel, no Node; other `/api` routes return 404. To preview without a run:
`python scripts/preview_site.py` (`--site`, `--gold-dir`, `--port`, `--no-open`).

The Action stays the scheduled writer of `cache/` and `data/bronze/inmet/`:
the script starts from its latest commit and puts both back afterwards, so a
later `git pull` can't conflict (`--keep-cache` leaves them). Your BDMEP seed
`data/bronze/inmet/83781.csv` is never cleaned up, even before you commit it.

All 31 cities run locally, including Mexico City (SMN) and São Paulo (INMET),
which need no token. São Paulo reuses the yearly extracts already in the repo,
so a local run only downloads years that are missing. Single pipelines still run directly:

```bash
export NOAA_TOKEN=your_token
python scripts/climate_pipeline.py      # or any other pipeline

FULL_REFRESH=true python scripts/climate_pipeline.py   # force a full historical rebuild
```

### 💻 Proof of concept — a full local run (MacBook Pro, Dec 11, 2026)

The whole 31-city refresh running on a MacBook Pro (M5 Pro) with `run_local.sh`, the
same code the nightly Action runs. Screenshots are in
[`docs/local-run/2026-12-11/`](docs/local-run/2026-12-11/), in run order:

| | |
|---|---|
| ![git pull, then run_local.sh climate starting](docs/local-run/2026-12-11/01-pull-and-start.png) | ![Anchorage through São Paulo](docs/local-run/2026-12-11/02-cities-anc-to-sao.png) |
| **1 · Pull, then refresh.** `git pull` brings down what the Action committed (São Paulo's INMET extracts, Lisbon's rebuilt cache); the run starts incremental — cache through 2024, fetch 2025–2026. | **2 · Every source in one run.** Stitched Toronto and Kansas City, Lisbon's same-station GSOD fill, Mexico City from SMN (*OPERANDO, data to December 2026*), São Paulo from saved INMET extracts, Athens' dead NOAA feed (0 records in 2026). |
| ![Toronto through the start of the summary](docs/local-run/2026-12-11/03-cities-yyz-to-summary.png) | ![Gold summary for all 31 cities](docs/local-run/2026-12-11/04-summary-31-cities.png) |
| **3 · Quality guards.** Each city lists the low-coverage years it dropped before anything is fitted; then the dew-point join for Austin, Houston and New York (17 complete winters). | **4 · The gold file.** `public_data_climate_gold.json` through 2026-12-06 — °F/decade, complete years and freshness for 31 cities; Rome, Delhi and Athens flagged stale; 2026's coldest: Anchorage, −17.0°F / −27.2°C on Jan 8. |
| ![Second run with --preview](docs/local-run/2026-12-11/05-preview-run-cities.png) | ![preview_site.py serving the dashboard](docs/local-run/2026-12-11/06-preview-serving.png) |
| **5 · Again, with `--preview`.** Identical results on a second pass; the cache makes reruns cheap. | **6 · The dashboard, locally.** `preview_site.py` serves yashhooda.ai on `127.0.0.1:8787` with `/api/climate` answered from this run's gold (HTTP 200). |

`find_stations.py` discovers and TMAX-verifies GHCN station IDs **before** you add them — see *Adding a station* above. Never skip it: the climate pipeline aborts the whole run if a single station returns no data, so one bad ID stops every city from refreshing.

---

## 📐 Design principles

1. **Only data crosses repos.** Scripts and workflows stay here; the deployed site receives JSON and nothing else.
2. **Verify, don't guess.** Station IDs are checked against NOAA before they enter the config — a guessed ID doesn't fail quietly, it aborts every city.
3. **Automate the data, or automate the reminder.** Where a trustworthy machine-readable feed exists, build a pipeline. Where it doesn't (data-center figures), keep the numbers curated and schedule a nudge — a fake pipeline that silently injects wrong numbers is worse than an honest static dataset.
4. **A missing point beats a wrong one.** Partial years are dropped rather than averaged into a misleading value.
5. **One source of truth.** Numbers shown in the UI are derived from the gold data at render time, never hand-typed.
6. **Honest framing.** Correlation is labeled as correlation, projections as projections, contested figures as ranges.
7. **Fail soft.** A dead upstream degrades one dashboard, never the whole refresh.

## 📚 Data sources

NOAA GHCN-Daily · NOAA HURDAT2 · NOAA PSL · NOAA/STAR Laboratory for Satellite Altimetry · NASA GISTEMP · U.S. EIA · Strava API · GitHub API

*Altimetry data are provided by the NOAA Laboratory for Satellite Altimetry.*
