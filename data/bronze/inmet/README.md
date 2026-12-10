# INMET bronze — São Paulo (SAO)

`climate_pipeline.py` builds São Paulo from INMET, Brazil's national weather
service, because NOAA's GHCN-Daily has no usable São Paulo station.

## What the pipeline writes here

`A701_<year>.csv` + `.meta.json`: one year of the **Mirante de Santana
automatic station (A701)**, cut out of INMET's yearly bulk ZIP
(<https://portal.inmet.gov.br/dadoshistoricos>) and aggregated from hourly
readings to daily Tmax/Tmin (°C) on the local day (UTC−3). A day needs at
least 20 hourly readings or it is left empty. The workflow commits these
small files, so each ZIP (~100 MB) is downloaded once per year. Recent years
are fetched again only when INMET reissues the ZIP (`Last-Modified`
changes).

## The one file you add by hand: `83781.csv`

A701 starts in mid-2006. For 1970–2006, the pipeline uses the **conventional
station 83781 (São Paulo – Mirante de Santana)** at the same site. Its daily
history is only in **BDMEP**, which is a web form with no API, so it is a
one-time manual export:

1. Open <https://bdmep.inmet.gov.br/>, choose daily data (*Dados Diários*)
   from conventional stations (*Estações Convencionais*).
2. Pick **SÃO PAULO (MIRANTE) – 83781**, period **1961-01-01 to today**,
   variables **daily maximum and minimum temperature**
   (*Temperatura Máxima* / *Temperatura Mínima*), format **CSV**.
3. INMET emails a download link. Save the CSV here as **`83781.csv`**
   without editing it, then commit it.

The parser finds the header by name and accepts `;` or `,` separators,
`dd/mm/yyyy` or ISO dates, decimal commas, and `null` for missing values.
Rows dated on or after A701's start (2006-07-01) are ignored; the automatic
station wins from then on.

Adding the file changes São Paulo's cache key (`INMET-A701` →
`INMET-83781+A701`), so the next run rebuilds the city from 1970. Until
the file is here, São Paulo runs on A701 alone (2006 onward), with its
trend flagged as a short record.
