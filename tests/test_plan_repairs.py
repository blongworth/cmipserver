import polars as pl
from conftest import EMP, HUS, TAS, TS, esgf_frames, numeric_holdings

from whoi_cmip.esgf import QUERY_FACETS, compare
from whoi_cmip.manifest import RepairManifest, load
from whoi_cmip.repairs import plan

DRS = "CMIP/NCAR/CESM2/historical/r1i1p1f1"


def _by(actions, action):
    return {
        (a.reason, a.local_path or a.drs_rel_path): a
        for a in actions
        if a.action == action
    }


def test_messy_plan(audit, messy_store):
    m = load(audit / "repairs.yaml", RepairManifest)
    p = {k: str(v) for k, v in messy_store.paths.items()}
    redl = _by(m.actions, "redownload")
    quar = _by(m.actions, "quarantine")
    rep = [
        (a.reason, a.local_path, a.dataset_id)
        for a in m.actions
        if a.action == "report_only"
    ]

    # empty and truncated: on ESGF -> redownload + quarantine
    a = redl[("nc_empty+size_mismatch", p["empty"])]
    assert (
        a.drs_rel_path
        == f"{DRS}/Amon/ts/gn/v20190308/{messy_store.paths['empty'].name}"
    )
    assert a.url.startswith("https://data.example.invalid/")
    assert a.checksum_type == "SHA256"
    assert a.evidence["local_size"] == 0
    assert ("nc_truncated+size_mismatch", p["truncated"]) in redl
    assert ("nc_empty+size_mismatch", p["empty"]) in quar
    assert ("nc_truncated+size_mismatch", p["truncated"]) in quar
    # file missing from a held version
    gap_file = f"{DRS}/Amon/pr/gn/v20190308/pr_Amon_CESM2_historical_r1i1p1f1_gn_190001-194912.nc"
    assert ("missing_local", gap_file) in redl
    assert len(redl) == 3 and len(quar) == 2

    reasons = {r for r, _, _ in rep}
    # text file: not on ESGF -> report only
    assert ("corrupt_not_on_esgf:nc_not_hdf5_or_nc", p["text"]) in {
        (r, lp) for r, lp, _ in rep
    }
    assert ("attr_mismatch", p["mismatch"]) in {(r, lp) for r, lp, _ in rep}
    assert {
        "retracted",
        "superseded",
        "dataset_not_on_esgf",
        "time_gap",
        "time_overlap",
    } <= reasons
    sup = [d for r, _, d in rep if r == "superseded"]
    assert sup == ["CMIP6.CMIP.NCAR.CESM2.historical.r1i1p1f1.Amon.psl.gn.v20190308"]
    # good files produce nothing
    assert not any(a.local_path == p["good_0"] for a in m.actions)


def test_summary_markdown(audit):
    md = (audit / "repairs.md").read_text()
    assert md.startswith("# Repair plan repairs")
    assert "| redownload | missing_local | 1 |" in md


def test_retracted_is_not_redownloaded(audit):
    esgf = audit / "esgf"
    cmp_ = pl.read_parquet(esgf / "esgf_compare.parquet")
    # pretend the retracted tos files are also corrupt
    cmp_ = cmp_.with_columns(
        esgf_status=pl.when(pl.col("variable_id") == "tos")
        .then(pl.lit("size_mismatch"))
        .otherwise("esgf_status")
    )
    actions = plan(
        cmp_,
        pl.read_parquet(esgf / "esgf_files.parquet"),
        pl.read_parquet(esgf / "esgf_missing_local.parquet"),
    )
    tos = [a for a in actions if a.dataset_id and ".tos." in a.dataset_id]
    assert {a.action for a in tos} == {"report_only"}
    assert any(a.reason.startswith("corrupt_not_on_esgf") for a in tos)


def test_numeric_dir_repaired_in_place(numeric_compare):
    local, missing, _ = numeric_compare
    _, fs = esgf_frames(
        [
            ("tas", "v20190101", False, [("a.nc", 10, "a"), ("b.nc", 20, "b1")]),
            ("tas", "v20190101", False, [("c.nc", 30, "c")]),
            ("ts", "v20190101", True, [("t.nc", 8, "t"), ("u.nc", 9, "u")]),
            ("tauu", "v20200101", True, [("e1.nc", 100, "n1"), ("e3.nc", 300, "n3")]),
        ]
    )
    ncinfo = pl.DataFrame(
        {
            "path": local["path"],
            "nc_status": ["empty" if s == 0 else "ok" for s in local["size_bytes"]],
            "nc_error": [None] * local.height,
            "attr_mismatch_detail": [None] * local.height,
        },
        schema_overrides={"nc_error": pl.String, "attr_mismatch_detail": pl.String},
    )
    actions = plan(local, fs, missing, ncinfo=ncinfo)
    redl = {a.drs_rel_path: a for a in actions if a.action == "redownload"}
    # empty file: same name, same numeric dir, from the dir's mapped version
    assert redl[f"{TAS}/b.nc"].checksum == "b1"
    assert redl[f"{TAS}/b.nc"].local_path == f"/store/{TAS}/b.nc"
    # missing files go into the held dir, numeric or bare date
    assert redl[f"{TAS}/c.nc"].reason == "missing_local"
    assert redl[f"{TS}/u.nc"].reason == "missing_local"
    # placeholder dir: e1 refetched from the latest, e3 added, e2 set aside
    assert redl[f"{EMP}/e1.nc"].checksum == "n1"
    assert redl[f"{EMP}/e3.nc"].reason == "missing_local"
    assert set(redl) == {
        f"{TAS}/b.nc",
        f"{TAS}/c.nc",
        f"{TS}/u.nc",
        f"{EMP}/e1.nc",
        f"{EMP}/e3.nc",
    }
    quar = {(a.local_path, a.reason) for a in actions if a.action == "quarantine"}
    assert quar == {
        (f"/store/{TAS}/b.nc", "nc_empty+size_mismatch"),
        (f"/store/{EMP}/e1.nc", "nc_empty+size_mismatch"),
        (f"/store/{EMP}/e2.nc", "empty_not_in_latest"),
    }
    # reads ok, size differs, dir maps to no version: reported, not replaced
    z = [a for a in actions if a.local_path == f"/store/{HUS}/z.nc"]
    assert [(a.action, a.reason) for a in z] == [
        ("report_only", "version_unknown:size_mismatch")
    ]


def test_pilot_leaves_unqueried_alone():
    # only tas queried: the tauu placeholder dir is not_queried, no actions
    holdings = numeric_holdings(
        [
            (TAS, "tas", "1", "a.nc", 10),
            (TAS, "tas", "1", "b.nc", 0),
            (EMP, "tauu", "1", "e1.nc", 0),
        ]
    )
    ds, fs = esgf_frames(
        [("tas", "v20190101", True, [("a.nc", 10, "a"), ("b.nc", 20, "b1")])]
    )
    queried = holdings.filter(variable_id="tas").select(QUERY_FACETS).unique().collect()
    local, missing, vmap = compare(holdings, ds.unique(), fs, queried)
    st = dict(zip(vmap["local_dir"], vmap["status"]))
    assert st == {TAS: "single", EMP: "not_queried"}
    assert vmap.filter(local_dir=EMP)["mapped_version"][0] is None
    ncinfo = pl.DataFrame(
        {
            "path": local["path"],
            "nc_status": ["empty" if s == 0 else "ok" for s in local["size_bytes"]],
            "nc_error": [None] * local.height,
            "attr_mismatch_detail": [None] * local.height,
        },
        schema_overrides={"nc_error": pl.String, "attr_mismatch_detail": pl.String},
    )
    gaps = pl.DataFrame(
        {
            "dir": [EMP],
            "kind": ["gap"],
            "source_id": ["S"],
            "experiment_id": ["historical"],
            "member_id": ["r1i1p1f1"],
            "table_id": ["Amon"],
            "variable_id": ["tauu"],
            "grid_label": ["gn"],
            "prev_name": ["e0.nc"],
            "next_name": ["e1.nc"],
            "prev_end": ["2000-01"],
            "next_start": ["2001-01"],
            "expected_start": ["2000-02"],
        }
    )
    actions = plan(local, fs, missing, ncinfo=ncinfo, gap_issues=gaps)
    assert all("tauu" not in (a.dataset_id or "") for a in actions)
    assert [a.drs_rel_path for a in actions if a.action == "redownload"] == [
        f"{TAS}/b.nc"
    ]


def test_redownload_lists_mirrors():
    holdings = numeric_holdings(
        [(TAS, "tas", "1", "a.nc", 10), (TAS, "tas", "1", "b.nc", 0)]
    )
    ds, fs = esgf_frames(
        [
            (
                "tas",
                "v20190101",
                True,
                [("a.nc", 10, "a"), ("b.nc", 20, "b1"), ("c.nc", 30, "c")],
            )
        ]
    )
    fs = fs.with_columns(
        urls=pl.concat_list("url", pl.lit("https://mirror.invalid/") + pl.col("name"))
    )
    local, missing, _ = compare(holdings, ds.unique(), fs)
    acts = [a for a in plan(local, fs, missing) if a.action == "redownload"]
    got = {a.drs_rel_path.rsplit("/", 1)[-1]: a.mirrors for a in acts}
    # the empty file and the missing one both carry the replica
    assert got == {
        "b.nc": ["https://mirror.invalid/b.nc"],
        "c.nc": ["https://mirror.invalid/c.nc"],
    }


def test_new_version_actions():
    from whoi_cmip.esgf import ESGF_FILES_SCHEMA
    from whoi_cmip.repairs import new_version_actions

    facets = dict.fromkeys(QUERY_FACETS, "x")
    other = {**facets, "source_id": "y"}
    cmp_ = pl.DataFrame(
        [
            {
                **facets,
                "version": "v1",
                "esgf_status": "ok",
                "superseded": True,
                "latest_version": "v2",
            },
            # latest already held: nothing to fetch
            {
                **other,
                "version": "v2",
                "esgf_status": "ok",
                "superseded": True,
                "latest_version": "v2",
            },
        ]
    )

    def f(fac, version, name, **kw):
        row = dict.fromkeys(ESGF_FILES_SCHEMA)
        row.update(
            fac,
            version=version,
            name=name,
            activity_id="CMIP",
            institution_id="I",
            size_bytes=1,
            checksum="c",
            checksum_type="SHA256",
            url=f"https://n/{name}",
            urls=[],
            globus_urls=[f"globus:g/{name}"],
            retracted=False,
        )
        row.update(kw)
        return row

    files = pl.DataFrame(
        [
            f(facets, "v1", "old.nc"),
            f(facets, "v2", "a.nc"),
            f(facets, "v2", "b.nc", checksum=None),
            f(other, "v2", "c.nc"),
        ],
        schema=ESGF_FILES_SCHEMA,
        orient="row",
    )
    acts = new_version_actions(cmp_, files)
    assert [(a.action, a.reason) for a in acts] == [
        ("redownload", "new_version"),
        ("report_only", "new_version_no_usable_esgf_record"),
    ]
    assert acts[0].drs_rel_path == "CMIP/I/x/x/x/x/x/x/v2/a.nc"
    assert acts[0].globus == ["globus:g/a.nc"]
