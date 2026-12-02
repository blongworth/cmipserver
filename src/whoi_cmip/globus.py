"""Globus transfers into the staging tree (never into the live store).

Globus is only a transport. Items are the same as for HTTPS downloads
(``download.items``: repair ``redownload`` actions or product fetch items).
Each item's source comes from, in order: its ``globus`` URLs (ESGF
``globus:<collection>/<path>``), a ``globus://<key>/<path>`` url (products
with a ``globus`` source), or an HTTPS url/mirror under a source's
``https_prefix`` in ``globus.yaml``. Items with no source whose collection id
is known stay in the HTTPS remainder (``download_esgf.py``,
``download_product.py``).

One transfer task per source collection writes ``<staging>/<rel_path>.part``
(``sync_level=checksum``, so a resubmit skips finished files; Globus checks
source against destination, and against the ESGF checksum when there is
one). ``finalize`` then runs the HTTPS downloader's own checks
(``download.finish_part``): size, checksum or sha256, optional content check,
rename to ``dst`` or ``.bad``. An existing ``dst`` is never resubmitted or
overwritten.

The API is behind ``Transfer`` so tests use a fake; ``SdkTransfer`` uses
globus-sdk with interactive sign-in. Tokens stay in the SDK's storage under
``~/.globus``, never in files here, the repo or logs.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Protocol

from whoi_cmip.download import (
    Check,
    Item,
    Result,
    _check_staging_root,
    _safe_join,
    _verify,
    finish_part,
)
from whoi_cmip.manifest import GLOBUS_URL, GlobusConfig

APP_NAME = "whoi-cmip"
# Globus checksum algorithm names for ESGF checksum types
CHECKSUM_ALGOS = {"sha256": "SHA256", "md5": "MD5"}
TERMINAL = ("SUCCEEDED", "FAILED")


@dataclass(frozen=True)
class Loc:
    key: str  # source key in globus.yaml, or the collection id if unlisted
    collection: str | None
    path: str


def resolve(url: str, cfg: GlobusConfig) -> Loc | None:
    """A URL's Globus location, or None if no configured source serves it.
    ``collection`` is None for a listed source whose id isn't known yet."""
    if url.startswith("globus://"):
        m = GLOBUS_URL.match(url)
        if not m or m["key"] not in cfg.sources:
            return None
        return Loc(m["key"], cfg.sources[m["key"]].id, m["path"])
    if url.startswith("globus:"):
        cid, _, path = url.removeprefix("globus:").partition("/")
        if not cid or not path:
            return None
        key = next((k for k, s in cfg.sources.items() if s.id == cid), cid)
        return Loc(key, cid, "/" + path)
    for key, s in cfg.sources.items():
        if s.https_prefix and url.startswith(s.https_prefix):
            return Loc(key, s.id, s.path_prefix + url.removeprefix(s.https_prefix))
    return None


def source_of(item: Item, cfg: GlobusConfig) -> tuple[Loc | None, str | None]:
    """(location, None), or (None, why not). The item's ``globus`` URLs come
    first, then ``url`` and ``mirrors``; the first with a known collection
    id wins."""
    urls = [*getattr(item, "globus", []), item.url, *getattr(item, "mirrors", [])]
    unset = set()
    for u in [u for u in urls if u]:
        loc = resolve(u, cfg)
        if loc is None:
            continue
        if loc.collection is None:
            unset.add(loc.key)
            continue
        return loc, None
    if unset:
        return None, f"collection id not set: {','.join(sorted(unset))}"
    return None, "no globus source"


def dest_root(cfg: GlobusConfig, staging_root: str | os.PathLike) -> str:
    """The destination collection path of ``staging_root``, which must be the
    configured staging root or a dir under it (e.g. a scratch subdir)."""
    base = Path(cfg.destination.staging_root)
    root = Path(staging_root)
    if not root.is_absolute():
        raise ValueError(f"staging root must be absolute: {root}")
    try:
        rel = root.relative_to(base)
    except ValueError:
        raise ValueError(
            f"staging root {root} is not under the Globus destination's "
            f"staging_root {base} (globus.yaml)"
        ) from None
    return str(PurePosixPath(cfg.destination.collection_path) / rel.as_posix())


@dataclass
class Batch:
    key: str
    collection: str
    # (item, source path, destination path on the destination collection)
    files: list[tuple[Item, str, str]] = field(default_factory=list)

    @property
    def size_bytes(self) -> int:
        return sum(i.size_bytes or 0 for i, _, _ in self.files)


@dataclass
class Plan:
    batches: dict[str, Batch] = field(default_factory=dict)
    present: list[Item] = field(default_factory=list)  # dst exists: not sent
    https: list[tuple[Item, str]] = field(default_factory=list)  # (item, why)


def unique(todo: Sequence[Item]) -> list[Item]:
    """First item per ``rel_path`` (same as ``download.run``)."""
    seen: set[str] = set()
    out = []
    for a in todo:
        if a.rel_path not in seen:
            seen.add(a.rel_path)
            out.append(a)
    return out


def plan(
    todo: Sequence[Item],
    staging_root: str | os.PathLike,
    cfg: GlobusConfig,
    protected: Sequence[str | os.PathLike] = (),
) -> Plan:
    root = Path(staging_root)
    _check_staging_root(root, [Path(p) for p in protected])
    droot = dest_root(cfg, root)
    out = Plan()
    for a in unique(todo):
        dst = _safe_join(root, a.rel_path)
        if dst.exists():
            out.present.append(a)
            continue
        loc, why = source_of(a, cfg)
        if loc is None:
            out.https.append((a, why))
            continue
        b = out.batches.setdefault(loc.key, Batch(loc.key, loc.collection))
        b.files.append((a, loc.path, f"{droot}/{a.rel_path}.part"))
    return out


class Transfer(Protocol):
    def ls(self, collection: str, path: str) -> list[dict]:
        """Entries with ``name``, ``type``, ``size``, ``last_modified``."""
        ...

    def submit(
        self,
        source: str,
        destination: str,
        files: list[tuple[str, str, str | None, str | None]],
        label: str,
    ) -> str:
        """files: (src path, dst path, checksum, algorithm). Returns task id."""
        ...

    def task(self, task_id: str) -> dict: ...


def submit(
    p: Plan,
    cfg: GlobusConfig,
    transfer: Transfer,
    label: str,
    progress: Callable[[str], None] | None = None,
) -> list[dict]:
    """One task per batch. Returns task log rows."""
    if cfg.destination.id is None:
        raise ValueError("destination collection id not set (globus.yaml)")
    rows = []
    for key, b in sorted(p.batches.items()):
        files = []
        for a, src, dst in b.files:
            algo = CHECKSUM_ALGOS.get((a.checksum_type or "").lower())
            ck = a.checksum.lower() if (a.checksum and algo) else None
            files.append((src, dst, ck, algo if ck else None))
        task_id = transfer.submit(
            b.collection, cfg.destination.id, files, f"{label} {key}"[:128]
        )
        if progress:
            progress(f"submitted {task_id}: {key} {len(files)} files")
        rows.append(
            {
                "task_id": task_id,
                "source_key": key,
                "source_id": b.collection,
                "n_files": len(files),
                "size_bytes": b.size_bytes,
                "label": label,
                "submitted": datetime.now().astimezone().isoformat(timespec="seconds"),
            }
        )
    return rows


def finalize(
    todo: Sequence[Item],
    staging_root: str | os.PathLike,
    check: Check | None = None,
    protected: Sequence[str | os.PathLike] = (),
    progress: Callable[[int, int, Result], None] | None = None,
) -> list[Result]:
    """Verify transferred ``.part`` files and rename them to ``dst`` (or
    ``.bad``). Run only when every task is finished: a ``.part`` still
    being written would fail its size check. Items with neither ``dst``
    nor ``.part`` are reported as errors (not transferred)."""
    root = Path(staging_root)
    _check_staging_root(root, [Path(p) for p in protected])
    items = unique(todo)
    out = []
    for i, a in enumerate(items):
        dst = _safe_join(root, a.rel_path)
        part = dst.with_name(dst.name + ".part")
        res = Result(a.rel_path, str(dst), "error", a.size_bytes, url="globus")
        if dst.exists():
            ok, _, digest, err = _verify(dst, a, check)
            res.status = "present_ok" if ok else "present_bad"
            res.digest, res.error, res.url = digest, err, None
        elif part.exists():
            res = finish_part(part, dst, a, check, res)
        else:
            res.error, res.url = "not transferred (no .part)", None
        out.append(res)
        if progress:
            progress(i, len(items), res)
    return out


# --- products: list a globus source like an autoindex -----------------------


class GlobusRemote:
    """``products.remote_status`` remote for ``globus://`` base URLs: one
    Globus ls per directory, which gives exact sizes and mtimes (no HEAD)."""

    def __init__(self, cfg: GlobusConfig, transfer: Transfer):
        self.cfg, self.transfer = cfg, transfer

    def list_dir(self, url: str) -> list[dict]:
        loc = resolve(url, self.cfg)
        if loc is None or loc.collection is None:
            raise ValueError(f"no Globus collection configured for {url}")
        out = []
        for e in self.transfer.ls(loc.collection, loc.path):
            if e.get("type") != "file":
                continue
            mt = e.get("last_modified")
            out.append(
                {
                    "name": e["name"],
                    "size_approx": e.get("size"),
                    "size_bytes": e.get("size"),
                    "remote_mtime": (
                        datetime.fromisoformat(mt).isoformat() if mt else None
                    ),
                }
            )
        return out


# --- globus-sdk --------------------------------------------------------------


class SdkTransfer:
    """``Transfer`` over globus-sdk. Sign-in is interactive (a URL to open
    and a code to paste) the first time and when tokens expire."""

    def __init__(self, cfg: GlobusConfig):
        import globus_sdk

        if cfg.client_id is None:
            raise ValueError("client_id not set (globus.yaml)")
        self.app = globus_sdk.UserApp(
            APP_NAME,
            client_id=cfg.client_id,
            config=globus_sdk.GlobusAppConfig(request_refresh_tokens=True),
        )
        self.tc = globus_sdk.TransferClient(app=self.app)
        mapped = [
            c.id
            for c in [cfg.destination, *cfg.sources.values()]
            if c.data_access and c.id
        ]
        if mapped:
            self.tc.add_app_data_access_scope(mapped)
        self._sdk = globus_sdk

    def login(self, force: bool = False) -> None:
        self.app.login(force=force)

    def ls(self, collection: str, path: str) -> list[dict]:
        return list(self.tc.operation_ls(collection, path=path))

    def submit(self, source, destination, files, label) -> str:
        td = self._sdk.TransferData(
            source,
            destination,
            label=label,
            sync_level="checksum",
            verify_checksum=True,
            preserve_timestamp=True,
            fail_on_quota_errors=True,
            notify_on_succeeded=False,
        )
        for src, dst, ck, algo in files:
            if ck:
                td.add_item(src, dst, external_checksum=ck, checksum_algorithm=algo)
            else:
                td.add_item(src, dst)
        return self.tc.submit_transfer(td)["task_id"]

    def task(self, task_id: str) -> dict:
        return dict(self.tc.get_task(task_id).data)
