"""Download files into the staging tree (never into the live store).

Items come from a repairs manifest (``redownload`` actions) or a product fetch
manifest; each has ``rel_path``, ``url``, ``size_bytes`` and optionally
``checksum``. Target: ``<staging_root>/<rel_path>``. Downloads go to
``<dst>.part`` and resume with an HTTP Range request. A finished file is
checked before it's renamed to ``dst``: size, then the checksum if there is
one (ESGF), otherwise size alone (servers that publish no checksums), then an
optional content ``check``. sha256 is always recorded. A file that fails is
kept as ``<dst>.bad`` for inspection, never installed. If the item has
``remote_mtime`` the file gets it as its mtime.

An existing ``dst`` is never overwritten: it's re-verified and reported.

Items may list ``mirrors`` (ESGF replicas): if ``url`` fails (connection
error, timeout, HTTP error), each mirror is tried in turn, resuming the same
``.part``; every copy is checked against the same checksum. A host that
fails to connect (not one that drops mid-transfer) is skipped for the rest
of the run. ``Result.url`` records
the URL that worked.

CDS items (``request`` set, ERA5) have no URL, size or checksum: a
``fetcher`` writes ``<dst>.part`` from the API (no resume; a failed request
is simply made again), and the content ``check`` is the verification, so it
is required for them.
"""

from __future__ import annotations

import hashlib
import os
import threading
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Protocol
from urllib.parse import urlsplit

from whoi_cmip.checksums import sha256_file
from whoi_cmip.manifest import FetchManifest, RepairManifest

CHUNK = 8 * 1024 * 1024

# The live data tree. Staging may sit elsewhere under /proj/cmip6 (e.g.
# /proj/cmip6/tmp/staging, same filesystem so installs can hard-link), but
# never inside this, nor above it.
DEFAULT_PROTECTED = "/proj/cmip6/data"

# opener(url, start) -> (chunks, resumed). ``resumed`` False means the server
# ignored the Range request and is sending the whole file from byte 0.
Opener = Callable[[str, int], tuple[Iterator[bytes], bool]]


class Item(Protocol):
    """What ``download_one`` needs (``RepairAction``, ``FetchItem``)."""

    rel_path: str | None
    url: str | None
    size_bytes: int | None
    checksum: str | None
    checksum_type: str | None


# check(path, item) -> problem or None (e.g. ``products.check_fetched``).
Check = Callable[[Path, Item], str | None]
# Content checks read NetCDF, and the netCDF/HDF5 C libraries are not
# thread-safe: with --workers > 1, overlapping reads raised "NetCDF: HDF
# error" on good files (ERA5 L2, 2026-12-04). Downloads stay parallel; checks
# run one at a time.
_CHECK_LOCK = threading.Lock()
# fetcher(item, target): CDS items (``cds.cdsapi_fetcher``); raises
# FetchError (or OSError) on failure.
Fetcher = Callable[[Item, Path], None]


class FetchError(RuntimeError):
    """A fetcher's request failed (the CDS refused or failed it)."""


RESULT_STATUSES = (
    "would_download",
    "would_resume",
    "present_ok",
    "present_bad",
    "downloaded",
    "checksum_mismatch",
    "size_mismatch",
    "content_bad",
    "unverifiable",
    "error",
)


def requests_opener(timeout: float = 300.0) -> Opener:
    import requests

    s = requests.Session()
    s.headers["User-Agent"] = "whoi-cmip (repair download)"

    def open_(url: str, start: int) -> tuple[Iterator[bytes], bool]:
        headers = {"Range": f"bytes={start}-"} if start else {}
        r = s.get(url, headers=headers, stream=True, timeout=timeout)
        r.raise_for_status()
        return r.iter_content(CHUNK), start > 0 and r.status_code == 206

    return open_


def _check_staging_root(root: Path, protected: list[Path]) -> None:
    root = root.resolve()
    for p in protected:
        p = p.resolve()
        if root == p or p in root.parents:
            raise ValueError(f"staging root {root} is inside protected {p}")
        if root in p.parents:
            raise ValueError(f"staging root {root} contains protected {p}")


def _safe_join(root: Path, rel: str) -> Path:
    pp = PurePosixPath(rel)
    if pp.is_absolute() or ".." in pp.parts:
        raise ValueError(f"bad rel_path {rel!r}")
    return root / pp


@dataclass
class Result:
    drs_rel_path: str  # rel_path of the item (name kept for log compatibility)
    dst: str
    status: str
    size_bytes: int | None = None
    digest: str | None = None
    error: str | None = None
    url: str | None = None


def _host(url: str) -> str:
    return urlsplit(url).hostname or ""


def _unreachable(exc: OSError) -> bool:
    """A failure to reach the host at all (not an HTTP error from it)."""
    import requests

    if isinstance(exc, requests.HTTPError):
        return False
    return isinstance(
        exc,
        requests.ConnectionError | requests.Timeout | ConnectionError | TimeoutError,
    )


def _verify(
    path: Path, a: Item, check: Check | None = None
) -> tuple[bool, str, str, str | None]:
    """(ok, status_if_bad, digest, error). Without a checksum, size is the
    upstream check and the digest is sha256 (recorded, not compared)."""
    size = path.stat().st_size
    if a.size_bytes is not None and size != a.size_bytes:
        return False, "size_mismatch", "", f"size {size} != {a.size_bytes}"
    by_content = getattr(a, "request", None) is not None and check is not None
    if a.checksum is None and a.size_bytes is None and not by_content:
        return False, "unverifiable", "", "no checksum and no size"
    algo = (a.checksum_type or "SHA256").lower() if a.checksum else "sha256"
    digest = sha256_file(path) if algo == "sha256" else _digest(path, algo)
    if a.checksum is not None and digest != a.checksum.lower():
        return False, "checksum_mismatch", digest, None
    if check is not None:
        with _CHECK_LOCK:
            problem = check(path, a)
        if problem:
            return False, "content_bad", digest, problem
    return True, "", digest, None


def _digest(path: Path, algo: str) -> str:
    h = hashlib.new(algo)  # ESGF also has MD5 records
    with open(path, "rb") as f:
        while chunk := f.read(CHUNK):
            h.update(chunk)
    return h.hexdigest()


def download_one(
    a: Item,
    dst: Path,
    opener: Opener | None,
    execute: bool,
    check: Check | None = None,
    dead_hosts: set[str] | None = None,
    fetcher: Fetcher | None = None,
) -> Result:
    part = dst.with_name(dst.name + ".part")
    res = Result(a.rel_path, str(dst), "error", a.size_bytes)
    is_cds = getattr(a, "request", None) is not None
    if dst.exists():
        ok, _, digest, err = _verify(dst, a, check)
        res.status, res.digest = ("present_ok" if ok else "present_bad"), digest
        res.error, res.size_bytes = err, dst.stat().st_size
        return res
    start = part.stat().st_size if part.exists() and not is_cds else 0
    if not execute:
        res.status = "would_resume" if start else "would_download"
        return res
    if is_cds and (fetcher is None or check is None):
        res.error = "cds item needs a fetcher and a content check"
        return res
    dst.parent.mkdir(parents=True, exist_ok=True)
    if is_cds:
        try:
            fetcher(a, part)
        except (FetchError, OSError) as exc:
            part.unlink(missing_ok=True)
            res.error = f"{type(exc).__name__}: {exc}"
            return res
    else:
        dead = set() if dead_hosts is None else dead_hosts
        errors = []
        for url in [u for u in [a.url, *getattr(a, "mirrors", [])] if u]:
            if _host(url) in dead:
                errors.append(f"{_host(url)}: skipped (unreachable earlier)")
                continue
            start = part.stat().st_size if part.exists() else 0
            try:
                chunks, resumed = opener(url, start)
            except OSError as exc:  # includes requests' errors
                errors.append(f"{_host(url)}: {type(exc).__name__}: {exc}")
                if _unreachable(exc):  # could not connect: skip this host from now on
                    dead.add(_host(url))
                continue
            try:
                mode = "ab" if (start and resumed) else "wb"
                with open(part, mode) as f:
                    f.writelines(chunks)
                    f.flush()
                    os.fsync(f.fileno())
            except OSError as exc:  # dropped mid-transfer; keep .part to resume
                errors.append(f"{_host(url)}: {type(exc).__name__}: {exc}")
                continue
            res.url = url
            break
        else:
            res.error = " | ".join(errors) or "no url"
            return res
    res.size_bytes = part.stat().st_size
    return finish_part(part, dst, a, check, res)


def finish_part(
    part: Path,
    dst: Path,
    a: Item,
    check: Check | None = None,
    res: Result | None = None,
) -> Result:
    """Verify a finished ``.part`` and rename it to ``dst``, or to ``.bad`` if
    it fails. Never overwrites ``dst``. Shared by HTTPS and Globus."""
    if res is None:
        res = Result(a.rel_path, str(dst), "error", a.size_bytes)
    ok, bad_status, digest, err = _verify(part, a, check)
    res.digest, res.error = digest or None, err
    if not ok:
        part.replace(dst.with_name(dst.name + ".bad"))
        res.status = bad_status
        return res
    if dst.exists():  # appeared meanwhile: never overwrite
        res.status, res.error = "error", "dst appeared during download"
        return res
    if mt := getattr(a, "remote_mtime", None):
        ts = datetime.fromisoformat(mt).timestamp()
        os.utime(part, (ts, ts))
    part.replace(dst)
    res.status = "downloaded"
    return res


def items(manifest: RepairManifest | FetchManifest) -> Sequence[Item]:
    if isinstance(manifest, FetchManifest):
        return manifest.items
    return [a for a in manifest.actions if a.action == "redownload"]


def run(
    manifest: RepairManifest | FetchManifest,
    staging_root: str | os.PathLike,
    opener: Opener | None,
    execute: bool = False,
    protected: list[str | os.PathLike] = (),
    progress: Callable[[int, int, Result], None] | None = None,
    check: Check | None = None,
    fetcher: Fetcher | None = None,
    workers: int = 1,
) -> list[Result]:
    """Download every item (in order; ``workers`` > 1 runs that many at
    once, for CDS requests that mostly wait in the CDS queue)."""
    root = Path(staging_root)
    _check_staging_root(root, [Path(p) for p in protected])
    todo = []
    seen: set[str] = set()
    for a in items(manifest):
        if a.rel_path in seen:
            continue  # the same file can be listed for several reasons
        seen.add(a.rel_path)
        todo.append(a)
    dead_hosts: set[str] = set()  # shared by the workers

    def one(a: Item) -> Result:
        dst = _safe_join(root, a.rel_path)
        return download_one(a, dst, opener, execute, check, dead_hosts, fetcher)

    out = []
    if workers <= 1:
        results = map(one, todo)
    else:
        ex = ThreadPoolExecutor(workers)
        results = ex.map(one, todo)
    try:
        for i, r in enumerate(results):
            out.append(r)
            if progress:
                progress(i, len(todo), r)
    finally:
        if workers > 1:
            ex.shutdown()
    return out
