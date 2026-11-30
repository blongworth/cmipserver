"""One register of CMIP6 store problems from existing audit outputs (offline).

Reads a holdings scan, optionally the ncinfo from ``check_nc`` and the
``gap_issues`` from ``find_gaps``, and returns one row per problem file (or
per gap/overlap between two files). Nothing here touches the store.

Classes (``ISSUE_CLASSES``) and their reasons:

- ``broken``: ``nc_<status>`` for any ``nc_status`` other than ok;
  ``detail`` names a readable file of the same name elsewhere in the scan
  (a local restore, no ESGF needed), else the ``nc_error``.
- ``missing``: ``gap`` from the filename gap check; ``gap_hidden`` for a gap
  that appears only once broken files are taken out (an empty file used to
  fill the slot). Only holes between readable files: a wholly broken
  dataset, or broken files at either end of one, add no row.
- ``duplicated``: ``overlap``, ``duplicate`` from the gap check.
- ``mislabeled``: ``path_filename_mismatch`` (scan), ``attr_mismatch``
  (ncinfo).
- ``nonstandard_name``: ``bad_filename`` (not a CMIP6 file name).
- ``misplaced``: any other ``drs_status`` that is not ok (wrong depth, bad
  version dir).
- ``not_nc``: files that are not ``.nc``; reason is the suffix.
- ``suspect``: files that read ok but whose mtime falls on a date of a known
  bulk event (``bulk_dates``), so they may be partial.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date

import polars as pl

from whoi_cmip_reorg_code.gaps import find_gaps

ISSUE_CLASSES = (
    "broken",
    "missing",
    "duplicated",
    "mislabeled",
    "nonstandard_name",
    "misplaced",
    "not_nc",
    "suspect",
)

ISSUES_SCHEMA = {
    "issue_class": pl.String,
    "reason": pl.String,
    "rel_path": pl.String,
    "dir": pl.String,
    "source_id": pl.String,
    "experiment_id": pl.String,
    "table_id": pl.String,
    "variable_id": pl.String,
    "size_bytes": pl.Int64,
    "mtime_date": pl.Date,
    "detail": pl.String,
}

# The empty CMIP6 files all date from these two days (audit-findings.md).
BULK_DATES = (date(2022, 2, 3), date(2022, 2, 4))

_FILE_COLS = (
    "rel_path",
    "source_id",
    "experiment_id",
    "table_id",
    "variable_id",
    "size_bytes",
)


def _dir() -> pl.Expr:
    d = pl.col("rel_path").str.replace(r"/[^/]*$", "")
    return pl.when(d == pl.col("rel_path")).then(pl.lit(".")).otherwise(d)


def _top3() -> pl.Expr:
    """First three path components, enough to group odd files by origin."""
    return pl.col("rel_path").str.split("/").list.head(3).list.join("/")


def _rows(df: pl.DataFrame, issue_class: str, reason, detail=None) -> pl.DataFrame:
    reason = pl.lit(reason) if isinstance(reason, str) else reason
    detail = pl.lit(None, pl.String) if detail is None else detail
    return df.select(
        pl.lit(issue_class).alias("issue_class"),
        reason.alias("reason"),
        "rel_path",
        _dir().alias("dir"),
        *_FILE_COLS[1:],
        pl.col("mtime").dt.date().alias("mtime_date"),
        detail.cast(pl.String).alias("detail"),
    )


def _gap_rows(gi: pl.DataFrame, reason: pl.Expr | None = None) -> pl.DataFrame:
    kind = pl.col("kind")
    return gi.select(
        pl.when(kind == "gap")
        .then(pl.lit("missing"))
        .otherwise(pl.lit("duplicated"))
        .alias("issue_class"),
        (kind if reason is None else reason).alias("reason"),
        (pl.col("dir") + "/" + pl.col("next_name")).alias("rel_path"),
        "dir",
        "source_id",
        "experiment_id",
        "table_id",
        "variable_id",
        pl.lit(None, pl.Int64).alias("size_bytes"),
        pl.lit(None, pl.Date).alias("mtime_date"),
        pl.format(
            "{} ends {}, {} starts {} (expected {})",
            "prev_name",
            "prev_end",
            "next_name",
            "next_start",
            "expected_start",
        ).alias("detail"),
    )


def cmip6_issues(
    holdings: pl.LazyFrame,
    ncinfo: pl.LazyFrame | None = None,
    gap_issues: pl.DataFrame | None = None,
    bulk_dates: Iterable[date] = BULK_DATES,
) -> pl.DataFrame:
    """Every problem in one frame (schema ``ISSUES_SCHEMA``), sorted."""
    files = holdings.filter(pl.col("file_type") == "file").collect()
    nc = files.filter(pl.col("suffix") == ".nc")
    parts = [
        _rows(
            files.filter(pl.col("suffix") != ".nc"),
            "not_nc",
            pl.col("suffix").replace("", "(none)"),
            _top3(),
        ),
        _rows(
            nc.filter(drs_status="bad_filename"),
            "nonstandard_name",
            "bad_filename",
            _top3(),
        ),
        _rows(
            nc.filter(drs_status="path_filename_mismatch"),
            "mislabeled",
            "path_filename_mismatch",
        ),
        _rows(
            nc.filter(
                ~pl.col("drs_status").is_in(
                    ["ok", "not_nc", "bad_filename", "path_filename_mismatch"]
                )
            ),
            "misplaced",
            pl.col("drs_status"),
            pl.col("expected_rel_path"),
        ),
    ]

    gaps = find_gaps(holdings)[1] if gap_issues is None else gap_issues
    parts.append(_gap_rows(gaps))

    if ncinfo is not None:
        info = nc.join(
            ncinfo.select(
                "path", "nc_status", "nc_error", "attr_mismatch_detail"
            ).collect(),
            on="path",
            how="left",
        )
        bad = info.filter(
            pl.col("nc_status").is_not_null() & (pl.col("nc_status") != "ok")
        )
        # a readable file of the same name elsewhere would be a local restore
        copies = (
            info.filter(nc_status="ok")
            .group_by("name")
            .agg(copy=pl.col("rel_path").sort().first())
        )
        bad = bad.join(copies, on="name", how="left")
        parts += [
            _rows(
                bad,
                "broken",
                "nc_" + pl.col("nc_status"),
                pl.when(pl.col("copy").is_not_null())
                .then("readable copy: " + pl.col("copy"))
                .otherwise(pl.col("nc_error")),
            ),
            _rows(
                info.filter(pl.col("attr_mismatch_detail").is_not_null()),
                "mislabeled",
                "attr_mismatch",
                pl.col("attr_mismatch_detail"),
            ),
            _rows(
                info.filter(
                    pl.col("nc_status") == "ok",
                    pl.col("mtime").dt.date().is_in(list(bulk_dates)),
                ),
                "suspect",
                "bulk_event_mtime",
            ),
        ]
        # gaps once broken files no longer fill their slot
        if bad.height:
            _, hidden = find_gaps(
                holdings.join(bad.lazy().select("path"), on="path", how="anti")
            )
            key = ["dir", "kind", "prev_name", "next_name"]
            hidden = hidden.filter(pl.col("kind") == "gap").join(
                gaps.select(key), on=key, how="anti"
            )
            parts.append(_gap_rows(hidden, pl.lit("gap_hidden")))

    out = pl.concat([p.cast(ISSUES_SCHEMA) for p in parts], how="vertical")
    order = {c: i for i, c in enumerate(ISSUE_CLASSES)}
    return out.sort(
        pl.col("issue_class").replace_strict(order, return_dtype=pl.Int32),
        "reason",
        "rel_path",
    )


def summary_markdown(issues: pl.DataFrame, title: str, top: int = 15) -> str:
    """Counts by class and reason, by class and source_id, and top dirs."""
    lines = [f"# {title}", ""]
    if issues.is_empty():
        return "\n".join([*lines, "No issues.", ""])

    def table(df: pl.DataFrame) -> list[str]:
        cols = df.columns
        return [
            "| " + " | ".join(cols) + " |",
            "|" + "---|" * len(cols),
            *("| " + " | ".join(str(v) for v in r) + " |" for r in df.iter_rows()),
            "",
        ]

    by_reason = (
        issues.group_by("issue_class", "reason")
        .agg(
            n=pl.len(),
            datasets=pl.col("dir").n_unique(),
            gb=(pl.col("size_bytes").sum() / 1e9).round(2),
        )
        .sort("issue_class", "reason")
    )
    lines += ["## By class and reason", "", *table(by_reason)]
    by_source = (
        issues.group_by("issue_class", "source_id")
        .agg(n=pl.len(), datasets=pl.col("dir").n_unique())
        .sort(["issue_class", "n"], descending=[False, True])
        .group_by("issue_class", maintain_order=True)
        .head(top)
    )
    lines += [f"## Top {top} source_id per class", "", *table(by_source)]
    by_dir = (
        issues.group_by("issue_class", "dir")
        .agg(n=pl.len())
        .sort(["issue_class", "n"], descending=[False, True])
        .group_by("issue_class", maintain_order=True)
        .head(top)
    )
    lines += [f"## Top {top} dirs per class", "", *table(by_dir)]
    return "\n".join(lines)
