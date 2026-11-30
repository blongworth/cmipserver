import cmip6_issues
import polars as pl

from whoi_cmip_reorg_code.issues import cmip6_issues as issues_of


def test_messy_issues(messy_scan, audit, tmp_path, messy_store):
    rc = cmip6_issues.main(
        [
            "--scan",
            str(messy_scan),
            "--ncinfo",
            str(audit / "ncinfo"),
            "--gaps",
            str(audit / "gaps"),
            "--out",
            str(tmp_path),
        ]
    )
    assert rc == 0
    df = pl.read_parquet(tmp_path / "issues.parquet")
    got = {
        (r["issue_class"], r["reason"], r["rel_path"]) for r in df.iter_rows(named=True)
    }
    rel = messy_store.rel
    assert got == {
        ("broken", "nc_empty", rel("empty")),
        ("broken", "nc_not_hdf5_or_nc", rel("text")),
        ("broken", "nc_truncated", rel("truncated")),
        ("duplicated", "overlap", rel("overlap_1")),
        ("mislabeled", "attr_mismatch", rel("mismatch")),
        ("misplaced", "wrong_depth", rel("flat")),
        ("missing", "gap", rel("gap_1")),
        ("not_nc", ".txt", rel("readme")),
    }
    # classes come out in register order
    assert df["issue_class"].to_list()[0] == "broken"
    md = (tmp_path / "issues.md").read_text()
    assert md.startswith("# CMIP6 store issues")
    assert "| broken | nc_empty | 1 | 1 | 0.0 |" in md


def test_gap_hidden_and_suspect(messy_scan, messy_store):
    holdings = pl.scan_parquet(messy_scan / "holdings_all.parquet")
    mid = str(messy_store.paths["good_1"])
    first = str(messy_store.paths["good_0"])
    ncinfo = pl.LazyFrame(
        {
            "path": [mid, first],
            "nc_status": ["empty", "ok"],
            "nc_error": [None, None],
            "attr_mismatch_detail": [None, None],
        },
        schema_overrides={"nc_error": pl.String, "attr_mismatch_detail": pl.String},
    )
    day = holdings.filter(path=first).select(pl.col("mtime").dt.date()).collect().item()
    df = issues_of(holdings, ncinfo, bulk_dates=[day])
    hidden = df.filter(reason="gap_hidden")
    # the empty middle file filled the slot; without it, 1900-1949 is missing
    assert hidden["rel_path"].to_list() == [messy_store.rel("good_2")]
    assert hidden["issue_class"].to_list() == ["missing"]
    suspect = df.filter(issue_class="suspect")["rel_path"].to_list()
    assert suspect == [messy_store.rel("good_0")]


def test_readable_copy_named(messy_scan, messy_store):
    holdings = pl.scan_parquet(messy_scan / "holdings_all.parquet")
    # pretend the empty file has a good twin: same name, elsewhere
    twin = messy_store.paths["good_0"]
    h = holdings.with_columns(
        name=pl.when(pl.col("path") == str(twin))
        .then(pl.lit(messy_store.paths["empty"].name))
        .otherwise("name")
    )
    ncinfo = pl.LazyFrame(
        {
            "path": [str(messy_store.paths["empty"]), str(twin)],
            "nc_status": ["empty", "ok"],
            "nc_error": [None, None],
            "attr_mismatch_detail": [None, None],
        },
        schema_overrides={"nc_error": pl.String, "attr_mismatch_detail": pl.String},
    )
    df = issues_of(h, ncinfo, bulk_dates=[])
    (d,) = df.filter(issue_class="broken")["detail"].to_list()
    assert d == f"readable copy: {messy_store.rel('good_0')}"
