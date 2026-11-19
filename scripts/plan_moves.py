"""Write a move manifest for review (touches no data files).

The manifest is written UNAPPROVED. After review, Brett fills in approved_by
and approved_on by hand; only then will apply_moves.py --execute run it. A
report parquet (same name, .parquet) lists every candidate with its status
(planned, unmappable, collision, ...).

Examples:
    # repairs: quarantine bad originals, install staged replacements
    uv run scripts/plan_moves.py repairs --repairs manifests/repairs/2026-11-20.yaml \
        --staging-root /proj/cmip6/tmp/staging --quarantine-root /proj/cmip6/tmp/quarantine \
        --store-root /proj/cmip6/data --drs-root /proj/cmip6/data/cmip6 --verify \
        --out manifests/moves/2026-11-20-repairs.yaml

    # product install: staged reanalysis files into reanalysis/<product>/
    uv run scripts/plan_moves.py install --fetch manifests/fetch/2026-11-20-20crv3.yaml \
        --staging-root /proj/cmip6/tmp/staging --store-root /proj/cmip6/data \
        --out manifests/moves/2026-11-20-20crv3.yaml

    # relocate whole subtrees out of the CMIP6 tree (native CESM output)
    uv run scripts/plan_moves.py relocate --scan scan/ \
        --prefix CMIP/NCAR/LENS --prefix CMIP/NCAR/CESM_HR --prefix CMIP/NCAR/CESM2-LE \
        --dst-root /proj/cmip6/data/cesm --out manifests/moves/2026-12-01-cesm.yaml
    # CDS (ERA5) additions; --auto-approve approves them only if the product
    # manifest has auto_install: additions and every check passed
    uv run scripts/plan_moves.py install --fetch $R/fetch.yaml \
        --staging-root $STAGING --store-root /proj/cmip6/data \
        --download-log $R/download.parquet --auto-approve --out $R/moves-add.yaml

    # CDS replacements (ERA5T -> final, a grown year file): quarantine the
    # live file, install the staged one. Always written unapproved.
    uv run scripts/plan_moves.py replace --fetch $R/fetch.yaml \
        --staging-root $STAGING --store-root /proj/cmip6/data \
        --quarantine-root /proj/cmip6/tmp/quarantine --out $R/moves-replace.yaml

    # reorganization: non-DRS files into the DRS layout
    uv run scripts/plan_moves.py reorg --scan scan/ --ncinfo ncinfo/ \
        --drs-root /proj/cmip6/data/cmip6 --out manifests/moves/2026-12-01-reorg.yaml
"""

from __future__ import annotations

import argparse
import getpass
import sys
from datetime import UTC, date, datetime
from pathlib import Path

import polars as pl

from whoi_cmip.manifest import (
    FetchManifest,
    MoveManifest,
    ProductManifest,
    RepairManifest,
    dump,
    load,
)
from whoi_cmip.moves import (
    auto_approvable,
    plan_install_moves,
    plan_relocate,
    plan_reorg,
    plan_repair_moves,
    plan_replace_moves,
)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("repairs")
    r.add_argument("--repairs", required=True)
    r.add_argument("--staging-root", required=True)
    r.add_argument("--quarantine-root", required=True)
    r.add_argument("--store-root", required=True)
    r.add_argument("--drs-root", required=True)
    r.add_argument("--verify", action="store_true", help="sha256 staged files first")
    g = sub.add_parser("reorg")
    g.add_argument("--scan", required=True)
    g.add_argument(
        "--ncinfo", help="dir of ncinfo_*.parquet (fills activity/institution)"
    )
    g.add_argument("--drs-root", required=True)
    i = sub.add_parser("install")
    i.add_argument("--fetch", required=True, help="fetch manifest (plan_product.py)")
    i.add_argument("--staging-root", required=True)
    i.add_argument("--store-root", required=True)
    i.add_argument(
        "--auto-approve",
        action="store_true",
        help="approve if the product allows it (auto_install: additions) and "
        "every check passed; otherwise the manifest stays unapproved",
    )
    i.add_argument("--download-log", help="download_product.py --log (for approval)")
    i.add_argument("--product", help="product manifest (default: the fetch's spec)")
    q = sub.add_parser("replace")
    q.add_argument("--fetch", required=True, help="fetch manifest (plan_product.py)")
    q.add_argument("--staging-root", required=True)
    q.add_argument("--store-root", required=True)
    q.add_argument("--quarantine-root", required=True)
    x = sub.add_parser("relocate")
    x.add_argument("--scan", required=True, help="scan of the tree moved from")
    x.add_argument(
        "--prefix",
        action="append",
        required=True,
        help="subtree, relative to the scan root (repeatable)",
    )
    x.add_argument("--dst-root", required=True, help="new parent dir")
    for p in (r, g, i, x, q):
        p.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    approved_by = approved_on = None

    if args.cmd == "repairs":
        moves, report = plan_repair_moves(
            load(args.repairs, RepairManifest),
            args.staging_root,
            args.quarantine_root,
            args.store_root,
            args.drs_root,
            verify=args.verify,
        )
        desc = (
            f"Repairs from {args.repairs}: quarantine originals, install staged files"
        )
    elif args.cmd == "install":
        fetch = load(args.fetch, FetchManifest)
        moves, report = plan_install_moves(fetch, args.staging_root, args.store_root)
        desc = f"Install {fetch.product} from {args.fetch} (staged downloads)"
        if args.auto_approve:
            spec = load(args.product or fetch.spec, ProductManifest)
            policy = spec.source.auto_install if spec.source else "none"
            log = pl.read_parquet(args.download_log) if args.download_log else None
            why_not = auto_approvable(policy, moves, report, log)
            if why_not is None:
                approved_by = f"auto (auto_install: additions; {getpass.getuser()})"
                approved_on = date.today()
                print(
                    "auto-approved: additions only, all checks passed", file=sys.stderr
                )
            else:
                print(f"NOT auto-approved: {why_not}", file=sys.stderr)
    elif args.cmd == "replace":
        fetch = load(args.fetch, FetchManifest)
        moves, report = plan_replace_moves(
            fetch, args.staging_root, args.store_root, args.quarantine_root
        )
        desc = (
            f"Replace {fetch.product} files from {args.fetch}: quarantine the "
            "live file, install the staged one"
        )
    elif args.cmd == "relocate":
        holdings = pl.read_parquet(sorted(Path(args.scan).glob("holdings_*.parquet")))
        moves, report = plan_relocate(holdings, args.prefix, args.dst_root)
        desc = f"Relocate {', '.join(args.prefix)} to {args.dst_root}"
    else:
        holdings = pl.read_parquet(sorted(Path(args.scan).glob("holdings_*.parquet")))
        nci = None
        if args.ncinfo:
            nci = pl.read_parquet(sorted(Path(args.ncinfo).glob("ncinfo_*.parquet")))
        moves, report = plan_reorg(holdings, args.drs_root, nci)
        desc = f"DRS reorganization from scan {args.scan}"

    m = MoveManifest(
        created=datetime.now(UTC),
        created_by=f"plan_moves.py {args.cmd} ({getpass.getuser()})",
        description=desc,
        approved_by=approved_by,
        approved_on=approved_on,
        moves=moves,
    )
    out = Path(args.out)
    dump(
        m,
        out,
        header=(
            "Generated by scripts/plan_moves.py. AUTO-APPROVED (additions only)."
            if approved_by
            else "Generated by scripts/plan_moves.py. UNAPPROVED.\n"
            "To approve after review, set approved_by and approved_on (YYYY-MM-DD)."
        ),
    )
    report.write_parquet(out.with_suffix(".parquet"))
    print(report.group_by("status").len().sort("status"), file=sys.stderr)
    print(f"{len(moves)} moves -> {out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
