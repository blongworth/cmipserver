# To do

Open items as of 2026-11-15, after the non-CMIP6 audit (X1-X4) and the first
three non-CMIP6 catalogs (`era5`, `glorys12v1`, `soda3122`). Details and
numbers: `docs/audit-findings.md`. Nothing here moves, renames, or deletes
anything on `/proj/cmip6`; cleanup items are proposals that go through plan,
approval, apply (`docs/audit-runbook.md`). Tick items off and date them.

## Catalogs and site

- [x] **Copy the new catalogs to `/proj/cmip6/catalog/live`** (HPC, Brett;
  done 2026-11-15). `whoi_era5`, `whoi_glorys12v1` and `whoi_soda3122` (csv,
  `_invalid.parquet`, json) are in `live`.
- [x] **Write `scripts/promote_catalog.py`** (2026-11-20): dry run unless
  `--execute`; refuses without a passing check report newer than the build,
  or on a dataset drop over 5% vs `live` (`--allow-drop`); temp-and-rename
  copy, JSON last. Dry run against the mounted store checked.
- [ ] **Re-run the site summary and render** with every enabled catalog
  (`sbatch slurm/build_site.sbatch` now uses all enabled catalogs by default;
  summary checked locally 2026-11-17: five catalogs, 31,162 datasets), on HPC
  where the notebooks can execute. Check that
  Other holdings lists all 11 listed-only products with their citations.
- [ ] **Generate `site/data/holdings.json`** (file counts for Other holdings):
  `summarize_other.py --products manifests/catalogs.yaml --site-json
  site/data/holdings.json` on the X4 scans (`runs/2026-11-14_X4`), then commit.
- [ ] **Licences and citations** (`manifests/catalogs.yaml`, marked FILL IN or
  CONFIRM): licence for `soda3122`, `bran2020`, `hycom_gofs30/31`, `eccov5`,
  `prism`, `oras5`, `cfsr932`; confirm the draft citations and the ERA5 DOIs
  and licence text.
- [x] **Self-host plotly.js for the notebook figures** (2026-11-20). Quarto
  adds require.js and jQuery for any HTML cell output, and plotly adds
  plotly.js and MathJax, all from CDNs, which the CSP blocks. They are now in
  `site/vendor/` (`vendor.yml`, with the injected URLs as `aliases`), and the
  post-render step `scripts/localize_site_scripts.py` points the pages at
  them and fails the render if any other external script remains. Both
  notebooks executed locally draw their figures with the production CSP and
  no violations. Also: the blog listing no longer loads MathJax (`html-math-method:
  plain`), `catalog.qmd` loads `htl` from `vendor/`, and `infra/apache/cmip.conf`
  allows `data:` fonts (the OJS runtime's icon font). Installed on the VM
  with `infra/vm/setup.sh`, then rebuilt, published and pulled (2026-12-01).
- [ ] **Quickstart notebook: set `HDF5_USE_FILE_LOCKING=FALSE`** (and the
  synchronous Dask scheduler for multi-file datasets) in the setup cell, as
  `20crv3.ipynb` does; users on hydra hit "NetCDF: HDF error" otherwise
  (`docs/audit-findings.md`, "HDF5 file locking on VAST").
- [x] Show a product's `caveats` (and `open_kwargs`) on its dataset page
  (2026-11-20; rendered, not yet checked in a browser).
- [ ] Optional: `check_nc.py --deep` (reads the last time step of every file)
  on the catalogued products.
- [x] Fix the flaky `tests/test_checksums.py::test_select_and_hash`
  (2026-11-24: the sample now takes healthy files only, ranked by `rel_path`,
  so it no longer depends on the mount point or pytest's temp dir).

- [x] **Catalog the remaining generic products** (tooling done 2026-11-18:
  `exclude`, `time_dim`, `start`/`end` rules, repeated `--ncinfo`,
  `--include-disabled`, the dataset-dir collision check; manifest entries
  written). On HPC, per product in this order: `glorys12v1_statics`,
  `grep_monthly`, `glorys12v1_monthly`, `bran2020`, `grep_daily`,
  `hycom_gofs30`, `hycom_gofs31`, `eccov5`: build with `--include-disabled`, then
  `check_catalog.py --sample-datasets 10`. Gates: catalog + invalid rows = X4
  `.nc` count; invalid reasons are only damaged or excluded; check passes;
  datasets match `find_gaps.py`. Rebuild `glorys12v1` and `soda3122` and diff
  them against `live` (should be identical). Then enable, promote, render.
  Done 2026-11-20: all eight promoted to `live` and enabled (`bran2020`
  after opening all 14 datasets in a Slurm array); `glorys12v1` and
  `soda3122` rebuilt identical to `live`.
- [ ] Re-run the site summary and render with the 13 enabled catalogs
  (`sbatch slurm/build_site.sbatch`); check a HYCOM or ECCO dataset page
  shows the Notes block with the open options.
- [x] Decided 2026-11-18: catalog `eccov5` (alpha, no final V5 exists);
  keep `prism` listed (no coordinates, intake-esm cannot join it).
- [x] `eccov5`: the latlon one-step files load in date order with
  `decode_times=False` (HPC 2026-11-20).
- [x] HPC builds 2026-11-20: `glorys12v1_statics`, `grep_monthly`,
  `glorys12v1_monthly`, `bran2020`, `grep_daily` pass every gate.
- [x] `hycom_gofs30`, `hycom_gofs31` and `eccov5` load with their
  `open_kwargs` (HYCOM `tau`, ECCO lat-lon `months since`; HPC 2026-11-20).
- [ ] Repair proposals: move the complete nested ECCO `THETA_1992.nc` over
  the truncated one; quarantine HYCOM `1999/1992/` stray file.

- [x] **Build the store vocabulary on HPC** (live 2026-11-23;
  `docs/audit-runbook.md` 8b). All ERA5 variables matched the ECMWF
  database: by long name, `GRIB_paramId`, short name, or the
  `p<param>.<table>` names of GRIB1 parameters with no short name
  (`p71.162` = 162071), so no parameter ids are needed in `era5.yaml`.
- [ ] **Vocabulary in the build pipeline.** For now it is a by-hand step of
  catalog promotion (`docs/audit-runbook.md` 8, "Promoting a catalog").
  Make it part of the pipeline: run the vocabulary scan and build after each
  catalog build (`slurm/scan_var_attrs.sbatch` then
  `slurm/build_vocab.sbatch`, chained with `--dependency=afterok`), have
  `promote_catalog.py` promote the vocabulary with the catalogs, and fail
  promotion if `check_catalog.py --vocabulary` does not pass.
- [ ] **Parquet catalogs** (found 2026-11-23). intake-esm 2025.12.12 (current
  on PyPI and conda-forge) opens a JSON whose `catalog_file` is `.parquet`;
  writing Parquet and real list columns (`variable_id`) are merged upstream
  (intake/intake-esm #797, #802) but not released. Blocker: 2025.12.12 pins
  `polars<1.33`, so with our `polars>=2.0.0` uv resolves 2025.7.9 (CSV only),
  and users on a recent polars can't open Parquet; the open refactor (#800)
  moves to `polars>=1.34`. Plan: once a release lifts the cap, raise the
  `intake-esm` pin, time CSV against Parquet on the sample catalog, and have
  the build also write `whoi_<output>.parquet` plus its own JSON next to the
  CSV. Keep CSV as the published default until users can be told a minimum
  intake-esm version; `summarize_catalog.py`, `check_catalog.py`,
  `build_vocab.py` and the docs read `.csv` today.
- [ ] **ERA5 loads its data as coordinates** (found 2026-12-04, L2 catalog
  check). `variable_id` in `whoi_era5` is the CDS name (`geopotential`,
  `total_column_water_vapour`) but the file's variable is the short name
  (`z`, `tcwv`), so intake-esm keeps no data variables: `z` etc. come back as
  coordinates. Every ERA5 dataset is affected, and was when live was built
  (2026-11-15, before the `data_vars` check existed). The `reset_coords`
  snippet on the dataset page uses `variable_id`, so it doesn't help for
  ERA5. Until fixed, ERA5 promotes need `--accept-failed data_vars`. Fix options: a
  short-name column used as intake-esm's `variable_column_name`, or a
  documented per-product workaround (`ds.reset_coords(<short names>)`).
- [ ] **`variable_id` as a list column for multi-variable products** (found
  2026-11-24; GLORYS, GREP, HYCOM, SODA). The generic builder joins a file's
  variables with `,` (`so,thetao,zos`). intake-esm takes that as one variable
  name, so `search(variable_id="thetao")` finds nothing, a search on the
  joined string or a pattern loads no variables, and a dataset of several
  files loads its variables as coordinates (confirmed on HPC with
  `whoi_glorys12v1_monthly`). Interim (2026-11-24): `check_catalog.py` fails
  `data_vars` for these datasets, promoted with `promote_catalog.py
  --accept-failed data_vars`; the Catalog page ("Several variables per
  file"), the browse Python snippet and the dataset page give the
  `reset_coords` workaround. Fix: write `variable_id` as a list and open with
  `columns_with_iterables=["variable_id"]`. Tested on a synthetic catalog:
  plain search and loading work with intake-esm 2025.7.9 or 2025.12.12 and
  `polars<1.33` and `pandas<3`, not with polars 2 (`json_decode` needs a
  dtype) or pandas 3 (`.str` accessor on list values). Wait for the release
  in the Parquet item above (list columns are part of it), then switch, drop
  the workarounds and the `--accept-failed`, and check whether the JSON can
  carry `columns_with_iterables` so users need not pass it.

  Tested 2026-11-24 on a synthetic catalog (one dataset of two files, each
  holding `so`, `thetao`, `zos`):

  - intake-esm `main` (GitHub `bf6f91e`, 2026-11-11; `polars>=1.34`, no upper
    cap) with polars 2.1 and pandas 3.1: a Parquet catalog with a list column
    works with no extra argument (detected from the Parquet type); a CSV of
    lists works with `columns_with_iterables`. Search by product loads every
    variable as a data variable; `variable_id="thetao"` loads only `thetao`.
    Today's comma format stays broken on `main` too: the fix needs both the
    new intake-esm and our list column.
  - Older releases reading a list-column catalog:

    | intake-esm | Parquet | CSV list + `columns_with_iterables` |
    |---|---|---|
    | 2025.7.9, polars 2, pandas 3 | fails to open | fails to open (`json_decode` needs a dtype) |
    | 2025.12.12, polars 1.32, pandas 2 | works | works |
    | 2025.12.12, polars 1.32, pandas 3 | opens; variable search errors | same |
    | 2024.2.6, pandas 2 | fails to open (no Parquet support) | works |

    A CSV of lists opened without `columns_with_iterables` behaves like
    today's comma format on every version (no variables, no error).
    2025.7.9 with polars 2 is the newest release pip or uv installs next to a
    current polars, so it is probably the most common setup, and it opens
    neither format.

  Plan:
  1. Don't tell users to install from GitHub. Wait for the release and make
     it the documented minimum version.
  2. Then publish Parquet (list column, no extra argument on the new
     release) as the main catalog, and a CSV of lists with the documented
     `columns_with_iterables` for pandas 2 environments.
  3. Have `check_catalog.py` (and the Catalog page) name the minimum
     intake-esm version, with a clear message on older ones, since 2025.7.9
     with polars 2 fails with an obscure `json_decode` error.
  4. Optional, before the release: pin the build and check environment to
     the GitHub commit and pilot the list column on a real GLORYS catalog on
     HPC, without changing what users get.
- [ ] Vocabulary `nc_check`: optionally treat equivalent unit spellings
  (`psu` = `0.001`, `K` = `degK`) as a match, so only real unit differences
  are reported.
- [ ] **Vocabulary phase 2: concepts across products.** A curated
  `manifests/vocab/concepts.yaml` (label, synonyms, match rules on
  `standard_name` plus level, e.g. "sea surface temperature" =
  `sea_surface_temperature`, or `sea_water_potential_temperature` at the top
  level), a `whoi_cmip_concepts.csv` next to the vocabulary, and a concept
  picker on the site, so one search leads to the matching variable in each
  product.

- [x] **Browse page redesign** (2026-11-23): search box, collection chooser,
  filter chips, checkbox facets with counts ordered by use (variables and CF
  standard names from the store vocabulary; multi-variable datasets listed
  per variable), picks kept across searches, sticky Get data bar. Plain JS
  (`site/js/`), not OJS; same URLs, Python snippet and `urls.txt` as before
  (compared on synthetic data). **Check after the next HPC render** with the
  13 catalogs and `--vocab`: facet sizes, page load time, and that the
  Variables page's "Datasets" links open the right datasets.

## Data updates (needs a plan)

Found 2026-11-18: the plans cover a one-time fill and catalog rebuilds, not
getting new data into the store. Only the pieces below exist; the rest needs
planning in `docs/deploy-plan.md` and `docs/audit-runbook.md` first.

- [ ] **Decide the update policy per product**: which products get updates,
  how often (regular or on demand), who runs them. ERA5 decided 2026-11-18:
  monthly, final ERA5 only (`docs/audit-runbook.md`, "Updating ERA5").
- [ ] **Decide how often catalogs are checked and rebuilt** (regular or on
  demand, per product). Nothing in the docs assumes a nightly rebuild.
- [x] **ERA5 fetch path** (code done 2026-11-19, tested offline only): `cds`
  source in `era5.yaml`, `plan_product.py --window/--check-expver`,
  `download_product.py` with `cdsapi` (key in `~/.cdsapirc` only),
  `plan_moves.py install --auto-approve` / `replace`,
  `slurm/update_product.sbatch`. New files are new-CDS format
  (`valid_time`), like 2023 on; the catalog recipe already handles both.
- [ ] **ERA5 rollout** (`docs/audit-runbook.md`, "Updating ERA5"): L0 CDS
  account, licences, `~/.cdsapirc`, reachability from login/compute nodes;
  L1 one day + one monthly file; L2 ERA5T audit over 2022 on and reviewed
  replacement (44 monthly-means files for 2025, 1hr December 2025);
  L3 backfill (1hr from 2022-11/2023-01; 6hr pressure levels dropped
  2026-12-04, so the ~44k requests / ~2 TB estimate is high); L4 `scrontab` on the 8th, then
  `auto_install: additions` after two clean manual months.
- [ ] **ERA5 1hr `geopotential`**: a constant field (orography), ~23 GB/yr
  if updated daily. Keep it in the updated group, or drop it from updates.
- [ ] **ERA5 caveats on the site**: after the backfill, update `years` and
  `caveats` for `era5` in `manifests/catalogs.yaml` ("final ERA5 through
  <date>, updated monthly").
- [ ] **ERA5 from NCAR GDEX** (option, 2026-12-02): ds633.x over Globus
  (`source.kind: globus`, built). Pilot one file (runbook 6, ladder G-E1) and
  compare it with the CDS file; GDEX names, layout and variables differ, so
  the recommendation is a separate tree (`reanalysis/era5_gdex/`) with its own
  catalog entry, not mixed into `era5`. Decide before the ERA5 backfill (L3)
  whether bulk history comes from GDEX instead of ~44k CDS requests.
- [ ] **20CRv3 and other HTTPS products**: updating works by hand (raise
  `years`, `plan_product.py`, download, approve, apply), but files changed
  upstream are only reported (`present_differs`), never re-fetched.
- [ ] **CMIP6**: `check_esgf.py` and the repair path cover new versions and
  retractions of datasets already held. Built 2026-12-02:
  `plan_repairs.py --fetch-new-versions` (latest version of superseded
  datasets, added alongside) and `scripts/plan_additions.py` (new datasets
  from `core.yaml`). Still needed: requirements in `manifests/core.yaml`,
  and a decision on what happens to superseded versions once the new one is
  installed.
- [ ] **Generic products** (GLORYS, SODA): new files stay invalid until
  `check_nc.py` is re-run on them; make that a required update step.
  Proposal for scheduled rebuilds: a persistent ncinfo per tree
  (`/proj/cmip6/catalog/ncinfo/<tree>/`) and an incremental `check_nc.py`
  mode that reads only new paths or ones whose size or mtime changed.
- [ ] **Runbook section "Updating a product"** (`docs/audit-runbook.md`), once
  the above is decided: plan, download, approve, move, `check_nc` (generic),
  rebuild, check and promote, site news post.
- [ ] Then add the update loop to `docs/pipeline-flowchart.html` (not before).
- [ ] Quarantine growth: monthly-means year-file rewrites move ~3 GB a month
  to `/proj/cmip6/tmp/quarantine`; nothing clears it. Decide a retention.

## CMIP6 repairs (plan 2026-11-30; runbook 3b-7)

Numeric `1/` dirs are matched to ESGF by name and size and repaired in place
(tooling done 2026-11-30: `esgf.compare` version map and `local_dir`,
`plan_repairs` in-place paths and `version_unknown` reports,
`scripts/cmip6_issues.py`).

- [ ] Check whether `/proj/cmip6/tmp/cmip6/nc-file-list.txt` records sizes
  or versions (second source for the version map; were the empties ever
  non-empty?).
- [ ] Julian-calendar datasets (3,728 files): confirm their gaps are real.
- [x] ESGF `--index-url`: ORNL bridge
  `https://esgf-node.ornl.gov/esgf-1-5-bridge`, used from hydra login nodes
  and compute nodes (2026-11-30, runbook 4).
- [x] Problem register run (2026-11-30, job 439584; `audit-findings.md`
  "Problem register"). 124 of 129 empty-file datasets are all empty.
- [x] All-empty dirs are refilled from the latest ESGF version in place
  (`all_empty` map status; 2026-11-30).
- [ ] Deep-read and checksum the 169 `suspect` files (148 KACE-1-0-G).
- [x] `check_esgf.py` pilot `CESM2-WACCM` (2026-11-30): plan correct, but
  the 3 `Ofx` files 404 at UCAR with no replica (`audit-findings.md`, "ESGF
  pilot"). Empties left in place.
- [ ] Decide on the 3 CESM2-WACCM `Ofx` empties (no reachable copy): leave,
  or quarantine without a replacement.
- [x] `CAS-ESM2-0` repaired in place (2026-11-30): 33 empties re-downloaded,
  quarantined and replaced; `check_nc` 33/33 ok (`audit-findings.md`).
- [x] `whoi_cmip6` rebuilt, checked and promoted with the repaired
  CAS-ESM2-0 and SAM0-UNICON files, site rebuilt (2026-12-02). Post-repair
  ncinfo passed after the L4 ncinfo (last dir wins); no rescan needed.
- [x] `SAM0-UNICON` repaired (2026-11-30): 44 empties replaced, 71 missing
  files added (piControl `tasmax`, 1pctCO2 `sos`) via ORNL/ANL replicas;
  `check_nc` 14,623/14,623 ok (`audit-findings.md`).
- [x] `check_esgf.py --issues` on `EC-Earth3-CC` (2026-12-02).
- [ ] Next `check_esgf.py --issues`: the gap source_ids (`--issue-class
  missing`) and overlap source_ids (`--issue-class duplicated`), then the
  whole store (version map for every `1/` dir).
- [x] Commit the repair manifests from hydra (2026-12-03): CAS-ESM2-0,
  SAM0-UNICON, the CESM2-WACCM pilot and the EC-Earth3-CC batches
  (`manifests/repairs/2026-1*-*.yaml`, `manifests/moves/2026-1*-*.yaml`).
- [x] Replica URL fallback in `download_esgf` (built 2026-11-30, after the
  SAM0-UNICON batch failed on an unreachable SNU data node): `urls` in
  `esgf_files`, `mirrors` in redownload actions, tried in order, a host that
  can't connect is skipped for the rest of the run, `url` in the log.
- [ ] Checksums on a candidate set: bulk-event files, overlap and gap
  datasets, a 0.1% random sample.
- [x] `plan_repairs.py` → review → download to staging for the empty-file
  batches (CAS-ESM2-0 and SAM0-UNICON over HTTPS, EC-Earth3-CC over Globus;
  2026-11-30 to 2026-12-03).
- [x] Globus downloads into staging (built 2026-12-02; runbook 6, "Globus
  transfers"): `scripts/download_globus.py` (plan, login, submit, status,
  finalize), `src/whoi_cmip/globus.py`, `manifests/globus.yaml`,
  `slurm/finalize_globus.sbatch`; `globus:` URLs kept in
  `esgf_files.globus_urls` and `RepairAction.globus`.
- [ ] **Globus setup** (`manifests/globus.yaml`, runbook 6). Done
  2026-12-02: native app `client_id` (`whoi-cmip`); VAST destination
  (mapped collection, `/cmip6/tmp/staging`, writes owned by the signed-in
  account); the ORNL bridge returns `globus:` URLs in File records (ANL
  `eagle.alcf.anl.gov` and ORNL collections, ids in `globus.yaml`). Left:
  GDEX collection id and ds633.x terms.
- [x] Globus rollout ladder G0-G3 (runbook 6) and the EC-Earth3-CC repair
  over Globus: G0-G2b passed 2026-12-02, G3 (14,212 files) done 2026-12-03;
  all 14,378 placeholders replaced, `whoi_cmip6` promoted
  (`audit-findings.md`, "ESGF repair over Globus: EC-Earth3-CC"). For later
  batches, decide Globus or HTTPS from `plan` (files and GB per source
  collection).
- [ ] Clean up staging: the G1 trial copy in `/proj/cmip6/tmp/staging/g0`
  and the empty `CMIP/NCAR/CESM2-WACCM/` dirs left by the pilot.
- [ ] `plan_moves.py --verify`: print progress (hashing a large batch is
  silent for tens of minutes).
- [ ] Later: an unattended Globus identity (client credentials) for
  scheduled updates, with IT and HPC sign-off; the secret goes in a file
  only root can read on HPC, never the repo.
- [x] Empties replaced in place, with SAM0-UNICON's missing files (incl.
  the `tasmax` 9): CAS-ESM2-0, SAM0-UNICON (2026-11-30), EC-Earth3-CC
  (2026-12-03); 14,455 of 14,462 fixed, `whoi_cmip6` promoted. Left:
  CESM2-WACCM 3 (no copy), KACE-1-0-G 4 (after its label decision).
- [ ] Apply the gap batch (written approval per manifest, `--limit 2`
  first): missing files into `single` dirs (incl. GISS lig127k 3000-3099
  if on ESGF). `check_nc` on touched dirs, rebuild, check and promote
  `whoi_cmip6`.
- [ ] **Move native CESM out of `cmip6/`** (decision 2026-11-30; runbook
  7c): confirm the destination name (proposed `/proj/cmip6/data/cesm`),
  check the prefixes against the scan, plan with `plan_moves.py relocate`,
  approve, apply; `rmdir` the old dirs, rescan, rebuild `whoi_cmip6`;
  decide whether to list it on Other holdings.
- [ ] Then decide: `mixed` dirs' files not in the latest version
  (quarantine), upstream gaps (list on site), KACE/SAM0 labels, SAM0
  underscore names, stray `logs/`/`runs/` dirs, version dir
  renames.

## Cleanup proposals (need approval; nothing done)

Re-fetch from the source (repair plan):
- [ ] 36 damaged files: GREP daily 12 truncated, HYCOM 15 + 4 empty and 4
  truncated, ECCOv5 `THETA_1992.nc` (list in "X4 check_nc: 36 damaged files").
- [ ] BRAN2020: 3 files with wrong times (`south_salt_1999_330`,
  `north_temp_2000_085`, `north_temp_2003_229`).
- [ ] ERA5: pressure-level monthly means 2022 stop in September
  (`geopotential`, `specific_humidity`, `temperature`). (6hr
  `volumetric_soil_water_layer_4` `1998-11`: moot if the 6hr data is deleted.)
- [ ] ERA5: the 2022 monthly-means files of the 11 wave variables hold ERA5T
  (old-CDS, `expver` dim 1/5; L2 audit 2026-12-04). Left out of the L2 repair
  (maintainer, 2026-12-04); list in
  `updates/era5/2026-12-04_L2-audit/fetch-mon.full.yaml`.
- [ ] GREP daily gaps (longest 1999-06-26 to 2001-06-30), or list as incomplete.

Set aside after a checksum pass (quarantine, never delete):
- [ ] GLORYS12V1 monthly: 36 `_(1).nc` copies (about 46 GB).
- [ ] HYCOM: 363 files of `GOFS30/1993` copied to `GOFS31/global/1994` (1.05 TB).
- [ ] ERA5: `monthly-means/evaporation/x.nc`,
  `1hr/evaporation/1993-05-03_evaporation_corrupted.nc`, and the 21 yearly 1hr
  files for 2023-2025 (redundant with the daily files; catalog-invalid).
- [ ] `era5/quarantine_2022_20260807T140218` (28 files): delete once the owner
  confirms.
- [ ] Litter: `.DS_Store`, `._*`, `*.nc.lck`, `index.html` and `wget-log` under HYCOM.

Delete (need approval):
- [ ] ERA5 1 deg and 6-hourly sets: `single-levels/3hr`, `single-levels/6hr`,
  `pressure-levels/3hr`, `pressure-levels/6hr` (incl. `Z`); 97,834 files,
  ~15.1 TB. Decided 2026-12-04; `docs/audit-findings.md`, ERA5, "Proposed
  deletions".

Decide what to do with:
- [ ] `ORAS5` yearly `.tar.gz` archives (extract, and where, or leave listed).
- [ ] `cfsr932` (which files are the product; `.gz` and wget scripts).
- [ ] `emu` (leave under `ocean_reanalysis`, or move out of the data tree).

## Messages for Brett to send (drafts, not sent)

- [ ] The owner questions in `docs/audit-findings.md`, "Owners" (1-9), now
  including the ECCOv5 `THETA_1992.nc` question. Claude drafts; Brett sends.
- [ ] PI question: do users want ERA5T as a separate `era5t` collection?
  Draft in `docs/audit-findings.md`, ERA5, "ERA5T on the store".
