import plan_additions
import pytest
from conftest import FakeIndex, esgf_docs

from whoi_cmip.esgf import discover
from whoi_cmip.manifest import CoreManifest, RepairManifest, dump, load

SHA = "ab" * 32


@pytest.fixture
def index(fake_esgf):
    docs = list(fake_esgf.docs)
    docs += esgf_docs(
        "CESM2", "Amon", "uas", "v20190308", [("uas_a.nc", 9, SHA)], latest=False
    )
    docs += esgf_docs("CESM2", "Amon", "uas", "v20210101", [("uas_b.nc", 10, SHA)])
    docs += esgf_docs(
        "CESM2", "Amon", "vas", "v20190308", [("vas_a.nc", 5, SHA)], retracted=True
    )
    return FakeIndex(docs)


def test_discover_partial_facets(index):
    found = discover(index, "u", {"source_id": "CESM2", "table_id": "Amon"})
    names = {d["variable_id"] for d in found}
    # latest only; retracted vas dropped; old psl version is not latest
    assert {"tas", "pr", "psl", "uas"} <= names
    assert "vas" not in names
    assert "latest" in index.calls[0] and "variable_id" not in index.calls[0]


def test_plan_additions(index, messy_scan, tmp_path):
    core = CoreManifest.model_validate(
        {
            "requirements": [
                {
                    "name": "winds",
                    "facets": {
                        "source_id": "CESM2",
                        "table_id": "Amon",
                        "variable_id": ["tas", "uas", "vas"],
                    },
                }
            ]
        }
    )
    cpath = dump(core, tmp_path / "core.yaml")
    out = tmp_path / "add.yaml"
    args = [
        "--core",
        str(cpath),
        "--scan",
        str(messy_scan),
        "--index-url",
        "u",
        "--work",
        str(tmp_path / "w"),
        "--out",
        str(out),
        "--min-interval",
        "0",
    ]
    assert plan_additions.main(args, fetcher=index) == 0
    m = load(out, RepairManifest)
    # tas is held; vas retracted; uas: newest (latest) version only
    assert [(a.action, a.reason, a.drs_rel_path) for a in m.actions] == [
        (
            "redownload",
            "new_dataset",
            "CMIP/NCAR/CESM2/historical/r1i1p1f1/Amon/uas/gn/v20210101/uas_b.nc",
        )
    ]
    assert out.with_suffix(".md").exists()


def test_plan_additions_needs_requirements(messy_scan, tmp_path):
    args = [
        "--core",
        "manifests/core.yaml",
        "--scan",
        str(messy_scan),
        "--index-url",
        "u",
        "--work",
        str(tmp_path),
        "--out",
        str(tmp_path / "a.yaml"),
    ]
    with pytest.raises(SystemExit):
        plan_additions.main(args, fetcher=FakeIndex([]))
