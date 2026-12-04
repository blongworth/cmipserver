---
title: "ERA5 variables on the WHOI store"
format:
  typst:
    papersize: us-letter
    margin:
      x: 1in
      y: 1in
    fontsize: 10pt
---

ECMWF ERA5 reanalysis held under `/proj/cmip6/data/era5/reanalysis`. The
catalog uses Copernicus CDS names (e.g. `2m_temperature`). Source:
`manifests/products/era5.yaml`. Date ranges are from that manifest; check them
against the store before quoting.

## Current

### Single levels, 0.25° global

| Variables | Hourly | 6-hourly | Daily | Monthly |
|------------------------------|:---:|:---:|:---:|:---:|
| 10 m u/v wind, 2 m temperature, 2 m dewpoint, mean sea level pressure, surface pressure, sea surface temperature, evaporation, total precipitation, instantaneous surface sensible heat flux, top net thermal radiation, total column water vapor, total column rain water, vertical integrals of eastward/northward water vapor, cloud liquid water and cloud frozen water fluxes, vertically integrated moisture divergence | ✓ | ✓ | | ✓ |
| Surface latent heat flux | ✓ | ✓ | ✓ | ✓ |
| Geopotential (hourly 2023–2025 only) | ✓ | | | ✓ |
| Waves: significant height (combined, wind waves, total swell), mean wave direction and period, mean direction and period of wind waves and of total swell, mean zero-crossing period, peak period | ✓ | | | ✓ |
| Volumetric soil water, layers 1–4 | | ✓ | | ✓ |
| Land-sea mask, surface sensible heat flux | | | | ✓ |

Hourly 1979–2025, 6-hourly 1979–2022, daily 2022–2023, monthly 1979–2025.

### Single levels, 1° (3-hourly, 1979–2021)

- 2 m temperature, surface pressure, top net thermal radiation
- Vertically integrated moisture divergence (regional subset)
- `tcw`: total column water and total column water vapor
- `uv10m`: 10 m u and v wind
- `vert-int`: six vertically integrated moisture fluxes

The last three each hold several variables in one file.

### Pressure levels

| Set | Variables | Frequency | Years |
|---|---|---|---|
| 0.25°, 37 levels | geopotential, temperature, specific humidity, u/v wind | 6-hourly; monthly | 1979–2022; 1979–2025 |
| 1°, 37 levels | u, v, specific humidity (`uvq`, one file) | 3-hourly | 1979–2021 |
| 1°, 200/500/850 hPa | geopotential | 6-hourly | 1979–2021 |

### ERA5 and ERA5T

ECMWF publishes ERA5 in two stages:

- **ERA5T** (preliminary, `expver` `0005`): about 5 days behind real time.
- **Final ERA5** (`expver` `0001`): replaces ERA5T 2–3 months later. The two
  usually agree but have differed (Sep–Dec 2021 globally, Jul–Nov 2024 over
  the Alps).

The holdings are final ERA5 except some 2025 files fetched early, which still
hold ERA5T: Nov–Dec 2025 in the monthly means, and Dec 2025 in hourly
`2m_temperature` (likely also the other hourly variables).

To list what the live catalog holds:

```bash
python -c "import polars as pl; print(pl.read_csv('/proj/cmip6/catalog/live/whoi_era5.csv').select('variable_id','frequency','level').unique().sort('variable_id'))"
```

## Proposed

- **Monthly updates, final ERA5 only.** 0.25° hourly single levels and the
  monthly means (single and pressure levels) are extended monthly, about
  three months behind real time. Downloads with any ERA5T time steps are
  rejected.
- **Delete the 1° and 6-hourly data** (~15.1 TB, 97,834 files): all 1° sets
  and the 0.25° 6-hourly single and pressure levels. They are no longer
  updated and stay in the catalog until removed. Afterwards the only
  pressure-level ERA5 is the monthly means.
- **Daily surface latent heat flux** (2022–2023) stays as it is.
- **Replace the ERA5T files** listed above with final ERA5.
- **Optional `era5t` collection** (undecided): recent months only, kept
  separate and replaced or removed as final ERA5 arrives, if users want it.
  The main ERA5 collection stays final-only either way.
