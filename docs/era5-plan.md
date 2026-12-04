# ERA5 plan: repair, backfill, automate, ERA5T

Working plan for an agent (or person) on hydra. Status: 2026-12-04. Read
`CLAUDE.md` first; its rules win over anything here. Background and decisions:
`docs/audit-runbook.md` "Updating ERA5", `docs/audit-findings.md` "ERA5",
`docs/era5-variables.md`. Open items: `docs/todo.md`.

Phases run in order: 0 setup, 1 repair, 2 backfill, 3 automate, 4 ERA5T
(only if wanted). Each step has a gate; do not start the next step until the
gate passes. Record each result (date, job id, counts, problems) in
`docs/audit-findings.md` under ERA5, and tick `docs/todo.md`.

## Rules for the agent

- **STOP points** (marked **STOP** below) need the maintainer: approving a
  move manifest (`approved_by` / `approved_on`), any `apply_moves.py
  --execute`, `promote_catalog.py --execute`, anything that removes files,
  sending messages, editing `~/.cdsapirc`. Prepare the command and the
  review summary, then stop and ask.
- Never move, rename or delete anything on `/proj/cmip6` yourself. Dry runs
  first, always.
- Downloads go only to `/proj/cmip6/tmp/staging/era5/<stamp>/`. Run
  `download_product.py --execute` only when the maintainer has said to for
  that step.
- Anything longer than a few seconds runs as a Slurm job (`sbatch`), not on
  the login node: header audits (`--check-expver`), downloads, catalog
  builds, checks.
- Never print, copy or log the CDS key. It lives only in `~/.cdsapirc`.
- If a result differs from the "Expect" line, stop and report; don't work
  around it.
- Downloads use the Copernicus CDS through `cdsapi` (`src/whoi_cmip/cds.py`),
  one variable and one file (a day, or a monthly-means year) per request.

## Facts

| | |
|---|---|
| Store tree | `/proj/cmip6/data/era5/reanalysis` (`store_dir: era5/reanalysis`) |
| Product manifest | `manifests/products/era5.yaml` (groups with a `cds` block are updated) |
| Catalog | `whoi_era5` in `/proj/cmip6/catalog/live` |
| Run dirs | `/proj/cmip6/updates/era5/<stamp>/` (plans, fetch manifest, logs, move manifests, catalog) |
| Staging | `/proj/cmip6/tmp/staging/era5/<stamp>/` |
| Quarantine | `/proj/cmip6/tmp/quarantine/` |
| Monthly job | `slurm/update_product.sbatch` |
| HDF5 | `export HDF5_USE_FILE_LOCKING=FALSE` (the scripts set it; set it in ad hoc Python too) |

Updated groups (decided 2026-11-18, changed 2026-12-04): `single-levels/1hr`
(33 variables, daily files), `single-levels/monthly-means` (39) and
`pressure-levels/monthly-means` (5), one file per variable per year. Final
ERA5 only (`expver` `0001`); a month is planned once it is 3 months old.
Newest final month: 2026-09-30 in December 2026, 2026-10-31 from
2027-01-01 (`whoi_cmip.cds.final_through`). `--window` refuses an end after
it.

The 1 deg and 6-hourly groups are frozen and proposed for deletion (phase
1d).

Shell setup used below:

```bash
cd <repo>; git pull; uv sync --frozen; mkdir -p logs
export HDF5_USE_FILE_LOCKING=FALSE
P=manifests/products/era5.yaml; STORE=/proj/cmip6/data
STAMP=<yyyy-mm-dd>_<step>          # e.g. 2026-12-07_L2-monthly
R=/proj/cmip6/updates/era5/$STAMP; S=/proj/cmip6/tmp/staging/era5/$STAMP
mkdir -p $R
```

## Phase 0: setup and pilot (L0, L1)

0a. **STOP** (maintainer, once): CDS account; accept the licence of each of
`reanalysis-era5-single-levels`, `reanalysis-era5-pressure-levels`,
`reanalysis-era5-single-levels-monthly-means`,
`reanalysis-era5-pressure-levels-monthly-means` (dataset page, Download
tab); write `~/.cdsapirc`, `chmod 600`.

0b. Reachability, login and compute node:

```bash
curl -sI https://cds.climate.copernicus.eu/ | head -1
srun --time=5 --pty curl -sI https://cds.climate.copernicus.eu/ | head -1
```

Expect `HTTP/2 200` (or a redirect) on both. If compute nodes fail,
downloads run on a login node in `tmux`; record it.

0c. Pilot plan (no network, seconds):

```bash
uv run scripts/plan_product.py --product $P --store-root $STORE \
    --out $R/plan --fetch-out $R/fetch.yaml \
    --group single-levels/1hr --variable 2m_temperature \
    --window 2026-01-01 2026-01-01
uv run scripts/plan_product.py --product $P --store-root $STORE \
    --out $R/plan-mon --fetch-out $R/fetch-mon.yaml \
    --group single-levels/monthly-means --variable 2m_temperature \
    --window 2026-01-01 2026-09-30
```

Expect 1 `missing` file each (2026-01-01 day; the 2026 year file, 9 months).

0d. Pilot download (after the maintainer says go; login node is fine for 2
files). Time each request:

```bash
time uv run scripts/download_product.py --fetch $R/fetch.yaml --staging-root $S \
    --log $R/download.parquet --execute
time uv run scripts/download_product.py --fetch $R/fetch-mon.yaml --staging-root $S \
    --log $R/download-mon.parquet --execute
```

Expect status `downloaded` for both. Compare each staged file's header with
its newest neighbor on the store (`ncdump -h`): variable name, units, grid,
`valid_time`, `expver` all `0001`.

0e. Install plan (dry):

```bash
uv run scripts/plan_moves.py install --fetch $R/fetch.yaml --staging-root $S \
    --store-root $STORE --download-log $R/download.parquet --out $R/moves-add.yaml
```

**STOP**: maintainer reviews, approves, runs `apply_moves.py --manifest
$R/moves-add.yaml --log $R/moves-add.jsonl --execute`. Same for the monthly
file.

Gate: both installed; seconds per request recorded (sizes phase 2).

## Phase 1: repair the current store

### 1a. ERA5T audit (L2)

Read `expver` in every new-CDS file in the updated groups. Three plans, so
each fetch manifest holds only replacements, not the backfill. Submit each
as a job (header reads take minutes):

```bash
# monthly means 2022-2025 (2022 is the first new-CDS year)
sbatch --time=2:00:00 --output=logs/era5_audit_mon_%j.out --wrap "uv run scripts/plan_product.py \
    --product $P --store-root $STORE --out $R/audit-mon --fetch-out $R/fetch-mon.yaml \
    --group single-levels/monthly-means --group pressure-levels/monthly-means \
    --window 2022-01-01 2025-12-31 --check-expver"
# 1hr, the 7 variables held to 2025
sbatch --time=4:00:00 --output=logs/era5_audit_1hr_%j.out --wrap "uv run scripts/plan_product.py \
    --product $P --store-root $STORE --out $R/audit-1hr --fetch-out $R/fetch-1hr.yaml \
    --group single-levels/1hr --window 2023-01-01 2025-12-31 --check-expver \
    --variable 10m_u_component_of_wind --variable 10m_v_component_of_wind \
    --variable 2m_temperature --variable mean_sea_level_pressure \
    --variable sea_surface_temperature --variable surface_latent_heat_flux \
    --variable geopotential"
```

Expect (`$R/audit-*.md`):
- monthly: 44 `present_preliminary` (all 2025 files: Nov-Dec `0005`); 3
  `present_incomplete` (pressure-level 2022: `geopotential`,
  `specific_humidity`, `temperature` stop in September); the rest
  `present_ok`. Monthly variables that have no 2022 new-CDS file may show
  `missing` for some years: report them, don't fetch yet.
- 1hr: about 31 x 7 `present_preliminary` (December 2025); everything else
  `present_ok`.

Anything else (e.g. `present_unreadable`, ERA5T elsewhere): STOP and report.

### 1b. Fetch and replace

After the maintainer says go, download each fetch manifest as a job:

```bash
for f in mon 1hr; do
sbatch --time=1-00:00:00 --output=logs/era5_dl_${f}_%j.out --wrap "uv run scripts/download_product.py \
    --fetch $R/fetch-$f.yaml --staging-root $S --log $R/download-$f.parquet --workers 4 --execute"
done
```

Expect every status `downloaded`. A `content_bad` file (wrong steps, `0005`
still served, grid/units changed, final months differ in a year file) stays
as `.bad`: report it.

Plan the replacements (dry; quarantine live, install staged):

```bash
for f in mon 1hr; do
uv run scripts/plan_moves.py replace --fetch $R/fetch-$f.yaml --staging-root $S \
    --store-root $STORE --quarantine-root /proj/cmip6/tmp/quarantine \
    --out $R/moves-replace-$f.yaml
done
```

Expect every status `planned` (two moves per file). **STOP**: maintainer
reviews, approves, applies (`apply_moves.py --limit 2` first, then all).

### 1c. Rebuild the catalog

```bash
sbatch --cpus-per-task=8 --mem=16G --time=4:00:00 --output=logs/era5_catalog_%j.out --wrap "\
uv run scripts/build_catalog.py --manifest manifests/catalogs.yaml --product era5 \
    --out $R/catalog --jobs 8 && mkdir -p $R/catalog/checks && \
uv run scripts/check_catalog.py --catalog $R/catalog/whoi_era5.json \
    --previous /proj/cmip6/catalog/live/whoi_era5.json --products manifests/catalogs.yaml \
    --report $R/catalog/checks/whoi_era5.json"
uv run scripts/promote_catalog.py --name whoi_era5 --next $R/catalog \
    --report $R/catalog/checks/whoi_era5.json          # dry run
```

Expect every check ok and a dataset count equal to live. Before promoting,
copy the three live files (`whoi_era5.csv`, `whoi_era5_invalid.parquet`,
`whoi_era5.json`) to `$R/catalog/live-before/`. **STOP**: maintainer runs
promote with `--execute`.

Gate for 1a-1c: re-running the audits shows no `present_preliminary` and
no `present_incomplete`.

### 1c'. Bad and redundant files (set aside, not deleted)

`monthly-means/evaporation/x.nc`,
`single-levels/1hr/evaporation/1993-05-03_evaporation_corrupted.nc`, the 21
yearly 1hr files 2023-2025 (`<year>_<variable>.nc`, redundant with the
daily files). No move plan for loose files exists yet. Write the list (full
paths, sizes) to `$R/setaside.txt` and STOP; the maintainer decides the
tool (a `plan_moves.py quarantine` subcommand is proposed). Also
`era5/quarantine_2022_20260807T140218` (28 files): delete only after the
owner confirms (maintainer).

### 1d. Proposed deletion of the 1 deg and 6-hourly data

`single-levels/3hr`, `single-levels/6hr`, `pressure-levels/3hr`,
`pressure-levels/6hr`: 97,834 files, about 15.1 TB (`audit-findings.md`,
"Proposed deletions"). Waits on all of:
1. PI notice and deadline (draft in 4a; the maintainer sends it).
2. Globus pilot G-E1 (`audit-runbook.md` 6): confirms NCAR GDEX can
   re-supply 0.25 deg pressure levels if anyone needs them back. Needs the
   GDEX collection id in `manifests/globus.yaml` (don't guess it).
3. Tooling: whole-directory quarantine (`plan_moves.py relocate` comes
   close; it needs a scan and labels moves "native, not CMIP6").

Then: quarantine the four dirs (link + unlink, no extra space), drop the
groups from `era5.yaml` and their caveats from `manifests/catalogs.yaml`,
rebuild and promote the catalog (1c), and after a hold period the
maintainer deletes the quarantine dir. Every step is **STOP**.

## Phase 2: backfill to the newest final month (L3)

Batches, one job each, in this order. Use the monthly job script with
`PLAN_ARGS`; additions stay unapproved (`auto_install: none`), so the job
stops after planning the installs:

```bash
sbatch --export=ALL,PRODUCT=era5,STAMP=<stamp>,PLAN_ARGS="--window <start> <end> --group <group>" \
    slurm/update_product.sbatch
```

| # | Batch | `PLAN_ARGS` | Size |
|---|---|---|---|
| 1 | Monthly means 2026 | `--window 2026-01-01 2026-09-30 --group single-levels/monthly-means --group pressure-levels/monthly-means` | 44 files |
| 2 | 1hr 2026, all 33 variables | `--window 2026-01-01 2026-09-30 --group single-levels/1hr` | ~9k day files |
| 3 | 1hr 2022-11 to 2025, the 26 variables that stop in 2022 | `--window 2022-11-01 2022-12-31 --group single-levels/1hr`, then one job per year (`2023-01-01 2023-12-31`, 2024, 2025) | ~9.5k files, ~0.24 TB per year |

The planner only plans files that are missing, so batch 3 picks up just the
26 short variables (the other 7 are complete through 2025 after phase 1),
and variables that end 2022-12 get nothing for 2022. `PLAN_ARGS` must not
contain commas (`sbatch --export` splits on them). Before batch 2: the
maintainer decides whether 1hr `geopotential` (a constant field, ~23 GB a
year) is updated at all (if not, drop it from the group's variables first). Per batch: check `report.md` in the run dir,
then **STOP** for approval of `moves-add.yaml`, apply, then rebuild and
promote the catalog (1c). If phase 0 timing makes batch 3 longer than a few
weeks, report it; the fallback (GDEX over Globus into a separate tree) is
the maintainer's call.

Gate: `plan_product.py --window <final-12 months> <final>` shows no
`missing` in the updated groups.

## Phase 3: automate new releases (L4)

The job (`slurm/update_product.sbatch`, header has the details): plan the
newest window with `--check-expver`, download, check, install additions if
auto-approved, plan replacements (never applied by the job), rebuild, check
and promote the catalog, write `report.md`. Every month: ~1,000 new 1hr day
files, and the 44 current-year monthly-means files are replaced (reviewed).

1. 2026-12-08 and 2027-01-08: run by hand
   (`sbatch --export=ALL,PRODUCT=era5 slurm/update_product.sbatch`); after
   each, **STOP** for approval of additions and replacements, apply,
   rebuild/promote.
2. After two clean months: the maintainer sets `auto_install: additions` in
   `era5.yaml` (commit), and adds to `scrontab`:
   `0 6 8 * * cd <repo> && sbatch --export=ALL,PRODUCT=era5 slurm/update_product.sbatch`
3. Each month after: read `report.md`; replacements always wait for review.

Open (maintainer): service account for the job; quarantine retention
(grows ~3 GB a month from year-file replacements).

## Phase 4: separate ERA5T store (only if PIs want it)

4a. Draft (do not send) one PI message covering: the 1d deletion with a
deadline; whether they want ERA5T as a separate rolling collection (draft
in `audit-findings.md`, "ERA5T on the store"); 1hr `geopotential`. Attach
`docs/era5-variables.pdf`.

4b. If yes, design (decided 2026-11-18): its own tree and catalog
(`whoi_era5t`), never mixed into `era5/reanalysis`; a rolling window from the
newest final month to about 5 days ago; the updated groups' variables.
Code to write first (plan it with the maintainer):
- `manifests/products/era5t.yaml`: `expver: "0005"`, no final lag (needs a
  "latest available" end instead of `final_through`);
- expiry: quarantine ERA5T months once the final tree has them;
- a daily or weekly job;
- republication: ERA5T can be reissued (January 2025) with no flag on the
  CDS; detecting it means re-fetching the window and comparing.
