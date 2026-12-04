#!/bin/bash
# Build the site from the live catalogs and publish it to /proj/cmip6/site for
# the VM to pull (with /srv/cmip/HOLD on the VM it stays on staging until
# promoted). Submit by hand from the repo root; not scheduled. Use the wrapper,
# which mails failures to $CMIP_NOTIFY_EMAIL (set it in ~/.bashrc):
#
#   scripts/submit_site_build.sh
#
# The site renders into a fresh folder on the node's local disk ($TMPDIR or
# /tmp), not site/_site: Quarto's cleanup of site/_site on VAST NFS failed
# intermittently with "Directory not empty" (logs/site_456050.log). The repo's
# site/_site is left alone (local preview only).
#
# Production settings: site/_production.yml plus catalog_version (the date of
# the newest catalog CSV) are written into site/_variables.yml for the render
# and the file is restored when the job ends (write_site_config.py).
#
# Catalogs: every enabled product in manifests/catalogs.yaml (read from
# /proj/cmip6/catalog/live/whoi_<name>.csv; a missing one fails the job).
# Override with names, with or without the whoi_ prefix:
#   scripts/submit_site_build.sh --export=ALL,CATALOGS="cmip6 20crv3"
#
#SBATCH --job-name=cmip-site
#SBATCH --cpus-per-task=2
#SBATCH --mem=8G
#SBATCH --time=02:00:00
#SBATCH --output=logs/site_%j.log
#SBATCH --mail-type=FAIL
set -euo pipefail

export PATH=$HOME/opt/quarto/bin:$PATH
# HDF5 file locking fails on VAST/NFS ("NetCDF: HDF error"); docs/audit-findings.md.
export HDF5_USE_FILE_LOCKING=FALSE
cd "${SLURM_SUBMIT_DIR:-.}"

quarto --version
uv sync --all-groups

L=/proj/cmip6/catalog/live
cats=${CATALOGS:-$(uv run scripts/enabled_catalogs.py manifests/catalogs.yaml)}
args=()
for c in $cats; do
  c=${c#whoi_}
  [[ -f $L/whoi_$c.csv ]] || { echo "missing $L/whoi_$c.csv" >&2; exit 1; }
  args+=(--catalog "$L/whoi_$c.csv")
done
[[ ${#args[@]} -gt 0 ]] || { echo "no catalogs" >&2; exit 1; }
# store vocabulary (slurm/build_vocab.sbatch, promoted by hand): the site's
# variable search and Variables page; without it they are empty
if [[ -f $L/whoi_cmip_vocabulary.csv ]]; then
  args+=(--vocab "$L/whoi_cmip_vocabulary.csv")
else
  echo "no $L/whoi_cmip_vocabulary.csv: building without variable definitions" >&2
fi
echo "catalogs: $cats"
# the date of the newest catalog CSV is the catalog version shown on the site
newest=
for c in $cats; do
  f=$L/whoi_${c#whoi_}.csv
  if [[ -z $newest || $f -nt $newest ]]; then newest=$f; fi
done
catalog_version=$(date -u -r "$newest" +%F)
echo "catalog_version: $catalog_version ($newest)"

uv run scripts/summarize_catalog.py "${args[@]}" --products manifests/catalogs.yaml --out site/data
saved=$(mktemp)
out=$(mktemp -d "${TMPDIR:-/tmp}/cmip-site.XXXXXX")
chmod 755 "$out" # mktemp -d is 700; publish copies this mode to the release dir
cp site/_variables.yml "$saved"
trap 'cp "$saved" site/_variables.yml && rm -f "$saved"; rm -rf "$out"' EXIT
uv run scripts/write_site_config.py --production site/_production.yml \
  --set "catalog_version=$catalog_version"
uv run quarto render site --profile production --output-dir "$out"
scripts/publish_site.sh --publish "$out"
