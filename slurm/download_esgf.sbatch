#!/bin/bash
# Download the redownload actions of a repairs manifest into staging (one job;
# files in sequence). Use for downloads over ~5 GB. Smaller ones run
# interactively on a login node (tmux). Never writes to the store; installing
# is a reviewed move afterwards (plan_moves.py repairs, apply_moves.py).
#
# Dry run first on the login node, then submit from the repo root:
#   mkdir -p logs
#   sbatch --export=ALL,REPAIRS=manifests/repairs/<date>.yaml,STAGING=/proj/cmip6/tmp/staging,LOG=runs/<date>_esgf/download.parquet \
#       slurm/download_esgf.sbatch
# Re-submitting resumes interrupted files (.part) and skips finished ones, so a
# job that hits its time limit can simply be submitted again.
#
#SBATCH --job-name=download_esgf
#SBATCH --cpus-per-task=1
#SBATCH --mem=4G
#SBATCH --time=12:00:00
#SBATCH --output=logs/download_esgf_%j.out

set -euo pipefail

: "${REPAIRS:?set REPAIRS to the repairs manifest (plan_repairs.py)}"
: "${STAGING:?set STAGING to the staging root}"
: "${LOG:?set LOG to the download log parquet}"

cd "${SLURM_SUBMIT_DIR}"
mkdir -p "$(dirname "$LOG")"

echo "host=$(hostname) job=${SLURM_JOB_ID} repairs=${REPAIRS} staging=${STAGING}"
# Fail fast if this node has no route to the index's data nodes (compute
# nodes may not). Only checks reachability: a 404 here is reported per file.
first_url=$(sed -n '/^ *url: /{s/^ *url: //p;q;}' "$REPAIRS")
if [[ -n "$first_url" ]]; then
    curl -sSI --max-time 30 -o /dev/null "$first_url"
fi
uv run --frozen scripts/download_esgf.py --repairs "$REPAIRS" \
    --staging-root "$STAGING" --log "$LOG" --execute
