"""Register of CMIP6 store problems from audit outputs (offline, read-only).

Reads the holdings scan and, if given, the check_nc and find_gaps outputs.
Writes to --out:

    issues.parquet   one row per problem (issues.ISSUES_SCHEMA)
    issues.md        counts by class/reason, top source_ids and dirs

Example (HPC, L4 outputs):
    R=runs/2026-11-12_L4
    uv run scripts/cmip6_issues.py --scan $R/scan --ncinfo $R/ncinfo \
        --gaps $R/gaps --out runs/$(date +%F)_repair0
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import polars as pl

from whoi_cmip_reorg_code.issues import cmip6_issues, summary_markdown


def _glob(d: str, pattern: str) -> list[Path]:
    files = sorted(Path(d).glob(pattern))
    if not files:
        raise SystemExit(f"no {pattern} in {d}")
    return files


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--scan", required=True, help="dir with holdings_*.parquet")
    ap.add_argument("--ncinfo", help="dir with ncinfo_*.parquet (check_nc)")
    ap.add_argument(
        "--gaps", help="find_gaps.py output dir (default: recompute from the scan)"
    )
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)

    holdings = pl.scan_parquet(_glob(args.scan, "holdings_*.parquet"))
    ncinfo = (
        pl.scan_parquet(_glob(args.ncinfo, "ncinfo_*.parquet")) if args.ncinfo else None
    )
    gaps = (
        pl.read_parquet(Path(args.gaps) / "gap_issues.parquet") if args.gaps else None
    )
    issues = cmip6_issues(holdings, ncinfo, gaps)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    issues.write_parquet(out / "issues.parquet")
    (out / "issues.md").write_text(summary_markdown(issues, "CMIP6 store issues"))
    print(
        issues.group_by("issue_class", "reason").len().sort("issue_class", "reason"),
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
