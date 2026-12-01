"""Site deploy: production settings, publish_site.sh and the VM's pull_site.sh.

The shell scripts run against temp dirs (SITE_ROOT for publishing, SRC/DEST
for pulling), so nothing here touches VAST or /srv.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest
import write_site_config
import yaml

ROOT = Path(__file__).parent.parent
SITE = ROOT / "site"
PUBLISH = ROOT / "scripts" / "publish_site.sh"
PULL = ROOT / "infra" / "vm" / "pull_site.sh"
SMOKE = ROOT / "infra" / "vm" / "smoke_test.sh"


def _gnu_mv() -> bool:
    r = subprocess.run(["mv", "--version"], capture_output=True, check=False)
    return r.returncode == 0


needs_shell = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("bash", "rsync", "python3", "sha256sum")),
    reason="needs bash, rsync, python3, sha256sum",
)
# pull_site.sh swaps symlinks with GNU `mv -T` (the VM is Ubuntu)
needs_gnu = pytest.mark.skipif(
    not (shutil.which("rsync") and _gnu_mv()), reason="needs rsync and GNU mv"
)


# --- production settings -------------------------------------------------------


def test_apply_overrides_keeps_comments_and_order():
    text = "# head\na: 1  # note\nb: x\nc: >-\n  long\n"
    out = write_site_config.apply_overrides(text, {"b": "http://h/data", "a": 2})
    assert out == '# head\na: 2\nb: "http://h/data"\nc: >-\n  long\n'
    assert yaml.safe_load(out)["b"] == "http://h/data"


@pytest.mark.parametrize(
    ("overrides", "error"),
    [({"zz": 1}, KeyError), ({"c": "x"}, ValueError), ({"a": [1]}, TypeError)],
)
def test_apply_overrides_rejects(overrides, error):
    with pytest.raises(error):
        write_site_config.apply_overrides("a: 1\nc: >-\n  long\n", overrides)


def test_production_values_apply_to_variables():
    prod = yaml.safe_load((SITE / "_production.yml").read_text())
    text = write_site_config.apply_overrides(
        (SITE / "_variables.yml").read_text(),
        {**prod, "catalog_version": "2026-11-13"},
    )
    variables = yaml.safe_load(text)
    cfg = write_site_config.site_config(variables)
    assert {k: cfg[k] for k in prod} == prod
    assert cfg["catalog_version"] == "2026-11-13"
    # block values elsewhere in the file survive
    assert variables["acknowledgment"].startswith("CMIP6 model output")
    assert not set(prod) & set(write_site_config.placeholders(variables))


def test_production_profile_matches_production_values():
    prod = yaml.safe_load((SITE / "_production.yml").read_text())
    profile = yaml.safe_load((SITE / "_quarto-production.yml").read_text())
    assert profile["website"]["site-url"] == prod["site_url"]
    assert prod["https_prefix"].startswith(prod["site_url"] + "/")


def test_set_needs_production():
    with pytest.raises(SystemExit):
        write_site_config.main(["--set", "catalog_version=x"])


# --- publish / pull --------------------------------------------------------------


def fake_site(path: Path, n_datasets: int = 2) -> Path:
    """A rendered site with everything smoke_test.sh checks."""
    path.mkdir(parents=True)
    for page in ("index.html", "browse.html", "dataset.html", "access.html"):
        (path / page).write_text(f"<html>{page}</html>\n")
    data = path / "data"
    data.mkdir()
    cfg = {
        "site_url": "https://cmip.whoi.edu",
        "https_prefix": "https://cmip.whoi.edu/download",
        "catalog_version": "2026-11-12",
    }
    (data / "site_config.json").write_text(json.dumps(cfg))
    (data / "catalog_summary.json").write_text(json.dumps([{}] * n_datasets))
    return path


def run(cmd: list, env: dict | None = None, ok: bool = True):
    r = subprocess.run(
        [str(c) for c in cmd],
        env={**os.environ, **(env or {})},
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if ok:
        assert r.returncode == 0, r.stdout + r.stderr
    return r


def fresh_stamp(vast: Path) -> None:
    """publish_site.sh stamps to the second; make the next stamp differ."""
    latest = vast / "LATEST"
    while (
        latest.exists()
        and time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) <= latest.read_text().strip()
    ):
        time.sleep(0.1)


@pytest.fixture
def deploy(tmp_path):
    """(vast, srv, publish, pull, live) over temp dirs."""
    vast = tmp_path / "vast"
    srv = tmp_path / "srv"
    vast.mkdir()
    (srv / "releases").mkdir(parents=True)
    n = 0

    def publish(**env) -> str:
        nonlocal n
        n += 1
        fresh_stamp(vast)
        run(
            [PUBLISH, "--publish", fake_site(tmp_path / f"site{n}")],
            {"SITE_ROOT": str(vast), **env},
        )
        return (vast / "LATEST").read_text().strip()

    def pull(*args, ok=True, **env):
        return run([PULL, *args], {"SRC": str(vast), "DEST": str(srv), **env}, ok=ok)

    def live(link: str = "current") -> str:
        return Path(os.readlink(srv / link)).name

    return vast, srv, publish, pull, live


@needs_shell
def test_publish_dry_run_writes_nothing(tmp_path):
    vast = tmp_path / "vast"
    vast.mkdir()
    r = run([PUBLISH, fake_site(tmp_path / "_site")], {"SITE_ROOT": str(vast)})
    assert "dry run" in r.stdout
    assert list(vast.iterdir()) == []


@needs_shell
def test_publish_refuses_unrendered(tmp_path):
    r = run([PUBLISH, tmp_path], {"SITE_ROOT": str(tmp_path / "vast")}, ok=False)
    assert r.returncode != 0
    assert "render the site first" in r.stderr
    r = run([PUBLISH, "--bogus"], ok=False)
    assert r.returncode == 2


@needs_shell
def test_publish_writes_complete_release(deploy):
    vast, _, publish, _, _ = deploy
    stamp = publish()
    rel = vast / "releases" / stamp
    ok = dict(line.split("=", 1) for line in (rel / "BUILD_OK").read_text().split())
    assert ok["stamp"] == stamp
    assert ok["catalog_version"] == "2026-11-12"
    n_files = sum(1 for p in rel.rglob("*") if p.is_file() and p.name != "BUILD_OK")
    assert int(ok["files"]) == n_files == 6
    assert len(ok["sha256"]) == 64
    assert (rel / "index.html").exists()
    assert not list((vast / "releases").glob(".tmp-*"))
    assert not (vast / ".LATEST.tmp").exists()


@needs_shell
def test_publish_keeps_newest(deploy):
    vast, _, publish, _, _ = deploy
    stamps = [publish(KEEP="2") for _ in range(3)]
    assert sorted(p.name for p in (vast / "releases").iterdir()) == stamps[1:]


@needs_shell
def test_smoke_test(tmp_path):
    site = fake_site(tmp_path / "_site")
    assert "smoke test ok" in run([SMOKE, site]).stdout
    (site / "data" / "catalog_summary.json").write_text("[]")
    r = run([SMOKE, site], ok=False)
    assert r.returncode != 0
    assert "no rows" in r.stderr
    (site / "browse.html").unlink()
    assert "missing or empty browse.html" in run([SMOKE, site], ok=False).stderr


@needs_gnu
def test_pull_hold_rollback_promote(deploy):
    _, srv, publish, pull, live = deploy
    a = publish()
    pull()
    assert live() == live("staging") == a
    assert (srv / "current" / "index.html").exists()
    assert "already pulled" in pull().stdout

    b = publish()
    pull()
    assert live() == b

    out = pull("--rollback", a).stdout
    assert live() == a
    assert "HOLD set" in out
    assert (srv / "HOLD").exists()

    c = publish()
    out = pull().stdout
    assert "HOLD present" in out
    assert live("staging") == c
    assert live() == a

    pull("--promote")
    assert live() == c
    assert (srv / "HOLD").exists()  # --promote clears nothing

    r = pull("--rollback", "20000101T000000Z", ok=False)
    assert "no such release" in r.stderr
    assert live() == c


@needs_gnu
def test_pull_refuses_release_without_build_ok(deploy):
    vast, srv, publish, pull, live = deploy
    a = publish()
    pull()
    b = publish()
    (vast / "releases" / b / "BUILD_OK").unlink()
    r = pull(ok=False)
    assert "no BUILD_OK" in r.stderr
    assert live() == a
    assert not (srv / "releases" / b).exists()


@needs_gnu
def test_pull_refuses_count_mismatch_and_keeps_site(deploy):
    vast, srv, publish, pull, live = deploy
    a = publish()
    pull()
    b = publish()
    (vast / "releases" / b / "extra.html").write_text("not in BUILD_OK")
    r = pull(ok=False)
    assert "file count mismatch" in r.stderr
    assert live() == live("staging") == a
    assert sorted(p.name for p in (srv / "releases").iterdir()) == [a]


@needs_gnu
def test_pull_refuses_failed_smoke_test(deploy):
    vast, srv, publish, pull, live = deploy
    a = publish()
    pull()
    b = publish()
    (vast / "releases" / b / "data" / "catalog_summary.json").write_text("[]")
    r = pull(ok=False)
    assert "no rows" in r.stderr
    assert live() == a
    assert sorted(p.name for p in (srv / "releases").iterdir()) == [a]


@needs_gnu
def test_pull_refuses_bad_latest(deploy):
    vast, _, _, pull, _ = deploy
    r = pull(ok=False)
    assert "no " in r.stderr and "LATEST" in r.stderr
    (vast / "LATEST").write_text("../../etc\n")
    assert "bad LATEST" in pull(ok=False).stderr


@needs_gnu
def test_pull_keeps_newest_and_live(deploy):
    _, srv, publish, pull, live = deploy
    stamps = []
    for _ in range(3):
        stamps.append(publish())
        pull(KEEP="2")
    assert sorted(p.name for p in (srv / "releases").iterdir()) == stamps[1:]

    # releases in use are never pruned, even past KEEP
    pull("--rollback", stamps[1])
    newest = publish()
    pull(KEEP="1")
    assert live() == stamps[1]
    assert live("staging") == newest
    assert sorted(p.name for p in (srv / "releases").iterdir()) == [stamps[1], newest]
