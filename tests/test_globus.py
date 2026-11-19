import hashlib
import os
from datetime import datetime

import download_globus
import polars as pl
import pytest
from pydantic import ValidationError

from whoi_cmip import globus
from whoi_cmip.esgf import QUERY_FACETS, file_records
from whoi_cmip.manifest import (
    FetchItem,
    FetchManifest,
    GlobusConfig,
    RepairAction,
    RepairManifest,
    Source,
    dump,
    load,
)
from whoi_cmip.products import remote_status

SRC = "11111111-1111-1111-1111-111111111111"
SRC2 = "22222222-2222-2222-2222-222222222222"
DST = "33333333-3333-3333-3333-333333333333"
NOW = datetime(2026, 12, 2, 12, 0)


def config(stage, **over):
    d = {
        "client_id": "44444444-4444-4444-4444-444444444444",
        "destination": {
            "id": DST,
            "staging_root": str(stage),
            "collection_path": "/vast/staging",
        },
        "sources": {
            "esgf_a": {
                "id": SRC,
                "https_prefix": "https://a.example/thredds/fileServer/",
                "path_prefix": "/data/",
            },
            "esgf_b": {"id": None, "https_prefix": "https://b.example/files/"},
            "gdex": {"id": SRC2},
        },
    }
    d.update(over)
    return GlobusConfig.model_validate(d)


def sha(b):
    return hashlib.sha256(b).hexdigest()


def action(name, data, url, globus_urls=(), mirrors=()):
    return RepairAction(
        action="redownload",
        reason="missing_local",
        drs_rel_path=f"CMIP6/x/{name}",
        url=url,
        mirrors=list(mirrors),
        globus=list(globus_urls),
        checksum=sha(data),
        checksum_type="SHA256",
        size_bytes=len(data),
    )


class FakeTransfer:
    """Copies ``payloads`` (by source path) to the local staging dir that the
    destination collection path maps to. ``corrupt`` paths get bad bytes."""

    def __init__(self, cfg, payloads, corrupt=(), status="SUCCEEDED", dirs=None):
        self.cfg, self.payloads, self.corrupt = cfg, payloads, set(corrupt)
        self.submitted = []
        self.state = status
        self.dirs = dirs or {}

    def local(self, dst):
        d = self.cfg.destination
        return d.staging_root + dst.removeprefix(d.collection_path)

    def submit(self, source, destination, files, label):
        self.submitted.append((source, destination, files, label))
        for src, dst, _, _ in files:
            data = self.payloads[src]
            if src in self.corrupt:
                data = b"x" * len(data)
            p = self.local(dst)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.write(data)
        return f"task-{len(self.submitted)}"

    def task(self, task_id):
        return {"status": self.state, "files": 1, "files_transferred": 1}

    def ls(self, collection, path):
        return self.dirs[(collection, path)]


# --- config ------------------------------------------------------------------


def test_repo_config_valid():
    cfg = load("manifests/globus.yaml", GlobusConfig)
    assert cfg.destination.staging_root == "/proj/cmip6/tmp/staging"


@pytest.mark.parametrize(
    "patch",
    [
        {"client_id": "not-a-uuid"},
        {"sources": {"bad key": {"id": SRC}}},
        {"sources": {"x": {"id": SRC, "https_prefix": "http://x/"}}},
        {"sources": {"x": {"id": SRC, "path_prefix": "data/"}}},
        {"destination": {"id": DST, "staging_root": "rel", "collection_path": "/"}},
    ],
)
def test_config_errors(tmp_path, patch):
    with pytest.raises(ValidationError):
        config(tmp_path, **patch)


def test_source_globus_kind():
    Source(kind="globus", base_url="globus://gdex/ds633.0/")
    for bad in ["https://x/", "globus://gdex", "globus:///x/"]:
        with pytest.raises(ValidationError):
            Source(kind="globus", base_url=bad)
    with pytest.raises(ValidationError):
        Source(kind="https_index", base_url="globus://gdex/x/")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"kind": "globus"},  # base_url required
        {"kind": "https_index"},
        {"kind": "cds", "base_url": "https://x.test/"},  # cds takes none
        {"kind": "cds", "base_url": "globus://gdex/x/"},
        {"kind": "cds", "final_lag_months": -1},
    ],
)
def test_source_kinds_refused(kwargs):
    with pytest.raises(ValidationError):
        Source(**kwargs)


def test_source_kinds_ok():
    assert Source(kind="cds").base_url is None
    Source(kind="https_index", base_url="https://x.test/")
    Source(kind="globus", base_url="globus://gdex/ds633.0/")


# --- resolving sources ---------------------------------------------------------


def test_resolve(tmp_path):
    cfg = config(tmp_path)
    assert globus.resolve(f"globus:{SRC}/css03/a.nc", cfg) == globus.Loc(
        "esgf_a", SRC, "/css03/a.nc"
    )
    other = "55555555-5555-5555-5555-555555555555"
    assert globus.resolve(f"globus:{other}/p/a.nc", cfg).key == other
    assert globus.resolve(
        "https://a.example/thredds/fileServer/CMIP6/a.nc", cfg
    ) == globus.Loc("esgf_a", SRC, "/data/CMIP6/a.nc")
    assert globus.resolve("globus://gdex/ds633.0/f.nc", cfg).collection == SRC2
    assert globus.resolve("globus://nope/f.nc", cfg) is None
    assert globus.resolve("https://c.example/a.nc", cfg) is None


def test_source_of_order_and_unset(tmp_path):
    cfg = config(tmp_path)
    # unset collection (b) is passed over for a mirror on a configured one
    a = action(
        "a.nc",
        b"1",
        "https://b.example/files/a.nc",
        mirrors=["https://a.example/thredds/fileServer/a.nc"],
    )
    assert globus.source_of(a, cfg)[0].key == "esgf_a"
    b = action("b.nc", b"1", "https://b.example/files/b.nc")
    assert globus.source_of(b, cfg) == (None, "collection id not set: esgf_b")
    c = action("c.nc", b"1", "https://c.example/c.nc")
    assert globus.source_of(c, cfg) == (None, "no globus source")


def test_dest_root(tmp_path):
    cfg = config(tmp_path)
    assert globus.dest_root(cfg, tmp_path / "g1") == "/vast/staging/g1"
    with pytest.raises(ValueError, match="not under"):
        globus.dest_root(cfg, tmp_path.parent)


# --- plan, submit, finalize -------------------------------------------------------


@pytest.fixture
def setup(tmp_path):
    stage = tmp_path / "staging"
    stage.mkdir()
    cfg = config(stage)
    data = {"a.nc": b"a" * 100, "b.nc": b"b" * 50, "c.nc": b"c" * 10}
    acts = [
        action("a.nc", data["a.nc"], "https://x/a.nc", [f"globus:{SRC}/d/a.nc"]),
        action("b.nc", data["b.nc"], "https://a.example/thredds/fileServer/b.nc"),
        action("c.nc", data["c.nc"], "https://c.example/c.nc"),
    ]
    payloads = {"/d/a.nc": data["a.nc"], "/data/b.nc": data["b.nc"]}
    return stage, cfg, acts, payloads, data


def test_plan_groups_and_remainder(setup):
    stage, cfg, acts, _, _ = setup
    (stage / "CMIP6/x").mkdir(parents=True)
    (stage / "CMIP6/x/a.nc").write_bytes(b"a" * 100)  # already staged
    p = globus.plan(acts + acts[:1], stage, cfg)
    assert [a.rel_path for a in p.present] == ["CMIP6/x/a.nc"]
    assert list(p.batches) == ["esgf_a"]
    (b,) = p.batches["esgf_a"].files
    assert b[1:] == ("/data/b.nc", "/vast/staging/CMIP6/x/b.nc.part")
    assert [(a.rel_path, w) for a, w in p.https] == [
        ("CMIP6/x/c.nc", "no globus source")
    ]


def test_plan_refuses_protected(tmp_path):
    data = tmp_path / "data"
    cfg = config(data / "staging")
    with pytest.raises(ValueError, match="protected"):
        globus.plan([], data / "staging", cfg, [data])


def test_submit_then_finalize(setup):
    stage, cfg, acts, payloads, data = setup
    t = FakeTransfer(cfg, payloads, corrupt={"/data/b.nc"})
    p = globus.plan(acts, stage, cfg)
    rows = globus.submit(p, cfg, t, "test")
    assert [r["n_files"] for r in rows] == [2]
    (src, dst, files, label) = t.submitted[0]
    assert (src, dst, label) == (SRC, DST, "test esgf_a")
    assert files[0][2:] == (sha(data["a.nc"]), "SHA256")
    res = {r.drs_rel_path: r for r in globus.finalize(acts, stage)}
    assert res["CMIP6/x/a.nc"].status == "downloaded"
    assert (stage / "CMIP6/x/a.nc").read_bytes() == data["a.nc"]
    assert res["CMIP6/x/b.nc"].status == "checksum_mismatch"
    assert (stage / "CMIP6/x/b.nc.bad").exists()
    assert not (stage / "CMIP6/x/b.nc").exists()
    assert res["CMIP6/x/c.nc"].status == "error"  # HTTPS remainder
    # a second plan never resends a finished file
    p2 = globus.plan(acts, stage, cfg)
    assert [a.rel_path for a in p2.present] == ["CMIP6/x/a.nc"]
    # finalize again: present file re-verified, not touched
    again = {r.drs_rel_path: r.status for r in globus.finalize(acts, stage)}
    assert again["CMIP6/x/a.nc"] == "present_ok"


def test_submit_needs_destination_id(setup):
    stage, cfg, acts, _, _ = setup
    cfg.destination.id = None
    with pytest.raises(ValueError, match="destination"):
        globus.submit(globus.plan(acts, stage, cfg), cfg, FakeTransfer(cfg, {}), "t")


# --- script ------------------------------------------------------------------------


def write_cfg(cfg, path):
    dump(cfg, path)
    return str(path)


def test_script_flow(setup, tmp_path):
    stage, cfg, acts, payloads, _ = setup
    man = RepairManifest(created=NOW, created_by="t", actions=acts)
    mpath = dump(man, tmp_path / "repairs.yaml")
    cpath = write_cfg(cfg, tmp_path / "globus.yaml")
    common = ["--repairs", str(mpath), "--staging-root", str(stage)]
    tasks, log, rem = (tmp_path / n for n in ("t.parquet", "l.parquet", "r.yaml"))
    t = FakeTransfer(cfg, payloads, status="ACTIVE")

    def run(*a):
        return download_globus.main(["--config", cpath, *a], transfer=t)

    assert run("plan", *common, "--https-out", str(rem)) == 0
    assert [a.rel_path for a in load(rem, RepairManifest).actions] == ["CMIP6/x/c.nc"]
    assert run("submit", *common, "--tasks", str(tasks)) == 0  # dry run
    assert t.submitted == [] and not tasks.exists()
    assert run("submit", *common, "--tasks", str(tasks), "--execute") == 0
    assert pl.read_parquet(tasks)["task_id"].to_list() == ["task-1"]
    assert run("status", "--tasks", str(tasks)) == 0
    # refuses while a task runs
    assert run("finalize", *common, "--tasks", str(tasks), "--log", str(log)) == 1
    assert not log.exists()
    t.state = "SUCCEEDED"
    assert run("finalize", *common, "--tasks", str(tasks), "--log", str(log)) == 1
    df = pl.read_parquet(log)
    assert dict(zip(df["drs_rel_path"], df["status"])) == {
        "CMIP6/x/a.nc": "downloaded",
        "CMIP6/x/b.nc": "downloaded",
        "CMIP6/x/c.nc": "error",
    }


# --- products ------------------------------------------------------------------------


def test_globus_remote_status(tmp_path):
    cfg = config(tmp_path)
    t = FakeTransfer(
        cfg,
        {},
        dirs={
            (SRC2, "/ds633.0/2023/"): [
                {
                    "name": "f.nc",
                    "type": "file",
                    "size": 123,
                    "last_modified": "2024-01-02 03:04:05+00:00",
                },
                {"name": "sub", "type": "dir", "size": 0},
            ]
        },
    )
    exp = pl.DataFrame(
        {
            "url": [
                "globus://gdex/ds633.0/2023/f.nc",
                "globus://gdex/ds633.0/2023/g.nc",
            ],
            "remote_path": ["2023/f.nc", "2023/g.nc"],
            "rel_path": ["reanalysis/p/2023/f.nc", "reanalysis/p/2023/g.nc"],
            "product": ["p", "p"],
            "frequency": ["mon", "mon"],
            "level": ["sfc", "sfc"],
            "variable_id": ["t", "t"],
            "year": [2023, 2023],
            "expect_units": [None, None],
        }
    )

    class NoHead(globus.GlobusRemote):
        def head(self, url):
            raise AssertionError("no HEAD for globus listings")

    st = remote_status(exp, "globus://gdex/ds633.0/", NoHead(cfg, t))
    assert st["in_upstream"].to_list() == [True, False]
    assert st["size_bytes"].to_list() == [123, None]
    assert st["remote_mtime"][0] == "2024-01-02T03:04:05+00:00"


def test_fetch_manifest_via_globus(tmp_path):
    stage = tmp_path / "staging"
    stage.mkdir()
    cfg = config(stage)
    item = FetchItem(
        url="globus://gdex/ds633.0/f.nc", rel_path="reanalysis/p/f.nc", size_bytes=3
    )
    m = FetchManifest(created=NOW, created_by="t", product="p", spec="s", items=[item])
    p = globus.plan(m.items, stage, cfg)
    assert p.batches["gdex"].files[0][1] == "/ds633.0/f.nc"
    globus.submit(p, cfg, FakeTransfer(cfg, {"/ds633.0/f.nc": b"abc"}), "t")
    (r,) = globus.finalize(m.items, stage)  # no checksum: size, sha256 logged
    assert r.status == "downloaded" and r.digest == sha(b"abc")


# --- ESGF records ------------------------------------------------------------------------


def test_file_records_keep_globus_urls():
    facets = dict.fromkeys(QUERY_FACETS, "x")
    doc = {
        "title": "a.nc",
        "version": "20190101",
        "size": 1,
        "checksum": ["abc"],
        "checksum_type": ["SHA256"],
        "data_node": "n1",
        "url": [
            "https://n1/a.nc|application/netcdf|HTTPServer",
            f"globus:{SRC}/css03/a.nc|Globus|Globus",
        ],
    }
    rep = {
        **doc,
        "replica": True,
        "data_node": "n2",
        "url": [
            "https://n2/a.nc|application/netcdf|HTTPServer",
            f"globus:{SRC2}/b/a.nc|Globus|Globus",
        ],
    }
    (r,) = file_records(facets, [rep, doc])
    assert r["globus_urls"] == [f"globus:{SRC}/css03/a.nc", f"globus:{SRC2}/b/a.nc"]
    assert r["urls"] == ["https://n1/a.nc", "https://n2/a.nc"]


def test_download_product_refuses_globus(tmp_path):
    import download_product

    item = FetchItem(
        url="globus://gdex/f.nc", rel_path="reanalysis/p/f.nc", size_bytes=3
    )
    m = FetchManifest(created=NOW, created_by="t", product="p", spec="s", items=[item])
    path = dump(m, tmp_path / "f.yaml")
    with pytest.raises(SystemExit):
        download_product.main(
            ["--fetch", str(path), "--staging-root", str(tmp_path / "s")]
        )
