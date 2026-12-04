# Audit, repair and catalog runbook

Commands for the HPC steps, in order. Every data-touching script is
read-only or dry-run by default. Keep each level's outputs in
`runs/<date>_<level>/` (gitignored) so levels can be compared.

Record anything the runs turn up in `audit-findings.md`.

## Rollout ladder

| Level | Target | Where | Gate |
|---|---|---|---|
| L0 | `tests/` (`messy_store` fixture) | laptop / GHA | pytest green |
| L1 | one dataset dir | HPC login | outputs match `ls -l`, `ncdump -h`, `sha256sum` |
| L2 | one `source_id` | Slurm, 1 task | record error rate, files/s, memory; extrapolate |
| L3 | one odd top-level shard | Slurm, 1 task | odd paths reviewed, no new error classes |
| L4 | full store | Slurm array `%20` | — |

Set these in every new shell (an unset `$R` expands to `/scan` and fails):

```bash
export ROOT=/proj/cmip6/data/cmip6
export R=runs/$(date +%F)_L1     # _L2, _L3, ... for later levels
mkdir -p $R
```

Use that
root, not `/proj/cmip6`: shards are the top-level dirs under the root, and
`/proj/cmip6` would make `data/` one giant shard and scan `bin/`, `etc/`,
`var/` and `tmp/` too. Reanalysis (`/proj/cmip6/data/reanalysis`) is scanned
separately, only if needed. Do not scan the full store outside this root.

## HPC setup (once per account)

Install uv in your home directory (no admin rights, nothing global). If
`module avail uv` lists a module, `module load uv` instead.

```bash
curl -LsSf https://astral.sh/uv/install.sh | env UV_NO_MODIFY_PATH=1 sh   # -> ~/.local/bin/uv
cat >> ~/.bashrc <<'SH'
export PATH="$HOME/.local/bin:$PATH"
# If home quota is small, keep uv's cache and Pythons in project space:
# export UV_CACHE_DIR=<project space>/uv-cache
# export UV_PYTHON_INSTALL_DIR=<project space>/uv-python
export UV_LINK_MODE=copy   # cache and repo on different filesystems: copy, don't warn
SH
source ~/.bashrc && uv --version

git clone <repo url> whoi-cmip && cd whoi-cmip
uv sync          # login node: fetches Python 3.14 and packages into .venv
```

Run `uv sync` on a login node. Slurm jobs use `uv run --frozen` with the
`.venv` already built, so they don't need internet access for packages.

## 1. Scan (read-only)

```bash
uv run scripts/scan_holdings.py --root $ROOT --list-shards
uv run scripts/scan_holdings.py --root $ROOT --out $R/scan --shard CMIP/NCAR/CESM2/historical/r1i1p1f1/Amon/tas
uv run scripts/summarize_scan.py --scan $R/scan --out $R/inventory --csv
```

L4: `slurm/scan_holdings.sbatch` (see its header). `CMIP` is 92% of the files
and `CMIP/EC-Earth-Consortium` 60%, so split them over more tasks (each
shard is one task; the biggest left is about 106k files):

```bash
SPLIT="CMIP:CMIP/EC-Earth-Consortium"; args=(); IFS=: read -ra d <<< "$SPLIT"
for x in "${d[@]}"; do args+=(--split "$x"); done
uv run scripts/scan_holdings.py --root $ROOT --list-shards "${args[@]}"   # review
N=$(uv run scripts/scan_holdings.py --root $ROOT --list-shards "${args[@]}" | wc -l)
mkdir -p logs
sbatch --array=0-$((N - 1))%20 --export=ALL,ROOT=$ROOT,OUT=$PWD/$R/scan,SPLIT="$SPLIT" \
    slurm/scan_holdings.sbatch
```

Keep scan outputs and logs out of `$ROOT` (run `mkdir`/`sbatch` from the repo,
not from inside the store).

Cross-check the L4 totals against the old server's file lists
(`/proj/cmip6/tmp/cmip6/nc-file-list.txt`, `json-file-list.txt`). They stand in
for the unbuilt Solr export.

## 2. NetCDF check (read-only)

```bash
uv run scripts/check_nc.py --scan $R/scan --out $R/ncinfo --shard <tag> [--prefix <dir>] [--limit N] [--deep]
```

L4: `slurm/check_nc.sbatch` (`DEEP=1` reads the last time step of every file).
Output `nc_status`: ok / empty / not_hdf5_or_nc / truncated / header_error / read_error.

## 3. Gaps (offline)

```bash
uv run scripts/find_gaps.py --scan $R/scan --out $R/gaps    # no --core yet
```

`manifests/core.yaml` is empty until Brett writes it from the inventory
(`datasets.csv`, `partial_coverage`). Until then, time-chunk gaps and
`partial_coverage` still work; `core_gaps` is skipped. After it is filled in,
re-run with `--core manifests/core.yaml` (offline, from the existing scan).

## 3b. Problem register (offline)

One table of every CMIP6 problem (broken, missing, duplicated, mislabeled,
nonstandard names, misplaced, non-`.nc`, suspect bulk-event files), from the
scan, ncinfo and gap outputs. A hole between readable files that a broken
file was filling shows as `gap_hidden` (a wholly empty dataset, or empties at
either end of one, does not); a broken file with a readable same-named copy elsewhere names
it in `detail`.

```bash
uv run scripts/cmip6_issues.py --scan $R/scan --ncinfo $R/ncinfo --gaps $R/gaps \
    --out runs/$(date +%F)_repair0      # issues.parquet + issues.md
```

## 4. ESGF (DTN; needs outbound HTTPS)

**Numeric version dirs** (`.../gn/1/`, scan column `version_scheme` =
`numeric`). Decision (2026-11-30): match them to ESGF by file name and size,
treating the local version as unknown, and repair **in place** (same name,
same `1/` dir), so datasets stay in one dir and catalog ids don't change.
Bare-date dirs (`20201224`) match `v20201224` and are also repaired in place.
Renaming `1/` to `vYYYYMMDD` is a separate, later `reorg` decision.

- `esgf_version_map.parquet`: one row per numeric dir with the ESGF version
  most of its files match (`mapped_version`) and `status`: `single` (every
  matching file is in that version), `mixed` (files from more than one
  version, the likely cause of overlaps), `none` (nothing matches),
  `all_empty` (only 0-byte files: a placeholder dir, mapped to the latest
  ESGF version), `not_queried` (outside this run, e.g. a pilot).
- `plan_repairs` acts only on queried datasets: files and gaps elsewhere get
  no actions, so a pilot manifest covers the pilot only.
- Missing files (`esgf_missing_local`) are found for `single` and
  `all_empty` dirs only, and go into the same `1/` dir (`local_dir`). An
  `all_empty` dir is refilled from the latest version: same-named empties are
  re-downloaded, the rest of the version comes in as `missing_local`, and
  empties not in it are quarantined (`empty_not_in_latest`).
- A numeric-dir file that reads ok but differs in size or checksum from a
  version its dir doesn't map to alone is `report_only`
  (`version_unknown:...`), never re-downloaded. Empty and damaged files are
  re-downloaded from the dir's mapped version, else the latest.
- Pilot one small `--source-id` first (`CESM2-WACCM`: 3 empty files in
  numeric dirs) and check the `drs_rel_path` of each `redownload` ends in
  `/1/<name>`. Not `KACE-1-0-G`: its empties are `day` files in `Amon`
  dirs, and repairing them in place would keep the wrong label.

**Index URL** (tested 2026-11-30 from a laptop, not yet from hydra):
`https://esgf-node.ornl.gov/esgf-1-5-bridge`, ORNL's bridge from the
esg-search API to the US Globus index. The old LLNL esg-search URL
redirects there; `esgf-node.ornl.gov/esg-search/search` returns a web page,
not JSON. A test File query for CESM2-WACCM historical `Amon/tas` returned
every field `check_esgf` reads (size, SHA256 checksum, version, latest,
retracted, replica, data_node) and four copies (UCAR original; ORNL, ANL and
DIAS replicas), all reachable over HTTPS with Range support. The US index
and the European Solr indexes are not fully in sync: re-check
`dataset_not_on_esgf` results against a European index before trusting
them.

```bash
IDX=https://esgf-node.ornl.gov/esgf-1-5-bridge
uv run scripts/check_esgf.py --scan $R/scan --out $R/esgf --index-url $IDX --source-id CESM2
# only datasets with broken or missing files (problem register, 3b); prints
# progress every 10 datasets. Queries can take ~40 s each: Ctrl-C is safe,
# the cache is saved and a re-run skips what is done
uv run scripts/check_esgf.py --scan $R/scan --out $R/esgf --index-url $IDX \
    --issues $REG/issues.parquet --source-id CESM2-WACCM
uv run scripts/check_esgf.py --scan $R/scan --out $R/esgf --compare-only   # offline re-run
```

## 5. Checksums (candidate set only)

```bash
uv run scripts/verify_checksums.py select --scan $R/scan --ncinfo $R/ncinfo \
    --esgf $R/esgf/esgf_compare.parquet --issues <repair0>/issues.parquet \
    --out $R/checksums/candidates.parquet     # --issues adds the suspect files
```

Then `slurm/verify_checksums.sbatch` (see its header).

## 6. Repair plan → staging download

```bash
uv run scripts/plan_repairs.py --esgf $R/esgf --ncinfo $R/ncinfo \
    --checksums $R/checksums --gaps $R/gaps --out manifests/repairs/<date>.yaml
# review manifests/repairs/<date>.md
uv run scripts/download_esgf.py --repairs manifests/repairs/<date>.yaml \
    --staging-root /proj/cmip6/tmp/staging --log $R/download.parquet            # dry run
uv run scripts/download_esgf.py ... --execute
```

Over ~5 GB, submit the `--execute` step instead (same as for products;
re-submit to resume):

```bash
sbatch --export=ALL,REPAIRS=manifests/repairs/<date>.yaml,STAGING=/proj/cmip6/tmp/staging,LOG=$R/download.parquet \
    slurm/download_esgf.sbatch
```

Each redownload lists the original's URL and its ESGF replicas
(`mirrors`); `download_esgf` tries them in order, skips a host that can't
connect for the rest of the run, and logs the URL used (`url`). Every copy
is checked against the same ESGF checksum. A repairs manifest made before
2026-11-30 has no mirrors: re-run `check_esgf` (cache only) and
`plan_repairs`.

**Globus transfers (built 2026-12-02; not yet run on hydra).** Same
manifests, same staging, same verification and installs as HTTPS; Globus is
only the transport (`scripts/download_globus.py`, `src/whoi_cmip/globus.py`).
Use it for large batches (EC-Earth3-CC's 14,378 files), new versions and
new datasets. HTTPS (`download_esgf.py`) stays the fallback: files with no
Globus source, and small batches such as a pilot.

- Files go to `<staging>/<drs_rel_path>.part`, never into the data tree.
  `finalize` runs the HTTPS downloader's checks (ESGF checksum; size plus
  the content check for products) and renames each file to its name, or to
  `.bad`. Quarantine, install and rollback stay with `plan_moves.py
  repairs --verify` and `apply_moves.py` (section 7).
- Globus also checks each file against the ESGF checksum
  (`external_checksum`) and source against destination. `sync_level
  checksum`: resubmitting skips finished files. A file already in staging
  under its final name is never resent or overwritten.
- Sign-in is interactive (`login`: a URL to open, a code to paste). Tokens
  stay in the Globus SDK's storage under `~/.globus`. No tokens or client
  secrets in files, logs or the repo.
- `plan`, `submit` and `status` only call the API: login node. The transfer
  runs on Globus endpoints. `finalize` hashes every file: Slurm for large
  batches.

Sources, in order: the `globus:` URLs `check_esgf` now keeps from the index
(`globus_urls` in `esgf_files.parquet`, `globus` in repair actions), then
an HTTPS URL or mirror under a source's `https_prefix` in
`manifests/globus.yaml`. A repairs manifest made before 2026-12-02 has no
`globus` URLs: re-run `check_esgf` (cache only) and `plan_repairs`, or rely
on `https_prefix`.

Before the first transfer (fill in `manifests/globus.yaml`; don't guess):

1. Register a native app ("thick client") at app.globus.org and set
   `client_id` (not a secret).
2. VAST collection: `destination.id`, the collection path of
   `/proj/cmip6/tmp/staging` (`collection_path`), whether it is a GCS v5
   mapped collection (`data_access`), and whether it needs high-assurance
   sign-in. Check that your identity can write to staging, that files land
   owned by the account that runs `apply_moves.py`, and that staging is on
   the same filesystem as the data tree, so installs stay link + unlink.
3. ESGF: check the cached index JSON for `globus:` URLs
   (`esgf_cache.parquet`). For nodes without them, the collection id and the
   `https_prefix` to `path_prefix` mapping, checked on one file on both sides.
4. GDEX: collection id and the access terms for ds633.x.

```bash
G="--repairs manifests/repairs/<date>.yaml --staging-root /proj/cmip6/tmp/staging"
uv run scripts/download_globus.py login
uv run scripts/download_globus.py plan $G --https-out manifests/repairs/<date>-https.yaml
# review: files and GB per source collection, the HTTPS remainder and why
uv run scripts/download_globus.py submit $G --tasks $R/globus_tasks.parquet --execute
uv run scripts/download_globus.py status --tasks $R/globus_tasks.parquet
# all tasks SUCCEEDED or FAILED (finalize refuses while one runs):
uv run scripts/download_globus.py finalize $G --tasks $R/globus_tasks.parquet --log $R/download.parquet
# large batches: check status first, then
sbatch --export=ALL,MANIFEST_ARG=--repairs,MANIFEST=manifests/repairs/<date>.yaml,STAGING=/proj/cmip6/tmp/staging,LOG=$R/download.parquet \
    slurm/finalize_globus.sbatch
# the HTTPS remainder, if any, as usual:
uv run scripts/download_esgf.py --repairs manifests/repairs/<date>-https.yaml ...
```

A failed task leaves files without a `.part` or with a partial one; resubmit
(`submit` again: done files are skipped), then `finalize` again. Files that
fail `finalize` stay as `.bad`, as with HTTPS.

Rollout ladder (outputs in `runs/<date>_G*`; record results in
`audit-findings.md`):

| Level | Target | Gate |
|---|---|---|
| G0 | `plan` on a pending repairs manifest; Globus ls of source and destination | every item mapped or in the remainder with a reason |
| G1 | one ESGF file that already has an HTTPS copy, into a scratch dir under staging | `downloaded`; sha256 equals ESGF's and the HTTPS copy; mtime and owner as expected |
| G2 | one pending repair dataset | `finalize` all ok; `plan_moves.py repairs --verify` passes; `apply_moves.py --limit 2` |
| G3 | EC-Earth3-CC | resubmit after an interruption skips done files; Slurm `finalize`; `check_nc` on touched dirs |
| G-E1 | one GDEX ERA5 file | compare with the store's CDS file for the same variable and month (names, grid, values), then decide the layout |

**New versions and new datasets** (both write repairs manifests and go
through the same download and section 7 install):

- `plan_repairs.py --fetch-new-versions`: every file of the latest ESGF
  version of each superseded dataset, into its own `v<date>` dir (reason
  `new_version`). Adds files only; what happens to the old version is a
  separate decision.
- `scripts/plan_additions.py --core manifests/core.yaml --scan $R/scan
  --index-url $IDX --work $R/additions --out manifests/repairs/<date>-additions.yaml`:
  datasets that match `core.yaml` and that the store doesn't hold in any
  version. It takes the newest usable version (reason `new_dataset`).
  Needs requirements in `core.yaml` (empty today).

## 7. Moves (written approval required)

```bash
uv run scripts/plan_moves.py repairs --repairs manifests/repairs/<date>.yaml \
    --staging-root /proj/cmip6/tmp/staging --quarantine-root /proj/cmip6/tmp/quarantine \
    --store-root /proj/cmip6/data --drs-root /proj/cmip6/data/cmip6 --verify \
    --out manifests/moves/<date>-repairs.yaml
uv run scripts/apply_moves.py --manifest manifests/moves/<date>-repairs.yaml --log $R/moves.jsonl
# Brett: set approved_by / approved_on in the YAML, then
uv run scripts/apply_moves.py ... --execute --limit 2     # one dataset first
uv run scripts/rollback_moves.py --log $R/moves.jsonl     # dry run; --execute to undo
```

Create the quarantine dir once before the first repair move
(`mkdir /proj/cmip6/tmp/quarantine`; a data-store write, run as Brett's
account). Quarantined files land at `<quarantine>/<path relative to
/proj/cmip6/data>`.

Moves use `link` + `unlink`, so they never overwrite and need the same
filesystem. Keep the move log; rollback replays it. If a run stops on an
error (e.g. permission denied on unlink), fix the cause and re-run the same
`apply_moves.py` command: it settles the stopped move from the filesystem and
the logged inode, and reports, rather than touches, any file at `dst` that
isn't the one being moved.

## 7b. Reorg of non-DRS files (written approval required)

Moves files that `drs_status` flags as not in their DRS location to
`<drs-root>/<expected path>`. Needs no ESGF or staging. Same approval,
`--limit` and rollback flow as step 7; rehearse rollback first.

```bash
uv run scripts/plan_moves.py reorg --scan $R/scan --ncinfo $R/ncinfo \
    --drs-root /proj/cmip6/data/cmip6 --out manifests/moves/<date>-reorg.yaml
# Brett: set approved_by / approved_on, then
uv run scripts/apply_moves.py --manifest manifests/moves/<date>-reorg.yaml --log $R/moves.jsonl
uv run scripts/apply_moves.py ... --execute --limit 2
```

Rescan after the moves so `--ncinfo` and the catalog match the final paths.

## 7c. Relocate non-CMIP6 trees out of `cmip6/` (written approval required)

Moves whole subtrees (every file and symlink, same relative layout) to a new
root next to `data/cmip6`. A subtree that holds any valid CMIP6 file
(`drs_status` ok) is refused whole (`prefix_has_cmip6`). First use: native
CESM output (decision 2026-11-30). Check the prefixes first: every
`bad_filename` dir under `CMIP/NCAR` should be one of them.

```bash
S=runs/2026-11-12_L4/scan; D=$(date +%F)
uv run python -c "
import polars as pl
h = pl.scan_parquet('$S/holdings_*.parquet').filter(pl.col('rel_path').str.starts_with('CMIP/NCAR/'))
print(h.with_columns(top=pl.col('rel_path').str.split('/').list.slice(0, 3).list.join('/'))
      .group_by('top', 'drs_status').len().sort('top').collect())"
uv run scripts/plan_moves.py relocate --scan $S \
    --prefix CMIP/NCAR/LENS --prefix CMIP/NCAR/CESM_HR --prefix CMIP/NCAR/CESM2-LE \
    --dst-root /proj/cmip6/data/cesm --out manifests/moves/$D-cesm.yaml
# review the .parquet report (all planned); Brett sets approved_by / approved_on
uv run scripts/apply_moves.py --manifest manifests/moves/$D-cesm.yaml --log runs/${D}_cesm/moves.jsonl
uv run scripts/apply_moves.py ... --execute --limit 2     # then the rest
```

Afterwards: `rmdir` the emptied source dirs (deepest first; refuses if not
empty), rescan the CMIP6 tree, rebuild `whoi_cmip6` (its invalid list loses
the moved `bad_filename` rows; datasets unchanged), and add the new tree to
`site/holdings.qmd` (a `listed:` entry) if it is offered to users.

## 8. Catalog

```bash
uv run scripts/build_catalog.py --drs-root /proj/cmip6/data/cmip6 --root /proj/cmip6/data/cmip6/CMIP/NCAR/CESM2 \
    --ncinfo $R/ncinfo --out $R/catalog
uv run scripts/check_catalog.py --catalog $R/catalog/whoi_cmip6.json --report $R/catalog/check.json
uv run scripts/summarize_catalog.py --catalog $R/catalog/whoi_cmip6.csv --out site/data
```

### Promoting a catalog to `live`

After `check_catalog.py --report` (section "Non-CMIP6 trees", steps 5-6):

1. `scripts/promote_catalog.py` (dry run, then `--execute`). It refuses
   unless every check passed. Multi-variable products (GLORYS, GREP, HYCOM,
   SODA) fail `data_vars` (variables load as coordinates; `docs/todo.md`):
   promote them with `--accept-failed data_vars`, after checking that
   `data_vars` is the only failure.
2. Rebuild the store vocabulary (8b), by hand for now:
   `slurm/scan_var_attrs.sbatch` for the promoted catalog (only new
   variables are opened), then `slurm/build_vocab.sbatch`. Review the report
   and promote `whoi_cmip_vocabulary.csv` (hidden temp name in `live`, then
   rename). Skip only if the catalog gained no new variables. Without it the
   new variables have no definition on the site (`summarize_catalog.py`
   prints "N datasets have no vocabulary entry").
3. Rebuild the site: `sbatch slurm/build_site.sbatch`.

```bash
L=/proj/cmip6/catalog/live; C=whoi_glorys12v1; REP=$R/check_glorys12v1.json
uv run scripts/promote_catalog.py --name $C --report $REP --accept-failed data_vars
uv run scripts/promote_catalog.py --name $C --report $REP --accept-failed data_vars --execute
i=$(uv run scripts/enabled_catalogs.py | grep -nx $C | cut -d: -f1)
J=$(sbatch --parsable --array=$((i - 1)) --export=ALL,OUT=$PWD/runs/vocab \
    slurm/scan_var_attrs.sbatch)
sbatch --dependency=afterok:$J \
    --export=ALL,VAR_ATTRS=$PWD/runs/vocab,OUT=$PWD/runs/$(date +%F)_vocab \
    slurm/build_vocab.sbatch
# review runs/<date>_vocab/whoi_cmip_vocabulary_report.json, then
V=runs/$(date +%F)_vocab/whoi_cmip_vocabulary.csv
cp $V $L/.whoi_cmip_vocabulary.csv.tmp && mv $L/.whoi_cmip_vocabulary.csv.tmp $L/whoi_cmip_vocabulary.csv
sbatch slurm/build_site.sbatch
```

## 8b. Store vocabulary

`whoi_cmip_vocabulary.csv` defines every catalogued variable (long name, CF
standard name, units, description). It ships next to the catalogs in
`catalog/live` (`src/whoi_cmip/vocab.py`). Definitions come from
the official vocabulary where there is one (CMIP6 CMOR tables, ECMWF
parameter database), else from the NetCDF attributes of one sampled file per
variable key. The official vocabularies are committed snapshots in
`vocab/sources/` (`SOURCES.yaml`: URL, version, fetch date), so HPC needs no
network.

```bash
# refresh the snapshots (needs network; not on HPC). Dry run, then --write;
# commit vocab/sources/ and note the versions in the commit message
uv run scripts/fetch_vocab_sources.py
uv run scripts/fetch_vocab_sources.py --write   # --cmor-tag 6.9.33 --cf-version 95

# headers of one file per variable key, one array task per live catalog.
# Keep runs/vocab between runs: only new variables are opened.
N=$(uv run scripts/enabled_catalogs.py | wc -l)
J=$(sbatch --parsable --array=0-$((N - 1)) --export=ALL,OUT=$PWD/runs/vocab \
    slurm/scan_var_attrs.sbatch)
sbatch --dependency=afterok:$J \
    --export=ALL,VAR_ATTRS=$PWD/runs/vocab,OUT=$PWD/runs/$(date +%F)_vocab \
    slurm/build_vocab.sbatch
```

Review `runs/<date>_vocab/whoi_cmip_vocabulary_report.json`. Its lists:

- `undefined`: no long name or standard name.
- `nc_check`: files whose units differ from the official definition.
- `ecmwf_unmatched`: ERA5 variables not found in the ECMWF database
  (matched by `GRIB_paramId`, a `p<param>.<table>` name, long name, then
  short name; `ecmwf_matched_by` counts each).
- `unknown_standard_names`: standard names not in the CF table.
- `attr_conflicts`: a variable's attributes differ between its sampled files.
- `scan_errors`: sampled files that did not open.

Nothing is fixed; record real problems in `docs/audit-findings.md`. Then
promote by hand like a catalog (copy to a hidden temp name in `live`, then
rename). `slurm/build_site.sbatch` picks it up from `live`. Rebuild it after
promoting a catalog with new variables (section 8, "Promoting a catalog"). `check_catalog.py --vocabulary
<csv>` checks one catalog is covered.

## Adding a reanalysis product

A product is a YAML manifest, `manifests/products/<product>.yaml` (what to
fetch: source, groups of files, variables, years, expected units). Files keep
the provider's layout under `/proj/cmip6/data/reanalysis/<product>/` (or a
`path_template`, for API-only products). Example: `20crv3.yaml`.

Runs on an HPC login node (outbound HTTPS, `/proj/cmip6` mounted). Check
once per node: `curl -sI https://downloads.psl.noaa.gov/ | head -1` should
print an HTTP status line, not a reset. **Downloads over 5 GB run as a Slurm
job**; smaller ones run interactively in `tmux` (`download_product.py` prints a
note when a fetch is over the limit).

```bash
tmux new -s 20crv3            # detach: Ctrl-b d   reattach: tmux attach -t 20crv3
D=$(date +%F); R=runs/${D}_20crv3; F=manifests/fetch/${D}-20crv3.yaml
STORE=/proj/cmip6/data; STAGING=/proj/cmip6/tmp/staging

# 1. Plan (read-only: one listing per dir, a HEAD per file, stat of the store).
#    Ladder L1 first: one small group (prmsl, 0.32 GB).
uv run scripts/plan_product.py --product manifests/products/20crv3.yaml \
    --store-root $STORE --out $R/plan --fetch-out $F --group Monthlies/miscSI-MO
# review $R/plan.md: verdict new / partial / complete / possible_duplicate

# 2. Download into staging. Dry run first, always on the login node:
uv run scripts/download_product.py --fetch $F --staging-root $STAGING --log $R/download-dry.parquet
#    <= 5 GB: run it here
uv run scripts/download_product.py --fetch $F --staging-root $STAGING --log $R/download.parquet --execute
#    > 5 GB: submit instead (resubmit to resume after a timeout)
mkdir -p logs
sbatch --export=ALL,FETCH=$F,STAGING=$STAGING,LOG=$R/download.parquet slurm/download_product.sbatch
squeue --me; tail -f logs/download_product_<jobid>.out

# 3. Plan the install (writes an UNAPPROVED move manifest; touches no data)
uv run scripts/plan_moves.py install --fetch $F --staging-root $STAGING \
    --store-root $STORE --out manifests/moves/${D}-20crv3.yaml
# Brett: review, set approved_by / approved_on, then (dry run, then --execute)
uv run scripts/apply_moves.py --manifest manifests/moves/${D}-20crv3.yaml --log $R/moves.jsonl
uv run scripts/apply_moves.py --manifest manifests/moves/${D}-20crv3.yaml --log $R/moves.jsonl --execute
# undo: uv run scripts/rollback_moves.py --log $R/moves.jsonl --execute

# 4. Confirm: same plan command as step 1 -> "verdict: complete"
# first install only: set enabled: true for 20crv3 in manifests/catalogs.yaml
uv run scripts/build_catalog.py --manifest manifests/catalogs.yaml --product 20crv3 --out catalog/next
```

Before the first Slurm download, check that compute nodes can reach the source
(the job also checks, and fails fast if not):
`srun --pty curl -sI https://downloads.psl.noaa.gov/ | head -1`. If they
can't, ask whether there is a transfer partition (`sinfo -s`).

- Files already in the store are never planned. `present_differs` (size
  differs, or upstream is newer) is report-only; replacing a file is a
  separate, reviewed quarantine-and-install step.
- `possible_duplicate` needs `--scan` (an existing holdings scan, or a scan of
  `reanalysis/` only, never a new full-store scan). It lists same-named files
  elsewhere in the store. Resolve them before downloading.
- PSL publishes no checksums. A download is accepted only if it matches the
  exact size from HEAD, opens as NetCDF, holds the expected variable (and
  units, if listed), and its time axis is inside the year in its name.
  Failures stay in staging as `.bad`. sha256 is logged.
- Downloads get the upstream Last-Modified as their mtime, and the install
  (hard link) keeps it. That is how a later plan detects upstream changes.
- Staging is `/proj/cmip6/tmp/staging`: same filesystem as the data (install
  moves are `link` + `unlink`), outside `/proj/cmip6/data`. The download
  scripts refuse a staging root inside or above `/proj/cmip6/data`.

**Products on a Globus collection** (e.g. NCAR GDEX): set `source: {kind:
globus, base_url: globus://<key>/<path>/}`, where `<key>` is a source in
`manifests/globus.yaml`. `plan_product.py` then lists each directory with
Globus ls, which gives exact sizes and mtimes (no HEAD), and writes
`globus://` URLs to the fetch manifest. Download with `download_globus.py
--fetch` (section 6, "Globus transfers"); `download_product.py` refuses
`globus://` items. Install and confirm as above. ERA5 from GDEX waits on
rollout level G-E1 (its files are not in the CDS layout of the `era5`
tree).

## Updating ERA5

Decision (2026-11-18): ERA5 is updated monthly from the Copernicus Climate
Data Store (CDS), **final ERA5 only**. Kept current: `single-levels/1hr` (33
variables) and the monthly means (single and pressure levels). The 1 deg
3hr/6hr groups, 6hr single and pressure levels and daily latent heat flux are
frozen history; updates to `pressure-levels/6hr` stopped 2026-12-04, and the
1 deg and 6hr groups are proposed for deletion (`docs/audit-findings.md`,
ERA5, "Proposed deletions"). Groups with a `cds` block in
`manifests/products/era5.yaml` are the ones updated.

How the source updates (CDS dataset pages, checked 2026-11-18):

| CDS dataset | Updated | Latency |
|---|---|---|
| `reanalysis-era5-single-levels`, `reanalysis-era5-pressure-levels` (hourly) | daily | ~5 days (ERA5T) |
| `reanalysis-era5-*-monthly-means` | monthly | ~6th of the next month |

Data under ~3 months old is ERA5T (`expver` `0005`). The CDS overwrites it
with final ERA5 (`expver` `0001`) 2-3 months after the month, and the two
can differ (2021-09 to 2021-12 globally, 2024-07 to 2024-11 over the Alps).
So a month is planned only once it is `final_lag_months` (3) old, and every
downloaded time step must be `0001`. ERA5T never goes into
`era5/reanalysis`; if it is wanted, it gets its own product and catalog
(`era5t`, a rolling window), as CEDA and DKRZ do.

**One-time setup (ladder L0).** A CDS account; accept the licence of each of
the four datasets on its CDS page (Download tab); put the API key in
`~/.cdsapirc` (mode 600), never in the repo, a log or a job script. Check
the login and compute nodes reach the CDS:
`curl -sI https://cds.climate.copernicus.eu/ | head -1` (and with `srun --pty`).
If compute nodes can't, run the download step on a login node in `tmux`.

**What one run does** (`slurm/update_product.sbatch`, `PRODUCT=era5`;
outputs in `/proj/cmip6/updates/era5/<date>/`, downloads in
`/proj/cmip6/tmp/staging/era5/<date>/`, a new staging dir per run):

1. `plan_product.py` (no network): every file of the `cds` groups in the
   window (default: the 12 months up to the newest final month) is
   `missing`, `present_ok`, `present_incomplete` (a monthly-means year file
   with fewer months than are now final), `present_preliminary` (holds
   ERA5T, with `--check-expver`) or `present_unreadable` (report only).
   One fetch manifest; `replaces: true` marks the last two.
2. `download_product.py --execute --workers 4`: one CDS request per file,
   one variable per request. Each file must have exactly the expected time
   steps, `expver` `0001` everywhere, and the same variable name, units,
   grid and levels as a reference file already on the store (the replaced
   file, or the newest one of that variable). A year file that replaces an
   older one must keep the months the old one held as final unchanged.
   Failures stay in staging as `.bad`.
3. Additions: `plan_moves.py install --auto-approve`. Approved only if the
   product has `auto_install: additions`, every addition is planned (no
   collision) and the download log is clean; then `apply_moves.py
   --execute`. Otherwise the manifest stays unapproved for review.
4. Replacements: `plan_moves.py replace` writes an **unapproved** manifest:
   the live file goes to `/proj/cmip6/tmp/quarantine/<stamp>/...` (kept),
   the staged file takes its path. Review, set `approved_by` /
   `approved_on`, apply by hand, then rebuild the catalog (step 5).
5. If anything was installed: `build_catalog.py --product era5` into the run
   dir, `check_catalog.py --previous` against live, then
   `promote_catalog.py --execute` (the old live files are copied to the
   run's `catalog/live-before/` first). The site render stays manual.
6. `report.md` in the run dir: files planned, download result, approvals,
   replacements waiting, whether the catalog was promoted.

Nothing is deleted and no file is overwritten in place: downloads and
installs refuse an existing destination.

```bash
cd <repo>; mkdir -p logs
# by hand (dry run of each step first, as for any product):
R=/proj/cmip6/updates/era5/$(date -u +%F); S=/proj/cmip6/tmp/staging/era5/$(date -u +%F)
uv run scripts/plan_product.py --product manifests/products/era5.yaml \
    --store-root /proj/cmip6/data --out $R/plan --fetch-out $R/fetch.yaml --check-expver
uv run scripts/download_product.py --fetch $R/fetch.yaml --staging-root $S \
    --log $R/download-dry.parquet
# the whole run as a job (resubmit with the same STAMP to resume):
sbatch --export=ALL,PRODUCT=era5 slurm/update_product.sbatch
sbatch --export=ALL,PRODUCT=era5,STAMP=2026-12-08 slurm/update_product.sbatch
```

Rollout ladder:

| Level | What | Gate |
|---|---|---|
| L0 | setup above | `curl` reaches the CDS from where the download runs |
| L1 | one day (`--group single-levels/1hr --variable 2m_temperature --window 2026-01-01 2026-01-01`) and one 2026 monthly-means file; install by hand | checks pass; header matches the 2025 neighbor |
| L2 | ERA5T audit: `--window 2022-01-01 <final> --check-expver` (every new-CDS file, not just the job's window); replace the ERA5T files (reviewed) | replacements applied; audit shows no `present_preliminary` |
| L3 | backfill by group and year with `PLAN_ARGS="--window ... --group ..."` (about 44k requests, ~2 TB), approvals by hand | catalog check passes after each batch |
| L4 | `scrontab` on the 8th of each month (`0 6 8 * *`); set `auto_install: additions` after two clean manual months | monthly `report.md` |

The replace path can also fix the known gaps in updated groups (pressure-level
monthly means 2022 stop in September: the 2022 year file).

## Non-CMIP6 trees

`/proj/cmip6/data/{era5,ocean_reanalysis,cmems,prism}`: inventoried, audited
and catalogued **in place** (no moves; reorg ideas go to `audit-findings.md`
as proposals). Results: `audit-findings.md`, "Non-CMIP6 holdings". Never scan
with a root above one tree (`data/cmip6` must not be walked again).

Ladder (outputs in `runs/<date>_X<level>/`):

| Level | Target | Gate |
|---|---|---|
| X1 | `prism/netcdf/monthly`, `era5/reanalysis/single-levels/monthly-means/2m_temperature` | counts and bytes equal `ls -l`; ncinfo matches the header |
| X2 | `ocean_reanalysis/bran2020` as one Slurm task | record files/s and RSS; extrapolate |
| X3 | odd shards: `emu`, `cfsr932`, `ECCOv5`, `ORAS5`, `era5/quarantine_*`, `era5/download-scripts`, `prism/bil` | no new error classes |
| X4 | all four trees, Slurm arrays | — |

```bash
D=/proj/cmip6/data; R=runs/$(date +%F)_X4; mkdir -p $R
for T in era5 ocean_reanalysis cmems prism; do
  uv run scripts/scan_holdings.py --root $D/$T --list-shards; done
# era5: split so shards are products; split further if one is slow
uv run scripts/scan_holdings.py --root $D/era5 --list-shards \
    --split reanalysis --split reanalysis/single-levels --split reanalysis/pressure-levels

# 1. scan (stat only): one scan dir per tree
uv run scripts/scan_holdings.py --root $D/prism --out $R/scan_prism --shard netcdf/monthly
#    arrays: slurm/scan_holdings.sbatch with ROOT=$D/<tree>, OUT=$R/scan_<tree>
#    (and SPLIT="reanalysis:reanalysis/single-levels:reanalysis/pressure-levels" for era5)

# 2. inventory per product (tree/first --depth dirs), duplicates, owners
uv run scripts/summarize_other.py --scan $R/scan_era5 --scan $R/scan_ocean_reanalysis \
    --scan $R/scan_cmems --scan $R/scan_prism --depth era5=3 --out $R/inventory \
    --products manifests/catalogs.yaml --site-json site/data/holdings.json
#    (holdings.json: counts and TB for the site's Other holdings page; commit it)

# 3. headers (read-only opens): data_vars, time axis, generic attrs
uv run scripts/check_nc.py --scan $R/scan_<tree> --out $R/ncinfo_<tree> --shard <tag> [--deep]
#    arrays: slurm/check_nc.sbatch with SCAN=$R/scan_<tree>

# 4. gaps from headers (dataset = dir with year dirs folded to *, + data_vars)
uv run scripts/find_gaps.py --ncinfo $R/ncinfo_<tree> --out $R/gaps_<tree>

# 5. catalogs: try a disabled product first (--include-disabled, with
#    --product only); repeat --ncinfo for every tree. Enable it in
#    manifests/catalogs.yaml once the build and check pass.
uv run scripts/build_catalog.py --manifest manifests/catalogs.yaml --product bran2020 \
    --include-disabled --ncinfo $R/ncinfo_ocean_reanalysis --ncinfo $R/ncinfo_cmems \
    --ncinfo $R/ncinfo_prism --out catalog/next
uv run scripts/check_catalog.py --catalog catalog/next/whoi_bran2020.json --sample-datasets 10 \
    --previous catalog/live/whoi_bran2020.json --products manifests/catalogs.yaml \
    --report $R/check_bran2020.json
# 6. promote next -> live (dry run first; refuses without a passing report;
#    multi-variable products: add --accept-failed data_vars, section 8)
uv run scripts/promote_catalog.py --name whoi_bran2020 --report $R/check_bran2020.json
uv run scripts/promote_catalog.py --name whoi_bran2020 --report $R/check_bran2020.json --execute
#    Slurm: NCINFO=$R/ncinfo_ocean_reanalysis:$R/ncinfo_cmems:$R/ncinfo_prism,
#    PRODUCT=bran2020, INCLUDE_DISABLED=1 (slurm/build_catalog.sbatch)
uv run scripts/build_catalog.py --manifest manifests/catalogs.yaml --product era5 --out catalog/next
```

- Generic products (`builder: generic`) open nothing at build time: they join
  the crawl to the ncinfo parquet **by absolute path**, so scan, `check_nc`
  and build must use the same mount prefix (`/proj/cmip6` on HPC, not
  `~/mnt/cmip6`). A file with no ncinfo row is invalid
  (`no ncinfo row: run check_nc`), so new files appear after the next
  `check_nc.py` run.
- Invariant per product: catalog rows + `<output>_invalid.parquet` rows =
  `.nc` files under the product root.
- `frequency`/`level` come from `rules` in `catalogs.yaml` (each facet from
  the first matching rule that sets it), else from the time step in the
  headers (`unknown` for one single-step file, `fx` with no time axis).
- `time_range` comes from the header time. If that does not decode to a date
  (PRISM has no time coordinate; ECCO latlon times have no units), a rule
  whose `match` has named groups `start` and `end` supplies it from the path
  (`(?P<start>(?P<end>\d{8}))` for one date per file); else it is null.
- One dataset id (`master_id`) must not span two directories (year dirs are
  folded to `*`): intake-esm would merge them (HYCOM `analysis/` with the
  year dirs). The build fails for that product and names the dirs; add a
  `level` rule.
- `exclude` entries (`{match, reason}`) put files in the invalid list as
  `excluded: <reason>` (duplicate copies, wrong times), so the invariant
  holds. `exclude_patterns` (globs on the full path, e.g. `*/._*`) are never
  crawled and appear in neither file.
- `open_kwargs` (`drop_variables`, `decode_times`) are xarray options a
  product's files need to load (HYCOM `tau`, ECCO V5 lat-lon months).
  `check_catalog.py --products manifests/catalogs.yaml` opens with them
  (the Slurm build passes it), and the dataset page shows them with the
  product's caveats.
- `time_dim` sets the dimension files are joined along when the detected
  one is wrong (PRISM `t`). intake-esm orders files by their dimension
  coordinates, so a product with none (PRISM) does not load without a
  `preprocess`.
- `variable_id` of a generic file is its data variables joined with `,`
  (`thetao,so,zos`). Open these catalogs with the synchronous dask scheduler
  and `use_cftime=True`, like the CMIP6 one.
- ERA5 is curated (`manifests/products/era5.yaml`, catalog-only: no
  `source`, `{date:%Y-%m-%d}` file patterns, short-name aliases). It runs
  from paths alone, without `--ncinfo`.
- Run locally against the mount only for X1-sized pilots: a stat scan of
  `ocean_reanalysis/emu` over SMB did not finish in 30 min (>100k entries).

## Placeholders to confirm

- DRS root: `/proj/cmip6/data/cmip6` (data lives in `/proj/cmip6/data/`;
  checked on the mounted store, 2026-11-10).
- Quarantine: `/proj/cmip6/tmp/quarantine` (same filesystem as the data;
  create once before the first repair move). Staging: `/proj/cmip6/tmp/staging`.
- ESGF `--index-url`: ORNL bridge tested from a laptop 2026-11-30 (section 4);
  confirm outbound access from hydra.
