#!/usr/bin/env bash
# Submit the site build (slurm/build_site.sbatch) with failure mail.
# Run from the repo root on HPC. Extra arguments go to sbatch, e.g.
#
#   scripts/submit_site_build.sh
#   scripts/submit_site_build.sh --export=ALL,CATALOGS="cmip6 20crv3"
#
# Slurm here has no mail domain, so without --mail-user its failure mail never
# reaches anyone. Set the address in your shell profile (not in this repo):
#
#   export CMIP_NOTIFY_EMAIL=you@example.org   # in ~/.bashrc
set -euo pipefail

cd "$(dirname "$0")/.."
mkdir -p logs
mail=()
if [[ -n ${CMIP_NOTIFY_EMAIL:-} ]]; then
  mail=(--mail-type=FAIL --mail-user="$CMIP_NOTIFY_EMAIL")
else
  echo "warning: CMIP_NOTIFY_EMAIL is not set; a failed build will not be mailed" >&2
fi
sbatch "${mail[@]}" "$@" slurm/build_site.sbatch
