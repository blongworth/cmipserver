"""Plan move manifests (no file changes).

``plan_reorg``: non-DRS files -> ``<drs_root>/<expected_rel_path>``.
Placeholders for activity/institution are filled from the file's global
attributes (ncinfo) when they hold a single value; otherwise the file is
reported as unmappable. Corrupt files are left for the repair path.

``plan_repair_moves``: for each staged redownload, the bad original (if any)
-> ``<quarantine_root>/<path relative to store_root>``, then the staged file
-> ``<drs_root>/<drs_rel_path>``.

``plan_relocate``: whole subtrees of a scanned root (e.g. native CESM output
under ``CMIP/NCAR/LENS``) -> ``<dst_root>/<last part of prefix>/...``,
every file and symlink kept at the same relative path. A prefix holding any
valid CMIP6 file (``drs_status`` ok) is refused whole, so no tree is split.

``plan_install_moves``: each staged file of a product fetch manifest
``<staging_root>/<rel_path>`` -> ``<store_root>/<rel_path>``. An existing
destination is a collision: reported, never planned (replacement is a
separate, reviewed quarantine-and-install). Items marked ``replaces`` (CDS)
are left to ``plan_replace_moves``.

``plan_replace_moves``: for each ``replaces`` item of a fetch manifest, the
live file -> ``<quarantine_root>/<stamp>/<rel_path>`` (kept, never
deleted), then the staged file -> the live path. ``stamp`` is the fetch
manifest's creation time, so a year file replaced every month gets a new
quarantine path each time.

``auto_approvable``: whether an install manifest may be approved without a
person (a product's ``auto_install: additions``): additions only, every
candidate planned, and a clean download log.
"""

from __future__ import annotations

import os
from pathlib import Path

import polars as pl

from whoi_cmip.checksums import sha256_file
from whoi_cmip.manifest import FetchManifest, Move, RepairManifest

REPORT_SCHEMA = {"src": pl.String, "dst": pl.String, "status": pl.String}
_BAD_NC = ("empty", "not_hdf5_or_nc", "truncated", "header_error", "read_error")


def _single(v: str | None) -> str | None:
    return v if v and " " not in v.strip() else None


def plan_reorg(
    holdings: pl.DataFrame,
    drs_root: str,
    ncinfo: pl.DataFrame | None = None,
) -> tuple[list[Move], pl.DataFrame]:
    """Return (moves, report). ``report`` has every candidate with ``status``:
    planned / unmappable / corrupt / collision / duplicate_dst."""
    drs_root = drs_root.rstrip("/")
    files = holdings.filter(
        pl.col("file_type") == "file",
        pl.col("suffix") == ".nc",
        pl.col("drs_status") != "ok",
    )
    if ncinfo is not None:
        files = files.join(
            ncinfo.select(
                "path", "nc_status", "attr_activity_id", "attr_institution_id"
            ),
            on="path",
            how="left",
        )
    else:
        files = files.with_columns(
            nc_status=pl.lit(None, pl.String),
            attr_activity_id=pl.lit(None, pl.String),
            attr_institution_id=pl.lit(None, pl.String),
        )
    existing = set(holdings["path"].to_list())
    rows = []
    for r in files.sort("path").iter_rows(named=True):
        exp = r["expected_rel_path"]
        dst = None
        if exp:
            act = r["activity_id"] or _single(r["attr_activity_id"])
            inst = r["institution_id"] or _single(r["attr_institution_id"])
            if act:
                exp = exp.replace("{activity_id}", act)
            if inst:
                exp = exp.replace("{institution_id}", inst)
            if "{" not in exp:
                dst = f"{drs_root}/{exp}"
        if dst is None:
            status = "unmappable"
        elif r["nc_status"] in _BAD_NC:
            status = "corrupt"
        elif dst == r["path"]:
            continue
        elif dst in existing:
            status = "collision"
        else:
            status = "planned"
        rows.append({"src": r["path"], "dst": dst, "status": status})
    report = pl.DataFrame(rows, schema=REPORT_SCHEMA)
    dup = (
        report.filter(status="planned")
        .group_by("dst")
        .len()
        .filter(pl.col("len") > 1)["dst"]
    )
    report = report.with_columns(
        status=pl.when(
            pl.col("dst").is_in(dup.implode()) & (pl.col("status") == "planned")
        )
        .then(pl.lit("duplicate_dst"))
        .otherwise("status")
    )
    moves = [
        Move(src=r["src"], dst=r["dst"], kind="reorg")
        for r in report.filter(status="planned").iter_rows(named=True)
    ]
    return moves, report


def plan_repair_moves(
    repairs: RepairManifest,
    staging_root: str,
    quarantine_root: str,
    store_root: str,
    drs_root: str,
    verify: bool = False,
) -> tuple[list[Move], pl.DataFrame]:
    """Quarantine + install moves for staged redownloads.

    A ``quarantine`` action with no ``redownload`` for the same file is a
    quarantine move on its own.

    Report statuses: planned / not_staged / staged_checksum_mismatch /
    dst_occupied / original_outside_store / missing_src.
    """
    staging, quarantine = Path(staging_root), Path(quarantine_root)
    store, drs = Path(store_root), Path(drs_root)
    moves: list[Move] = []
    rows = []
    seen: set[str] = set()

    def report(status, src, dst):
        rows.append({"src": src, "dst": dst, "status": status})

    paired = {a.local_path for a in repairs.actions if a.action == "redownload"}
    for a in repairs.actions:
        # quarantine with no replacement (e.g. an empty placeholder whose name
        # is not in the ESGF version being installed)
        if a.action == "quarantine" and a.local_path not in paired:
            if not os.path.lexists(a.local_path):
                report("missing_src", a.local_path, None)
            elif not Path(a.local_path).is_relative_to(store):
                report("original_outside_store", a.local_path, None)
            else:
                q = str(quarantine / Path(a.local_path).relative_to(store))
                moves.append(
                    Move(src=a.local_path, dst=q, kind="quarantine", note=a.reason)
                )
                report("planned", a.local_path, q)
            continue
        if a.action != "redownload" or a.drs_rel_path in seen:
            continue
        seen.add(a.drs_rel_path)
        staged = staging / a.drs_rel_path
        final = drs / a.drs_rel_path

        if not staged.exists():
            report("not_staged", str(staged), str(final))
            continue
        if verify and sha256_file(staged) != (a.checksum or "").lower():
            report("staged_checksum_mismatch", str(staged), str(final))
            continue
        orig = a.local_path if a.local_path and os.path.lexists(a.local_path) else None
        if orig is not None and Path(orig).is_relative_to(store):
            q = quarantine / Path(orig).relative_to(store)
        elif orig is not None:
            report("original_outside_store", orig, None)
            continue
        if os.path.lexists(final) and str(final) != orig:
            report("dst_occupied", str(staged), str(final))
            continue
        if orig is not None:
            moves.append(Move(src=orig, dst=str(q), kind="quarantine", note=a.reason))
            report("planned", orig, str(q))
        moves.append(
            Move(src=str(staged), dst=str(final), kind="install", note=a.reason)
        )
        report("planned", str(staged), str(final))
    return moves, pl.DataFrame(rows, schema=REPORT_SCHEMA)


def plan_install_moves(
    fetch: FetchManifest,
    staging_root: str,
    store_root: str,
    verify: bool = False,
) -> tuple[list[Move], pl.DataFrame]:
    """Install moves for staged product files.

    Report statuses: planned / not_staged / staged_size_mismatch /
    staged_checksum_mismatch / collision / replacement (left to
    ``plan_replace_moves``).
    """
    staging, store = Path(staging_root), Path(store_root)
    moves: list[Move] = []
    rows = []
    for it in fetch.items:
        staged, final = staging / it.rel_path, store / it.rel_path
        if it.replaces:
            status = "replacement"
        elif not staged.exists():
            status = "not_staged"
        elif it.size_bytes is not None and staged.stat().st_size != it.size_bytes:
            status = "staged_size_mismatch"
        elif verify and it.checksum and sha256_file(staged) != it.checksum.lower():
            status = "staged_checksum_mismatch"
        elif os.path.lexists(final):
            status = "collision"
        else:
            status = "planned"
            moves.append(
                Move(
                    src=str(staged),
                    dst=str(final),
                    kind="install",
                    note=f"{fetch.product}: {it.url or it.reason or 'cds'}",
                )
            )
        rows.append({"src": str(staged), "dst": str(final), "status": status})
    return moves, pl.DataFrame(rows, schema=REPORT_SCHEMA)


def plan_relocate(
    holdings: pl.DataFrame, prefixes: list[str], dst_root: str
) -> tuple[list[Move], pl.DataFrame]:
    """Return (moves, report). ``report`` statuses: planned / collision (dst
    exists) / prefix_has_cmip6 (the prefix holds a valid CMIP6 file) /
    empty_prefix (no scanned files under it; src is the prefix)."""
    dst_root = dst_root.rstrip("/")
    rows = []
    for prefix in prefixes:
        prefix = prefix.strip("/")
        name = prefix.rsplit("/", 1)[-1]
        sub = holdings.filter(
            pl.col("file_type") != "dir",
            pl.col("rel_path").str.starts_with(prefix + "/"),
        ).sort("rel_path")
        if sub.is_empty():
            rows.append({"src": prefix, "dst": None, "status": "empty_prefix"})
            continue
        has_cmip6 = sub.filter(drs_status="ok").height > 0
        for r in sub.iter_rows(named=True):
            dst = f"{dst_root}/{name}/{r['rel_path'][len(prefix) + 1 :]}"
            if has_cmip6:
                status = "prefix_has_cmip6"
            elif os.path.lexists(dst):
                status = "collision"
            else:
                status = "planned"
            rows.append({"src": r["path"], "dst": dst, "status": status})
    report = pl.DataFrame(rows, schema=REPORT_SCHEMA)
    moves = [
        Move(src=r["src"], dst=r["dst"], kind="relocate", note="native, not CMIP6")
        for r in report.filter(status="planned").iter_rows(named=True)
    ]
    return moves, report


def plan_replace_moves(
    fetch: FetchManifest,
    staging_root: str,
    store_root: str,
    quarantine_root: str,
) -> tuple[list[Move], pl.DataFrame]:
    """Quarantine + install moves for staged replacements (``replaces``).

    Report statuses: planned / not_staged / live_missing (nothing to
    replace; plan it as an addition) / quarantine_occupied.
    """
    staging, store = Path(staging_root), Path(store_root)
    stamp = fetch.created.strftime("%Y%m%dT%H%M%SZ")
    qroot = Path(quarantine_root) / stamp
    moves: list[Move] = []
    rows = []
    for it in fetch.items:
        if not it.replaces:
            continue
        staged, live = staging / it.rel_path, store / it.rel_path
        q = qroot / it.rel_path

        def report(status, src=str(staged), dst=str(live)):
            rows.append({"src": src, "dst": dst, "status": status})

        if not staged.exists():
            report("not_staged")
        elif not os.path.lexists(live):
            report("live_missing")
        elif os.path.lexists(q):
            report("quarantine_occupied", src=str(live), dst=str(q))
        else:
            note = f"{fetch.product}: {it.reason or 'replace'}"
            moves.append(Move(src=str(live), dst=str(q), kind="quarantine", note=note))
            report("planned", src=str(live), dst=str(q))
            moves.append(
                Move(src=str(staged), dst=str(live), kind="install", note=note)
            )
            report("planned")
    return moves, pl.DataFrame(rows, schema=REPORT_SCHEMA)


# download statuses that block auto-approval
_BAD_DOWNLOAD = {
    "checksum_mismatch",
    "size_mismatch",
    "content_bad",
    "unverifiable",
    "present_bad",
    "error",
    "would_download",
    "would_resume",
}


def auto_approvable(
    policy: str,
    moves: list[Move],
    report: pl.DataFrame,
    download_log: pl.DataFrame | None,
) -> str | None:
    """None if an install manifest may be approved automatically, else why
    not. Only for ``policy == "additions"``: at least one move, every move an
    install, every addition ``planned`` (no collisions, nothing missing), and
    a download log where every file downloaded or re-verified fine."""
    if policy != "additions":
        return f"auto_install is {policy!r}"
    # replacements are planned separately (plan_replace_moves), never here
    other = report.filter(~pl.col("status").is_in(["planned", "replacement"]))
    if other.height:
        return f"{other.height} candidates not planned ({sorted(set(other['status']))})"
    if not moves:
        return "no moves"
    if any(m.kind != "install" for m in moves):
        return "not additions only"
    if download_log is None:
        return "no download log"
    bad = download_log.filter(pl.col("status").is_in(sorted(_BAD_DOWNLOAD)))
    if bad.height:
        return f"{bad.height} files with bad download status"
    return None
