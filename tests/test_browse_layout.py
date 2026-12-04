"""Playwright tests of the dataset browser (site/browse.qmd, site/js/browse.js):
layout, loading and error states. Older behavior tests are in
test_browse_page.py (Chrome --dump-dom); new browser tests go here.

Uses the Chrome or Chromium that test_browse_page finds (no Playwright browser
download) and its test server with synthetic data/. Needs a rendered site
(`uv run quarto render site --no-execute`); skipped otherwise, unless
REQUIRE_BROWSER is set. On failure, a Playwright trace and a screenshot go to
test-results/<test name>/ (`uv run playwright show-trace <trace.zip>`).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from playwright.sync_api import Browser, Page, Route, expect, sync_playwright
from test_browse_page import CHROME, MISSING, PAGE, REQUIRED, _data, _Server

RESULTS = Path(__file__).resolve().parent.parent / "test-results"
WIDE = {"width": 1400, "height": 1000}  # filters beside the table (>= 992 px)
NARROW = {"width": 800, "height": 1000}  # filters stacked above the table

pytestmark = pytest.mark.skipif(
    MISSING and not REQUIRED,
    reason="needs Chrome and a rendered site (quarto render site --no-execute)",
)


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch(executable_path=CHROME, headless=True)
        yield b
        b.close()


@pytest.fixture
def server():
    srv = _Server(_data())
    yield srv
    srv.close()


def _open(browser: Browser, request, viewport) -> Page:
    """A page in a fresh context, traced; the trace is kept if the test fails."""
    ctx = browser.new_context(viewport=viewport)
    ctx.tracing.start(screenshots=True, snapshots=True)
    page = ctx.new_page()

    def finish():
        rep = getattr(request.node, "rep_call", None)
        if rep is not None and rep.failed:
            out = RESULTS / re.sub(r"[^\w.-]+", "_", request.node.name)
            out.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=out / "page.png", full_page=True)
            ctx.tracing.stop(path=out / "trace.zip")
        else:
            ctx.tracing.stop()
        ctx.close()

    request.addfinalizer(finish)
    return page


def _ready(page: Page) -> None:
    expect(page.locator("#browse")).to_have_attribute("data-ready", "true")


def _box(page: Page, selector: str) -> dict:
    box = page.locator(selector).bounding_box()
    assert box, f"{selector} not visible"
    return box


def test_facet_titles_show_available_values(browser, server, request):
    page = _open(browser, request, WIDE)
    page.goto(f"{server.url}/{PAGE}")
    _ready(page)

    def n(key: str):
        return page.locator(f'[data-facet="{key}"] summary .facet-n')

    # variables split from "so,thetao,zos": tas, tos, pr, so, thetao, zos
    expect(n("variable_id")).to_have_text("6")
    expect(n("variable_id")).to_have_attribute("title", "6 values available")
    expect(n("experiment_id")).to_have_text("2")
    expect(n("source_id")).to_have_text("2")

    page.locator('[data-facet="source_id"] li', has_text="ModelB").locator(
        "input"
    ).check()
    expect(n("experiment_id")).to_have_text("1")  # historical only
    expect(n("variable_id")).to_have_text("2")  # tas, pr
    # a facet's own picks don't narrow it (OR within a facet)
    expect(n("source_id")).to_have_text("2")

    # right-aligned with the value counts in the list below
    title = _box(page, '[data-facet="experiment_id"] summary .facet-n')
    value = _box(page, '[data-facet="experiment_id"] li .facet-count')
    assert title["x"] + title["width"] == pytest.approx(
        value["x"] + value["width"], abs=1
    )


def test_table_ends_with_filter_panel_on_wide_screens(browser, server, request):
    page = _open(browser, request, WIDE)
    page.goto(f"{server.url}/{PAGE}")
    _ready(page)
    facets, results, table = (
        _box(page, s) for s in ("#browse-facets", ".browse-results", "#browse-table")
    )
    panel = float(
        page.locator("#browse-facets").evaluate("e => getComputedStyle(e).maxHeight")[
            :-2
        ]
    )
    assert results["y"] == pytest.approx(facets["y"], abs=1)
    assert results["height"] == pytest.approx(panel, abs=1)
    assert table["y"] + table["height"] == pytest.approx(
        results["y"] + results["height"], abs=1
    )
    # rows scroll inside the table, not the page
    assert page.locator(".tabulator-tableholder").evaluate("e => e.clientHeight") > 0


def test_table_is_60vh_on_narrow_screens(browser, server, request):
    page = _open(browser, request, NARROW)
    page.goto(f"{server.url}/{PAGE}")
    _ready(page)
    assert _box(page, "#browse-table")["height"] == pytest.approx(
        0.6 * NARROW["height"], abs=1
    )


def test_loading_placeholders_until_catalog_arrives(browser, server, request):
    page = _open(browser, request, WIDE)
    # Hold the summary request until the loading state is checked. (The sync
    # API runs route handlers on this thread, so the handler must not block.)
    held: list[Route] = []
    page.route("**/data/catalog_summary.json", lambda route: held.append(route))
    page.goto(f"{server.url}/{PAGE}", wait_until="domcontentloaded")
    browse = page.locator("#browse")
    expect(browse).to_have_attribute("aria-busy", "true")
    expect(page.locator("#browse-search")).to_be_disabled()
    expect(page.locator("#browse-intro")).to_have_text("Loading the catalog…")
    assert page.locator("#browse-facets .browse-skeleton-facet").count() == 3
    # the spinner shows only after 300 ms, so fast loads don't flash
    expect(page.locator(".browse-loading")).to_be_visible()

    assert len(held) == 1
    held[0].continue_()
    _ready(page)
    expect(browse).to_have_attribute("aria-busy", "false")
    expect(page.locator("#browse-search")).to_be_enabled()
    expect(page.locator(".browse-skeleton, .browse-loading")).to_have_count(0)
    expect(page.locator("#browse-count strong")).to_have_text("6 datasets")


def test_failed_catalog_shows_error(browser, server, request):
    page = _open(browser, request, WIDE)
    page.route("**/data/catalog_summary.json", lambda route: route.fulfill(status=500))
    page.goto(f"{server.url}/{PAGE}")
    expect(page.locator("#browse-intro .alert-danger")).to_contain_text(
        "could not load"
    )
    expect(page.locator("#browse")).to_have_attribute("aria-busy", "false")
    expect(page.locator("#browse-table")).to_have_text("Not loaded.")
    expect(page.locator("#browse-search")).to_be_disabled()
    expect(page.locator(".browse-skeleton")).to_have_count(0)
