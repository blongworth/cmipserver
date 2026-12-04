"""Notebook pages offer the source .ipynb for download.

Needs a rendered site (`uv run quarto render site --no-execute`); skipped
otherwise. See site/_filters/notebook-download.lua.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SOURCES = sorted((ROOT / "site" / "notebooks").glob("*.ipynb"))
OUT = ROOT / "site" / "_site" / "notebooks"

pytestmark = pytest.mark.skipif(
    not OUT.exists(), reason="needs a rendered site (quarto render site --no-execute)"
)


@pytest.mark.parametrize("src", SOURCES, ids=lambda p: p.stem)
def test_notebook_copied_unchanged(src: Path):
    out = OUT / src.name
    assert out.exists(), f"{out} missing: check project.resources in _quarto.yml"
    assert out.read_bytes() == src.read_bytes()


@pytest.mark.parametrize("src", SOURCES, ids=lambda p: p.stem)
def test_notebook_page_links_to_ipynb(src: Path):
    page = (OUT / f"{src.stem}.html").read_text()
    link = re.search(
        rf'<a href="(?:\.\./notebooks/)?{re.escape(src.name)}" download="{re.escape(src.name)}"',
        page,
    )
    assert link, f"no download link to {src.name} in {src.stem}.html"


def test_other_pages_have_no_download_link():
    page = (ROOT / "site" / "_site" / "index.html").read_text()
    assert "notebook-download" not in page
