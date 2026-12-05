#!/bin/bash
# Monthly update of a CDS product (ERA5): plan, fetch, check, install the
# additions, plan the replacements, rebuild, check and promote the catalog.
# docs/audit-runbook.md, "Updating ERA5".
#
# Writes only:
#   $RUNS/$PRODUCT/$STAMP/   plan, fetch manifest, download log, move manifests,
#                            move logs, catalog, report.md
#   $STAGING/$PRODUCT/$STAMP/  downloads (a new staging dir per run)
#   the store: additions only, and only if the move manifest was approved
#              (auto: the product's auto_install: additions and every check
#              passed). Replacements are written unapproved, never applied here.
#   $CATALOG/live (promote_catalog.py), only after a passing
#              check_catalog.py --previous; the old live files are copied to
#              $RUNS/$PRODUCT/$STAMP/catalog/live-before/ first, for rollback.
#
# Submit from the repo root (first runs: by hand; later from scrontab on the
# 8th, after monthly means are published around the 6th):
#   mkdir -p logs
#   sbatch --export=ALL,PRODUCT=era5 slurm/update_product.sbatch
# Resubmit with the same STAMP to resume (the plan is reused; finished files
# are re-verified, not fetched again):
#   sbatch --export=ALL,PRODUCT=era5,STAMP=2026-12-08 slurm/update_product.sbatch
# Backfill or audit: PLAN_ARGS="--window 2022-11-01 2023-10-31 --group single-levels/1hr"
#
#SBATCH --job-name=update_product
#SBATCH --cpus-per-task=4
#SBATCH --mem=8G
#SBATCH --time=1-00:00:00  # hydra max (QOS whoi); resubmit with the same STAMP to resume
#SBATCH --mail-type=END,FAIL
#SBATCH --output=logs/update_product_%j.out

set -euo pipefail

PRODUCT="${PRODUCT:-era5}"
SPEC="${SPEC:-manifests/products/${PRODUCT}.yaml}"
STORE="${STORE:-/proj/cmip6/data}"
STAGING="${STAGING:-/proj/cmip6/tmp/staging}"
QUARANTINE="${QUARANTINE:-/proj/cmip6/tmp/quarantine}"
RUNS="${RUNS:-/proj/cmip6/updates}"
CATALOG="${CATALOG:-/proj/cmip6/catalog}"
CATALOGS_YAML="${CATALOGS_YAML:-manifests/catalogs.yaml}"
WORKERS="${WORKERS:-4}"
STAMP="${STAMP:-$(date -u +%F)}"
read -r -a plan_args <<< "${PLAN_ARGS:-}"

R="$RUNS/$PRODUCT/$STAMP"
S="$STAGING/$PRODUCT/$STAMP"
F="$R/fetch.yaml"
OUTPUT="whoi_${PRODUCT}"

cd "${SLURM_SUBMIT_DIR:-.}"
mkdir -p "$R"
export HDF5_USE_FILE_LOCKING=FALSE
py() { uv run --frozen "$@"; }
echo "host=$(hostname) job=${SLURM_JOB_ID:-none} product=$PRODUCT run=$R staging=$S"

# 1. plan (reused on resubmit)
if [[ ! -f "$F" ]]; then
    py scripts/plan_product.py --product "$SPEC" --store-root "$STORE" \
        --out "$R/plan" --fetch-out "$F" --check-expver "${plan_args[@]}"
fi
n_items=$(grep -c '^- url:' "$F" || true)
echo "== $n_items files planned ($F)"

# 2. download into this run's staging dir (cdsapi; ~/.cdsapirc)
dl_rc=0
if (( n_items > 0 )); then
    py scripts/download_product.py --fetch "$F" --staging-root "$S" \
        --log "$R/download.parquet" --workers "$WORKERS" --execute || dl_rc=$?
fi

# 3. additions: auto-approved only if the product allows it and all passed
installed=0
if (( n_items > 0 )); then
    py scripts/plan_moves.py install --fetch "$F" --staging-root "$S" \
        --store-root "$STORE" --download-log "$R/download.parquet" \
        --auto-approve --out "$R/moves-add.yaml"
    if grep -q '^approved_by: auto' "$R/moves-add.yaml"; then
        py scripts/apply_moves.py --manifest "$R/moves-add.yaml" \
            --log "$R/moves-add.jsonl" --execute
        installed=1
    fi

    # 4. replacements: planned, never applied here
    py scripts/plan_moves.py replace --fetch "$F" --staging-root "$S" \
        --store-root "$STORE" --quarantine-root "$QUARANTINE" \
        --out "$R/moves-replace.yaml"
fi

# 5. catalog: rebuild, check against live, promote
promoted=0
rc=$dl_rc
if (( installed )); then
    py scripts/build_catalog.py --manifest "$CATALOGS_YAML" --product "$PRODUCT" \
        --out "$R/catalog" --jobs "${SLURM_CPUS_PER_TASK:-1}"
    mkdir -p "$R/catalog/checks"
    if py scripts/check_catalog.py --catalog "$R/catalog/$OUTPUT.json" \
        --previous "$CATALOG/live/$OUTPUT.json" --products "$CATALOGS_YAML" \
        --report "$R/catalog/checks/$OUTPUT.json"; then
        # keep the current live files with this run, for rollback
        mkdir -p "$R/catalog/live-before"
        for f in "$CATALOG/live/$OUTPUT".csv "$CATALOG/live/${OUTPUT}"_invalid.parquet \
            "$CATALOG/live/$OUTPUT".json; do
            if [[ -f "$f" ]]; then cp -p "$f" "$R/catalog/live-before/"; fi
        done
        if py scripts/promote_catalog.py --name "$OUTPUT" --next "$R/catalog" \
            --live "$CATALOG/live" --report "$R/catalog/checks/$OUTPUT.json" \
            --execute; then
            promoted=1
        else
            echo "promote_catalog refused: live catalog left as it was" >&2
            rc=1
        fi
    else
        echo "check_catalog failed: live catalog left as it was" >&2
        rc=1
    fi
fi

# 6. report
{
    echo "# Update $PRODUCT $STAMP"
    echo
    echo "- run: \`$R\`, staging: \`$S\`"
    echo "- files planned: $n_items (plan: \`$R/plan.md\`)"
    echo "- download exit code: $dl_rc (log: \`$R/download.parquet\`)"
    if [[ -f "$R/moves-add.yaml" ]]; then
        if (( installed )); then
            echo "- additions: installed (\`$R/moves-add.yaml\`)"
        else
            echo "- additions: NOT approved; review \`$R/moves-add.yaml\`"
        fi
    fi
    if [[ -f "$R/moves-replace.yaml" ]]; then
        n_rep=$(grep -c '^- src:' "$R/moves-replace.yaml" || true)
        echo "- replacement moves waiting for review: $n_rep (\`$R/moves-replace.yaml\`)"
    fi
    echo "- catalog promoted: $promoted"
} > "$R/report.md"
cat "$R/report.md"
exit "$rc"
