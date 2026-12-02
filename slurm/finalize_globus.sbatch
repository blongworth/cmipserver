#!/bin/bash
# Verify and rename files a Globus transfer left in staging (<rel_path>.part):
# checksum or sha256 of every file, so large batches run here, not on a login
# node. Never writes to the store; installing is a reviewed move afterwards
# (plan_moves.py, apply_moves.py).
#
# First, on the login node, check every task in the task log is finished:
#   uv run scripts/download_globus.py status --tasks runs/<date>_G/globus_tasks.parquet
# Then submit from the repo root (MANIFEST_ARG is --repairs or --fetch):
#   mkdir -p logs
#   sbatch --export=ALL,MANIFEST_ARG=--repairs,MANIFEST=manifests/repairs/<date>.yaml,STAGING=/proj/cmip6/tmp/staging,LOG=runs/<date>_G/download.parquet \
#       slurm/finalize_globus.sbatch
# The job has no Globus sign-in, so it skips the task check (--ignore-tasks).
# Re-running is safe: finished files are re-verified, not changed.
#
#SBATCH --job-name=finalize_globus
#SBATCH --cpus-per-task=1
#SBATCH --mem=4G
#SBATCH --time=12:00:00
#SBATCH --output=logs/finalize_globus_%j.out

set -euo pipefail

: "${MANIFEST_ARG:?set MANIFEST_ARG to --repairs or --fetch}"
: "${MANIFEST:?set MANIFEST to the repairs or fetch manifest}"
: "${STAGING:?set STAGING to the staging root}"
: "${LOG:?set LOG to the download log parquet}"
case "$MANIFEST_ARG" in --repairs|--fetch) ;; *) echo "bad MANIFEST_ARG" >&2; exit 2 ;; esac

cd "${SLURM_SUBMIT_DIR}"
mkdir -p "$(dirname "$LOG")"

echo "host=$(hostname) job=${SLURM_JOB_ID} manifest=${MANIFEST} staging=${STAGING}"
uv run --frozen scripts/download_globus.py finalize "$MANIFEST_ARG" "$MANIFEST" \
    --staging-root "$STAGING" --log "$LOG" --ignore-tasks
