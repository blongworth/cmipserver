"""Transfer a repairs or fetch manifest's files into staging over Globus.

Globus is only the transport: files land in <staging-root>/<rel_path>.part,
``finalize`` verifies them with the HTTPS downloader's checks (ESGF checksum,
or size plus the product content check) and renames them; installing is the
usual reviewed move (plan_moves.py, apply_moves.py). Never writes into
/proj/cmip6/data. Collections are in manifests/globus.yaml; sign-in is
interactive and tokens stay in ~/.globus.

Steps (run from the repo root; plan, submit and status only call the API):
    G="--repairs manifests/repairs/<date>.yaml --staging-root /proj/cmip6/tmp/staging"
    uv run scripts/download_globus.py login
    uv run scripts/download_globus.py plan $G --https-out <remainder.yaml>   # dry run
    uv run scripts/download_globus.py submit $G --tasks $R/globus_tasks.parquet --execute
    uv run scripts/download_globus.py status --tasks $R/globus_tasks.parquet
    uv run scripts/download_globus.py finalize $G --tasks $R/globus_tasks.parquet \
        --log $R/download.parquet       # large batches: slurm/finalize_globus.sbatch

Files with no Globus source (the remainder) go through download_esgf.py or
download_product.py as before.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

import polars as pl

from whoi_cmip import globus
from whoi_cmip.download import DEFAULT_PROTECTED, items
from whoi_cmip.manifest import (
    FetchManifest,
    GlobusConfig,
    RepairManifest,
    dump,
    load,
)
from whoi_cmip.products import check_fetched

DEFAULT_CONFIG = "manifests/globus.yaml"
TASK_SCHEMA = {
    "task_id": pl.String,
    "source_key": pl.String,
    "source_id": pl.String,
    "n_files": pl.Int64,
    "size_bytes": pl.Int64,
    "label": pl.String,
    "submitted": pl.String,
}
LOG_SCHEMA = {
    "drs_rel_path": pl.String,
    "dst": pl.String,
    "status": pl.String,
    "size_bytes": pl.Int64,
    "digest": pl.String,
    "error": pl.String,
    "url": pl.String,
}
BAD = [
    "checksum_mismatch",
    "size_mismatch",
    "content_bad",
    "unverifiable",
    "present_bad",
    "error",
]


def _manifest(args) -> RepairManifest | FetchManifest:
    if bool(args.repairs) == bool(args.fetch):
        raise SystemExit("give exactly one of --repairs or --fetch")
    if args.repairs:
        return load(args.repairs, RepairManifest)
    return load(args.fetch, FetchManifest)


def _remainder(m, todo, path: str) -> None:
    """HTTPS remainder as a manifest for download_esgf.py/download_product.py."""
    now = datetime.now().astimezone()
    if isinstance(m, FetchManifest):
        out = m.model_copy(update={"items": todo, "created": now})
    else:
        out = m.model_copy(update={"actions": todo, "created": now})
    dump(out, path, header="HTTPS remainder of a Globus plan (download_globus.py)")


def _read_tasks(path: str) -> pl.DataFrame:
    if Path(path).exists():
        return pl.read_parquet(path)
    return pl.DataFrame(schema=TASK_SCHEMA)


def _plan(args, cfg) -> globus.Plan:
    m = _manifest(args)
    p = globus.plan(items(m), args.staging_root, cfg, args.protect)
    print(
        f"DRY RUN -> {args.staging_root} (as {globus.dest_root(cfg, args.staging_root)})"
    )
    for key, b in sorted(p.batches.items()):
        print(
            f"  globus {key} ({b.collection}): {len(b.files)} files, {b.size_bytes / 1e9:.2f} GB"
        )
    print(f"  present in staging (not sent): {len(p.present)}")
    why = pl.DataFrame({"why": [w for _, w in p.https]}, schema={"why": pl.String})
    print(f"  HTTPS remainder: {len(p.https)}")
    if why.height:
        print(why.group_by("why").len().sort("why"))
    if args.https_out and p.https:
        _remainder(m, [a for a, _ in p.https], args.https_out)
        print(f"wrote {args.https_out}")
    return p


def cmd_plan(args, cfg, transfer=None) -> int:
    _plan(args, cfg)
    return 0


def cmd_submit(args, cfg, transfer) -> int:
    p = _plan(args, cfg)
    if not p.batches:
        print("nothing to submit")
        return 0
    if not args.execute:
        print("dry run: add --execute to submit")
        return 0
    label = args.label or f"whoi-cmip {Path(args.repairs or args.fetch).stem}"
    rows = globus.submit(p, cfg, transfer, label, progress=print)
    log = pl.concat([_read_tasks(args.tasks), pl.DataFrame(rows, schema=TASK_SCHEMA)])
    Path(args.tasks).parent.mkdir(parents=True, exist_ok=True)
    log.write_parquet(args.tasks)
    print(f"task ids in {args.tasks}; check with: status --tasks {args.tasks}")
    return 0


def _status(tasks: pl.DataFrame, transfer) -> pl.DataFrame:
    rows = []
    for t in tasks.iter_rows(named=True):
        d = transfer.task(t["task_id"])
        rows.append(
            {
                "task_id": t["task_id"],
                "source_key": t["source_key"],
                "status": d.get("status"),
                "nice_status": d.get("nice_status"),
                "files": d.get("files"),
                "transferred": d.get("files_transferred"),
                "skipped": d.get("files_skipped"),
                "faults": d.get("faults"),
                "gb": (d.get("bytes_transferred") or 0) / 1e9,
            }
        )
    return pl.DataFrame(rows, infer_schema_length=None)


def cmd_status(args, cfg, transfer) -> int:
    tasks = _read_tasks(args.tasks)
    if not tasks.height:
        print(f"no tasks in {args.tasks}")
        return 1
    with pl.Config(tbl_rows=-1, tbl_cols=-1, tbl_width_chars=200):
        print(_status(tasks, transfer))
    return 0


def cmd_finalize(args, cfg, transfer) -> int:
    m = _manifest(args)
    if not args.ignore_tasks:
        tasks = _read_tasks(args.tasks)
        st = _status(tasks, transfer) if tasks.height else None
        if (
            st is not None
            and st.filter(~pl.col("status").is_in(globus.TERMINAL)).height
        ):
            with pl.Config(tbl_rows=-1, tbl_cols=-1, tbl_width_chars=200):
                print(st.filter(~pl.col("status").is_in(globus.TERMINAL)))
            print("refusing: tasks still running (a .part being written would fail)")
            return 1
    check = check_fetched if isinstance(m, FetchManifest) else None

    def progress(i, n, r):
        msg = f"[{i + 1}/{n}] {r.status} {r.drs_rel_path}"
        print(msg + (f" ({r.error})" if r.error else ""), file=sys.stderr)

    results = globus.finalize(
        items(m), args.staging_root, check, args.protect, progress
    )
    df = pl.DataFrame([asdict(r) for r in results], schema=LOG_SCHEMA)
    if isinstance(m, FetchManifest):
        df = df.rename({"drs_rel_path": "rel_path"})
    if args.log:
        df.write_parquet(args.log)
    print(f"FINALIZE -> {args.staging_root}")
    print(
        df.group_by("status")
        .agg(n=pl.len(), gb=pl.col("size_bytes").sum() / 1e9)
        .sort("status")
    )
    return 1 if df.filter(pl.col("status").is_in(BAD)).height else 0


def cmd_login(args, cfg, transfer) -> int:
    transfer.login(force=args.force)
    print("signed in (tokens in ~/.globus)")
    return 0


def main(argv: list[str] | None = None, transfer=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", default=DEFAULT_CONFIG, help="globus.yaml")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def files(p):
        p.add_argument("--repairs", help="repairs manifest (plan_repairs.py)")
        p.add_argument("--fetch", help="fetch manifest (plan_product.py)")
        p.add_argument("--staging-root", required=True, help="no default: confirm path")
        p.add_argument(
            "--protect",
            action="append",
            default=[DEFAULT_PROTECTED],
            help=f"refuse a staging root inside or above this (default {DEFAULT_PROTECTED})",
        )

    lg = sub.add_parser("login", help="interactive Globus sign-in")
    lg.add_argument("--force", action="store_true", help="sign in again")
    pl_ = sub.add_parser("plan", help="dry run: batches per source collection")
    files(pl_)
    pl_.add_argument("--https-out", help="write the HTTPS remainder manifest here")
    sb = sub.add_parser("submit", help="submit one task per source collection")
    files(sb)
    sb.add_argument("--https-out", help="write the HTTPS remainder manifest here")
    sb.add_argument("--tasks", required=True, help="task log parquet (appended)")
    sb.add_argument("--label", help="task label (default: manifest name)")
    sb.add_argument("--execute", action="store_true", help="actually submit")
    st = sub.add_parser("status", help="state of the logged tasks")
    st.add_argument("--tasks", required=True)
    fz = sub.add_parser("finalize", help="verify .part files and rename them")
    files(fz)
    fz.add_argument("--tasks", help="task log; finalize refuses while tasks run")
    fz.add_argument("--log", help="per-file results parquet (download log schema)")
    fz.add_argument(
        "--ignore-tasks",
        action="store_true",
        help="don't check task states (e.g. on a compute node with no sign-in)",
    )
    args = ap.parse_args(argv)
    if args.cmd == "finalize" and not (args.tasks or args.ignore_tasks):
        ap.error("finalize needs --tasks (or --ignore-tasks once they are all done)")

    cfg = load(args.config, GlobusConfig)
    needs_api = (
        args.cmd in ("login", "status")
        or (args.cmd == "submit" and args.execute)
        or (args.cmd == "finalize" and not args.ignore_tasks)
    )
    if transfer is None and needs_api:
        transfer = globus.SdkTransfer(cfg)
    try:
        return {
            "login": cmd_login,
            "plan": cmd_plan,
            "submit": cmd_submit,
            "status": cmd_status,
            "finalize": cmd_finalize,
        }[args.cmd](args, cfg, transfer)
    except ValueError as exc:
        ap.error(str(exc))


if __name__ == "__main__":
    sys.exit(main())
