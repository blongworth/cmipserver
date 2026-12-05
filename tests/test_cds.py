"""CDS (ERA5) updates: manifest, planning, checks, download, install,
promote. All offline: synthetic new-CDS NetCDFs and a fake fetcher stand in
for the Copernicus CDS."""

import json
from datetime import UTC, date, datetime
from pathlib import Path

import download_product
import netCDF4
import numpy as np
import plan_moves
import plan_product
import polars as pl
import pytest
import yaml
from pydantic import ValidationError

from whoi_cmip import cds
from whoi_cmip.download import FetchError, run
from whoi_cmip.manifest import (
    FetchItem,
    FetchManifest,
    MoveManifest,
    ProductManifest,
    load,
)
from whoi_cmip.moves import (
    auto_approvable,
    plan_install_moves,
    plan_replace_moves,
)

REPO = Path(__file__).resolve().parents[1]
HOURS = ["00:00", "06:00", "12:00", "18:00"]
TODAY = date(2026, 11, 19)  # newest final month: 2026-08

SPEC = {
    "schema_version": 1,
    "product": "era5",
    "title": "TEST ERA5",
    "version": "v1",
    "store_dir": "era5/reanalysis",
    "source": {"kind": "cds", "final_lag_months": 3},
    "groups": [
        {
            "remote_dir": "single-levels/6hr",
            "frequency": "6hr",
            "level": "sfc",
            "path_template": "{remote_dir}/{variable}/{file}",
            "file_pattern": "{date:%Y-%m-%d}_{variable}.nc",
            "variables": ["2m_temperature"],
            "cds": {
                "dataset": "reanalysis-era5-single-levels",
                "product_type": "reanalysis",
                "start": "1979-01-01",
                "request": {"time": HOURS},
            },
        },
        {
            "remote_dir": "single-levels/monthly-means",
            "frequency": "mon",
            "level": "sfc",
            "path_template": "{remote_dir}/{variable}/{file}",
            "file_pattern": "{year}_{variable}.nc",
            "years": [1979, None],
            "variables": ["2m_temperature"],
            "cds": {
                "dataset": "reanalysis-era5-single-levels-monthly-means",
                "product_type": "monthly_averaged_reanalysis",
                "start": "1979-01-01",
                "request": {"time": "00:00"},
            },
        },
        {  # frozen history: no cds block, never planned
            "remote_dir": "single-levels/3hr",
            "frequency": "3hr",
            "level": "sfc-1deg",
            "path_template": "{remote_dir}/{variable}/{file}",
            "file_pattern": "{variable}_{date:%Y-%m}.nc",
            "variables": ["T2m"],
            "aliases": {"T2m": "2m_temperature"},
        },
    ],
}
DAY = "era5/reanalysis/single-levels/6hr/2m_temperature/{}_2m_temperature.nc"
YEAR = "era5/reanalysis/single-levels/monthly-means/2m_temperature/{}_2m_temperature.nc"


def write_cds_nc(
    path: Path,
    times: list[datetime],
    expver: str | list[str] = "0001",
    shape=(3, 4),
    var="t2m",
    units="K",
    value: float | list[float] = 280.0,
) -> Path:
    """A small file in the new-CDS layout: valid_time, number, expver."""
    path.parent.mkdir(parents=True, exist_ok=True)
    ev = [expver] * len(times) if isinstance(expver, str) else expver
    vals = [value] * len(times) if isinstance(value, float) else value
    with netCDF4.Dataset(path, "w") as ds:
        ds.createDimension("valid_time", len(times))
        ds.createDimension("latitude", shape[0])
        ds.createDimension("longitude", shape[1])
        t = ds.createVariable("valid_time", "i8", ("valid_time",))
        t.units = "seconds since 1970-01-01"
        t.calendar = "proleptic_gregorian"
        t[:] = [int(x.replace(tzinfo=UTC).timestamp()) for x in times]
        ds.createVariable("latitude", "f8", ("latitude",))[:] = np.arange(shape[0])
        ds.createVariable("longitude", "f8", ("longitude",))[:] = np.arange(shape[1])
        ds.createVariable("number", "i8")[...] = 0
        e = ds.createVariable("expver", str, ("valid_time",))
        for i, x in enumerate(ev):
            e[i] = x
        v = ds.createVariable(var, "f4", ("valid_time", "latitude", "longitude"))
        v.units = units
        v[:] = np.array(vals, dtype="f4")[:, None, None] * np.ones((1, *shape))
    return path


def day_times(d: date) -> list[datetime]:
    return [datetime(d.year, d.month, d.day, h) for h in (0, 6, 12, 18)]


def month_times(y: int, n: int) -> list[datetime]:
    return [datetime(y, m, 1) for m in range(1, n + 1)]


@pytest.fixture
def spec(tmp_path) -> Path:
    p = tmp_path / "era5.yaml"
    p.write_text(yaml.safe_dump(SPEC))
    return p


@pytest.fixture
def m(spec) -> ProductManifest:
    return load(spec, ProductManifest)


# --- manifest ----------------------------------------------------------------


def test_repo_era5_manifest_loads():
    m = load(REPO / "manifests/products/era5.yaml", ProductManifest)
    assert m.is_cds and m.store_prefix == "era5/reanalysis"
    fetchable = sorted(g.remote_dir for g in m.groups if g.cds)
    assert fetchable == [
        "pressure-levels/monthly-means",
        "single-levels/1hr",
        "single-levels/monthly-means",
    ]
    assert m.source.auto_install == "none"  # turned on by hand (ladder L4)


def test_store_dir_in_expand(m):
    rows = m.expand()  # year groups only ({date} groups are not expanded)
    assert rows and all(r["rel_path"].startswith("era5/reanalysis/") for r in rows)
    assert all(r["url"] is None for r in rows)


@pytest.mark.parametrize(
    "change, msg",
    [
        (lambda s: s["source"].update(base_url="https://x.test/"), "base_url"),
        (lambda s: s.update(source={"kind": "https_index"}), "base_url"),
        (lambda s: s["groups"][0]["cds"]["request"].pop("time"), "time list"),
        (lambda s: s["groups"][0]["cds"]["request"].update(year="2020"), "planner"),
        (lambda s: s["groups"][2].update(years=[1979, None]), "open year range"),
        (
            lambda s: s["groups"][1].update(remote_dir="single-levels/6hr"),
            "distinct",
        ),
        (
            lambda s: s["groups"][0]["cds"].update(frozen_variables=["nope"]),
            "frozen_variables not in variables",
        ),
        (
            lambda s: s["groups"][0]["cds"].update(
                frozen_variables=s["groups"][0]["variables"]
            ),
            "every variable is frozen",
        ),
    ],
)
def test_manifest_rejects(change, msg):
    s = json.loads(json.dumps(SPEC))
    change(s)
    with pytest.raises(ValidationError, match=msg):
        ProductManifest.model_validate(s)


def test_cds_fetch_item_needs_content_fields():
    with pytest.raises(ValidationError, match="cds item needs"):
        FetchItem(rel_path="a/b.nc", request={"x": "y"}, cds_dataset="d")
    with pytest.raises(ValidationError, match="url or request"):
        FetchItem(rel_path="a/b.nc", size_bytes=1)


# --- dates and expected files ------------------------------------------------


@pytest.mark.parametrize(
    "today, lag, want",
    [
        (date(2026, 11, 19), 3, date(2026, 8, 31)),
        (date(2026, 2, 1), 3, date(2025, 11, 30)),
        (date(2024, 5, 31), 3, date(2024, 2, 29)),
        (date(2026, 11, 19), 0, date(2026, 11, 30)),
    ],
)
def test_final_through(today, lag, want):
    assert cds.final_through(today, lag) == want


def test_expected_days_and_year_files(m):
    exp = cds.expected(m, date(2025, 12, 30), date(2026, 8, 31))
    days = exp.filter(group="single-levels/6hr")
    assert days.height == 2 + 31 + 28 + 31 + 30 + 31 + 30 + 31 + 31
    first = days.sort("period").row(0, named=True)
    assert first["rel_path"] == DAY.format("2025-12-30")
    assert (first["n_steps"], first["time_first"], first["time_last"]) == (
        4,
        "2025-12-30T00:00:00",
        "2025-12-30T18:00:00",
    )
    req = json.loads(first["request"])
    assert req == {
        "product_type": ["reanalysis"],
        "variable": ["2m_temperature"],
        "year": ["2025"],
        "month": ["12"],
        "day": ["30"],
        "time": HOURS,
        "data_format": "netcdf",
        "download_format": "unarchived",
    }
    years = exp.filter(group="single-levels/monthly-means").sort("period")
    assert years["period"].to_list() == ["2025", "2026"]
    y26 = years.row(1, named=True)
    assert y26["n_steps"] == 8 and y26["time_last"] == "2026-08-01T00:00:00"
    assert json.loads(y26["request"])["month"] == [f"{i:02d}" for i in range(1, 9)]
    assert years.row(0, named=True)["n_steps"] == 12
    # the frozen 3hr group is never planned
    assert "single-levels/3hr" not in exp["group"].to_list()


def test_frozen_variables_are_not_planned():
    s = json.loads(json.dumps(SPEC))
    g = s["groups"][0]
    g["variables"] = [*g["variables"], "geopotential"]
    g["cds"]["frozen_variables"] = ["geopotential"]
    m = ProductManifest.model_validate(s)
    assert "geopotential" in m.groups[0].variables  # still catalogued
    exp = cds.expected(m, date(2026, 8, 30), date(2026, 8, 31))
    days = exp.filter(group=g["remote_dir"])
    assert days.height == 2 * (len(g["variables"]) - 1)
    assert "geopotential" not in days["variable_id"].to_list()


def test_expected_mid_month_end_drops_partial_month(m):
    exp = cds.expected(m, date(2026, 1, 1), date(2026, 8, 15))
    y = exp.filter(group="single-levels/monthly-means").row(0, named=True)
    assert y["n_steps"] == 7


# --- store status ------------------------------------------------------------


@pytest.fixture
def store(tmp_path) -> Path:
    s = tmp_path / "data"
    write_cds_nc(s / DAY.format("2026-08-29"), day_times(date(2026, 8, 29)))
    write_cds_nc(  # ERA5T
        s / DAY.format("2026-08-30"), day_times(date(2026, 8, 30)), expver="0005"
    )
    write_cds_nc(s / DAY.format("2026-07-01"), day_times(date(2026, 7, 1)))
    write_cds_nc(s / YEAR.format(2026), month_times(2026, 6))  # 6 of 8 months
    return s


def test_status(m, store):
    exp = cds.expected(m, date(2026, 8, 29), date(2026, 8, 31))
    st = cds.status(exp, m, store, check_expver=True)
    by = dict(zip(st["period"], st["status"]))
    assert by == {
        "2026-08-29": "present_ok",
        "2026-08-30": "present_preliminary",
        "2026-08-31": "missing",
        "2026": "present_incomplete",
    }
    refs = dict(zip(st["period"], st["reference_path"]))
    assert refs["2026-08-31"] == str(store / DAY.format("2026-08-29"))
    assert refs["2026-08-30"] == str(store / DAY.format("2026-08-30"))  # replaced
    # without the expver check, the ERA5T day passes as present
    st2 = cds.status(exp, m, store)
    assert dict(zip(st2["period"], st2["status"]))["2026-08-30"] == "present_ok"


def test_reference_outside_window(m, store):
    exp = cds.expected(m, date(2026, 8, 31), date(2026, 8, 31))
    st = cds.status(exp, m, store).filter(group="single-levels/6hr")
    # newest file in the variable's directory (2026-08-30), from a listing
    assert st["reference_path"].to_list() == [str(store / DAY.format("2026-08-30"))]


def test_fetch_items(m, store):
    exp = cds.expected(m, date(2026, 8, 29), date(2026, 8, 31))
    items = cds.fetch_items(cds.status(exp, m, store, check_expver=True), m)
    got = {i.rel_path: (i.replaces, i.reason) for i in items}
    assert got == {
        DAY.format("2026-08-30"): (True, "present_preliminary"),
        DAY.format("2026-08-31"): (False, "missing"),
        YEAR.format(2026): (True, "present_incomplete"),
    }
    assert all(i.expver == "0001" and i.url is None for i in items)


# --- content check -----------------------------------------------------------


def _item(rel, n, first, last, ref=None, replaces=False, day=True) -> FetchItem:
    req = {"day": ["01"]} if day else {"month": ["01"]}
    return FetchItem(
        rel_path=rel,
        cds_dataset="d",
        request=req,
        n_steps=n,
        time_first=first,
        time_last=last,
        expver="0001",
        reference_path=ref,
        replaces=replaces,
    )


def test_check_fetched(tmp_path, store):
    d = date(2026, 8, 31)
    it = _item("x.nc", 4, "2026-08-31T00:00:00", "2026-08-31T18:00:00")
    ok = write_cds_nc(tmp_path / "ok.nc", day_times(d))
    assert cds.check_fetched(ok, it) is None
    t5 = write_cds_nc(tmp_path / "t5.nc", day_times(d), expver="0005")
    assert "expver" in cds.check_fetched(t5, it)
    short = write_cds_nc(tmp_path / "short.nc", day_times(d)[:3])
    assert "3 time steps" in cds.check_fetched(short, it)
    wrong_day = write_cds_nc(tmp_path / "wd.nc", day_times(date(2026, 8, 30)))
    assert "time 2026-08-30" in cds.check_fetched(wrong_day, it)
    ref = str(store / DAY.format("2026-08-29"))
    it_ref = it.model_copy(update={"reference_path": ref})
    assert cds.check_fetched(ok, it_ref) is None
    grid = write_cds_nc(tmp_path / "grid.nc", day_times(d), shape=(5, 4))
    assert "grid" in cds.check_fetched(grid, it_ref)
    units = write_cds_nc(tmp_path / "units.nc", day_times(d), units="degC")
    assert "units" in cds.check_fetched(units, it_ref)
    name = write_cds_nc(tmp_path / "name.nc", day_times(d), var="t")
    assert "not in reference" in cds.check_fetched(name, it_ref)


def test_check_monthly_compares_dates_only(tmp_path):
    # accumulations are stamped 06:00 in new-CDS monthly means
    times = [datetime(2026, mo, 1, 6) for mo in range(1, 9)]
    f = write_cds_nc(tmp_path / "tp.nc", times, var="tp", units="m")
    it = _item("x.nc", 8, "2026-01-01T00:00:00", "2026-08-01T00:00:00", day=False)
    assert cds.check_fetched(f, it) is None


def test_check_year_rewrite_keeps_final_months(tmp_path):
    old = write_cds_nc(
        tmp_path / "old.nc",
        month_times(2025, 12),
        expver=["0001"] * 10 + ["0005"] * 2,
        value=[float(i) for i in range(12)],
    )
    it = _item(
        "x.nc",
        12,
        "2025-01-01T00:00:00",
        "2025-12-01T00:00:00",
        ref=str(old),
        replaces=True,
        day=False,
    )
    # final Nov-Dec differ from ERA5T: fine; Jan-Oct unchanged: fine
    new_vals = [float(i) for i in range(10)] + [50.0, 51.0]
    good = write_cds_nc(tmp_path / "good.nc", month_times(2025, 12), value=new_vals)
    assert cds.check_fetched(good, it) is None
    bad_vals = [99.0] + new_vals[1:]
    bad = write_cds_nc(tmp_path / "bad.nc", month_times(2025, 12), value=bad_vals)
    assert "differs from the replaced file" in cds.check_fetched(bad, it)


# --- download ----------------------------------------------------------------


class FakeCds:
    """Writes a file for each request from ``make(item, target)``."""

    def __init__(self, make, fail=()):
        self.make, self.fail, self.calls = make, set(fail), []

    def __call__(self, item, target):
        self.calls.append(item.rel_path)
        if item.rel_path in self.fail:
            raise FetchError("request failed")
        self.make(item, target)


def _good(item, target):
    d = date.fromisoformat(item.time_first[:10])
    write_cds_nc(target, day_times(d))


def _fetch_manifest(items) -> FetchManifest:
    return FetchManifest(
        created=datetime(2026, 11, 19, tzinfo=UTC),
        created_by="test",
        product="era5",
        spec="x",
        items=items,
    )


def test_download_cds(tmp_path, m, store):
    exp = cds.expected(m, date(2026, 8, 30), date(2026, 8, 31)).filter(
        group="single-levels/6hr"
    )
    fm = _fetch_manifest(cds.fetch_items(cds.status(exp, m, store, True), m))
    stage = tmp_path / "staging"
    from whoi_cmip.products import check_fetched

    fake = FakeCds(_good, fail={DAY.format("2026-08-31")})
    res = run(
        fm, stage, None, execute=True, check=check_fetched, fetcher=fake, workers=2
    )
    by = {r.drs_rel_path: r for r in res}
    assert by[DAY.format("2026-08-30")].status == "downloaded"
    assert by[DAY.format("2026-08-30")].size_bytes > 0
    bad = by[DAY.format("2026-08-31")]
    assert bad.status == "error" and "request failed" in bad.error
    assert not (stage / (DAY.format("2026-08-31") + ".part")).exists()
    # an ERA5T answer is rejected and kept as .bad
    t5 = FakeCds(lambda i, t: write_cds_nc(t, day_times(date(2026, 8, 31)), "0005"))
    stage2 = tmp_path / "staging2"
    res = run(fm, stage2, None, execute=True, check=check_fetched, fetcher=t5)
    assert {r.status for r in res} == {"content_bad"}
    assert (stage2 / (DAY.format("2026-08-31") + ".bad")).exists()


def test_download_cds_checks_one_at_a_time(tmp_path, m, store):
    # netCDF/HDF5 is not thread-safe: with workers > 1 the downloads overlap
    # but the content checks (NetCDF reads) must not.
    import threading
    import time

    exp = cds.expected(m, date(2026, 8, 27), date(2026, 8, 31)).filter(
        group="single-levels/6hr"
    )
    fm = _fetch_manifest(cds.fetch_items(cds.status(exp, m, store, True), m))
    assert len(fm.items) > 2
    from whoi_cmip.products import check_fetched

    lock = threading.Lock()
    active, peak = [0], [0]

    def check(path, item):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.05)
        try:
            return check_fetched(path, item)
        finally:
            with lock:
                active[0] -= 1

    # Like cdsapi, the fetcher only writes bytes (the files are made here,
    # one at a time: writing NetCDF from several threads crashes too).
    import shutil

    made = {}
    for i, it in enumerate(fm.items):
        made[it.rel_path] = tmp_path / f"made{i}.nc"
        _good(it, made[it.rel_path])

    def fetch(item, target):
        time.sleep(0.02)
        shutil.copyfile(made[item.rel_path], target)

    res = run(
        fm, tmp_path / "s", None, execute=True, check=check, fetcher=fetch, workers=4
    )
    assert {r.status for r in res} == {"downloaded"}
    assert peak[0] == 1


def test_download_cds_needs_check_and_fetcher(tmp_path):
    it = _item(DAY.format("2026-08-31"), 4, "2026-08-31T00:00:00", "x")
    res = run(_fetch_manifest([it]), tmp_path / "s", None, execute=True)
    assert res[0].status == "error" and "fetcher" in res[0].error


def test_download_product_cli(tmp_path, spec, store):
    f = tmp_path / "fetch.yaml"
    plan_product.main(
        [
            "--product",
            str(spec),
            "--store-root",
            str(store),
            "--out",
            str(tmp_path / "plan"),
            "--fetch-out",
            str(f),
            "--window",
            "2026-08-31",
            "2026-08-31",
            "--today",
            TODAY.isoformat(),
            "--group",
            "single-levels/6hr",
        ]
    )
    log = tmp_path / "dl.parquet"
    args = ["--fetch", str(f), "--staging-root", str(tmp_path / "s"), "--log", str(log)]
    assert download_product.main(args, fetcher=FakeCds(_good)) == 0  # dry run
    assert set(pl.read_parquet(log)["status"]) == {"would_download"}
    rc = download_product.main([*args, "--execute"], fetcher=FakeCds(_good))
    assert rc == 0
    assert set(pl.read_parquet(log)["status"]) == {"downloaded"}


# --- plan_product CLI ----------------------------------------------------------


def test_plan_product_cds(tmp_path, spec, store, capsys):
    out, f = tmp_path / "plan", tmp_path / "fetch.yaml"
    base = ["--product", str(spec), "--store-root", str(store), "--out", str(out)]
    rc = plan_product.main(
        [*base, "--fetch-out", str(f), "--today", TODAY.isoformat(), "--check-expver"]
    )
    assert rc == 0 and "verdict: partial" in capsys.readouterr().out
    fm = load(f, FetchManifest)
    rels = {i.rel_path for i in fm.items}
    # default window: 2025-09-01 .. 2026-08-31
    assert DAY.format("2025-09-01") in rels and DAY.format("2026-08-31") in rels
    assert DAY.format("2026-08-29") not in rels  # present and final
    assert YEAR.format(2026) in rels and YEAR.format(2025) in rels
    md = out.with_suffix(".md").read_text()
    assert "present_preliminary (1)" in md
    with pytest.raises(SystemExit):  # not final yet
        plan_product.main(
            [
                *base,
                "--today",
                TODAY.isoformat(),
                "--window",
                "2026-09-01",
                "2026-09-02",
            ]
        )


# --- install, replace, auto-approve ------------------------------------------


def _staged_items(tmp_path, store):
    stage = tmp_path / "staging"
    add = _item(DAY.format("2026-08-31"), 4, "2026-08-31T00:00:00", "x")
    rep = _item(DAY.format("2026-08-30"), 4, "x", "x", replaces=True)
    for it in (add, rep):
        (stage / it.rel_path).parent.mkdir(parents=True, exist_ok=True)
        (stage / it.rel_path).write_bytes(b"new")
    return stage, _fetch_manifest([add, rep])


def test_install_skips_replacements(tmp_path, store):
    stage, fm = _staged_items(tmp_path, store)
    moves, report = plan_install_moves(fm, str(stage), str(store))
    assert [m.dst for m in moves] == [str(store / DAY.format("2026-08-31"))]
    assert sorted(report["status"]) == ["planned", "replacement"]


def test_replace_moves(tmp_path, store):
    stage, fm = _staged_items(tmp_path, store)
    q = tmp_path / "quarantine"
    moves, report = plan_replace_moves(fm, str(stage), str(store), str(q))
    live = str(store / DAY.format("2026-08-30"))
    assert [(m.kind, m.src, m.dst) for m in moves] == [
        ("quarantine", live, str(q / "20261119T000000Z" / DAY.format("2026-08-30"))),
        ("install", str(stage / DAY.format("2026-08-30")), live),
    ]
    assert set(report["status"]) == {"planned"}
    MoveManifest(  # order passes the vacate-then-refill rule
        created=datetime.now(UTC), created_by="t", description="d", moves=moves
    )


def test_auto_approvable(tmp_path, store):
    stage, fm = _staged_items(tmp_path, store)
    moves, report = plan_install_moves(fm, str(stage), str(store))
    clean = pl.DataFrame({"status": ["downloaded", "downloaded"]})
    assert auto_approvable("additions", moves, report, clean) is None
    assert "auto_install" in auto_approvable("none", moves, report, clean)
    assert "download log" in auto_approvable("additions", moves, report, None)
    dirty = pl.DataFrame({"status": ["downloaded", "content_bad"]})
    assert "bad download" in auto_approvable("additions", moves, report, dirty)
    # a collision (file appeared on the store) blocks it
    (store / DAY.format("2026-08-31")).write_bytes(b"x")
    moves, report = plan_install_moves(fm, str(stage), str(store))
    assert "not planned" in auto_approvable("additions", moves, report, clean)


@pytest.mark.parametrize("policy, approved", [("none", False), ("additions", True)])
def test_plan_moves_auto_approve_cli(tmp_path, store, policy, approved):
    s = json.loads(json.dumps(SPEC))
    s["source"]["auto_install"] = policy
    spec = tmp_path / "spec.yaml"
    spec.write_text(yaml.safe_dump(s))
    stage, fm = _staged_items(tmp_path, store)
    f = tmp_path / "fetch.yaml"
    from whoi_cmip.manifest import dump

    dump(fm.model_copy(update={"spec": str(spec)}), f)
    log = tmp_path / "dl.parquet"
    pl.DataFrame({"status": ["downloaded", "downloaded"]}).write_parquet(log)
    out = tmp_path / "moves.yaml"
    rc = plan_moves.main(
        [
            "install",
            "--fetch",
            str(f),
            "--staging-root",
            str(stage),
            "--store-root",
            str(store),
            "--download-log",
            str(log),
            "--auto-approve",
            "--out",
            str(out),
        ]
    )
    assert rc == 0
    mm = load(out, MoveManifest)
    assert mm.approved is approved
    assert all(mv.kind == "install" for mv in mm.moves)
    if approved:
        assert mm.approved_by.startswith("auto (auto_install: additions")
