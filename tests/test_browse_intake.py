"""The browse page's Python snippet (Get data tab) run through intake-esm.

Builds one catalog per product from tests/fixtures/sample_catalog.csv, plus a
product with several variables per file, and the site data from them with
summarize_catalog.py, so the page and the catalogs agree as in production.
For each search, the snippet's datasets (loading stubbed out) must be the
datasets the table lists. Playwright, as in test_browse_layout.py.
"""

from __future__ import annotations

import csv
import io
import json
import subprocess
import sys
from pathlib import Path

import polars as pl
import pytest
import summarize_catalog
from playwright.sync_api import expect
from test_browse_layout import WIDE, _open
from test_browse_page import CONFIG, MISSING, PAGE, REQUIRED, _Server

from whoi_cmip.catalog_schema import master_id_expr

FIXTURES = Path(__file__).resolve().parent / "fixtures"

pytestmark = pytest.mark.skipif(
    MISSING and not REQUIRED,
    reason="needs Chrome and a rendered site (quarto render site --no-execute)",
)


def _multi_rows(columns: list[str]) -> pl.DataFrame:
    """A GLORYS-like product: two variables per file, two files per dataset."""
    rows = []
    for level in ("sfc", "z"):
        for year in ("1993", "1994"):
            rows.append(
                {
                    "collection": "ocean_reanalysis",
                    "path": f"/proj/cmip6/data/ocean_reanalysis/multi/{level}/{year}/m_{year}.nc",
                    "variable_id": "so,thetao",
                    "product": "multi",
                    "frequency": "day",
                    "level": level,
                    "version": "v1",
                    "time_range": year,
                    "size_bytes": "1000",
                }
            )
    # master_id as build_catalog.py makes it (variables in the id)
    df = pl.DataFrame(rows).with_columns(
        **{c: pl.lit(None, pl.String) for c in columns if c not in rows[0]}
    )
    return df.with_columns(master_id_expr()).select(columns)


@pytest.fixture(scope="module")
def site_data(tmp_path_factory) -> tuple[dict[str, bytes], Path]:
    """Per-product catalogs (CSV + JSON) and the site data/ built from them."""
    tmp = tmp_path_factory.mktemp("intake")
    df = pl.read_csv(
        FIXTURES / "sample_catalog.csv", infer_schema_length=0
    )  # all strings, as written
    df = pl.concat([df, _multi_rows(df.columns)])
    descriptor = json.loads((FIXTURES / "sample_catalog.json").read_text())
    csvs = []
    for (product,), part in df.group_by("product"):
        name = f"whoi_{product or 'cmip6'}"
        part.write_csv(tmp / f"{name}.csv")
        (tmp / f"{name}.json").write_text(
            json.dumps({**descriptor, "id": name, "catalog_file": f"{name}.csv"})
        )
        csvs += ["--catalog", str(tmp / f"{name}.csv")]
    out = tmp / "data"
    vocab = FIXTURES / "whoi_cmip_vocabulary.csv"
    assert (
        summarize_catalog.main([*csvs, "--vocab", str(vocab), "--out", str(out)]) == 0
    )
    data = {str(p.relative_to(out)): p.read_bytes() for p in out.rglob("*.json")}
    config = {**CONFIG, "catalog_path": str(tmp / "whoi_cmip6.json")}
    data["site_config.json"] = json.dumps(config).encode()
    return data, tmp


def _table_ids(page) -> set[str]:
    """dataset_id of every row the table lists, from its CSV download."""
    page.get_by_role("button", name="Columns").click()
    page.locator("#col-dataset_id").check()
    page.keyboard.press("Escape")
    with page.expect_download() as dl:
        page.locator("#browse-csv").click()
    rows = list(csv.DictReader(io.StringIO(Path(dl.value.path()).read_text())))
    return {r["dataset id"] for r in rows}


# Opens no files: each dataset is an empty xarray.Dataset, keyed as
# intake-esm keys it.
STUBS = """
import intake_esm.core, intake_esm.source, xarray
intake_esm.core.esm_datastore.to_dataset_dict = (
    lambda self, **kw: {k: xarray.Dataset() for k in self.keys()}
)
intake_esm.source.ESMDataSource.to_dask = lambda self: xarray.Dataset()
"""


def _run(code: str, tmp: Path) -> set[str]:
    """Run the snippet in a fresh Python with STUBS; its dataset keys."""
    script = tmp / "snippet.py"
    script.write_text(
        f"{STUBS}\n{code}\nimport json\nprint(json.dumps(sorted(dsets)))\n"
    )
    p = subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True, check=False
    )
    assert p.returncode == 0, p.stderr
    return set(json.loads(p.stdout.splitlines()[-1]))


@pytest.mark.parametrize(
    ("query", "how"),
    [
        # filters only
        (
            "?source_id=CESM2&experiment_id=historical&variable_id=tas&variable_id=pr",
            "search",
        ),
        # a level in one product's catalog
        ("?level=2m", "search"),
        # standard name: no catalog column, becomes variable_id
        ("?standard_name=sea_surface_temperature", "search"),
        # several variables per file: master_id
        ("?variable_id=thetao", "search"),
        ("?product=multi&level=z", "search"),
        # search text, in several catalogs
        ("?search=temperature", "search"),
        ("?search=cesm2+ssp585", "search"),
    ],
)
def test_snippet_finds_the_listed_datasets(
    browser,
    request,
    site_data,
    query,
    how,
):
    data, tmp = site_data
    srv = _Server(data)
    try:
        page = _open(browser, request, WIDE)
        page.goto(f"{srv.url}/{PAGE}{query}")
        expect(page.locator("#browse")).to_have_attribute("data-ready", "true")
        listed = _table_ids(page)
        code = page.locator("#gd-python pre").text_content() or ""
    finally:
        srv.close()
    assert listed, "the query should match some datasets"
    assert "cat.search(" in code or "sub = cat " in code, code
    assert "keys = [" not in code, code
    assert _run(code, tmp) == listed, code


def test_picked_rows_are_keys(browser, request, site_data):
    data, tmp = site_data
    srv = _Server(data)
    try:
        page = _open(browser, request, WIDE)
        page.goto(f"{srv.url}/{PAGE}?source_id=GFDL-ESM4")
        expect(page.locator("#browse")).to_have_attribute("data-ready", "true")
        page.locator(".tabulator-row").first.click()
        expect(page.locator("#browse-bar")).to_contain_text("1 dataset picked")
        code = page.locator("#gd-python pre").text_content() or ""
    finally:
        srv.close()
    assert "# picked datasets" in code and "keys = [" in code, code
    assert len(_run(code, tmp)) == 1
