"""ESGF file records (checksums, sizes, versions, retractions) vs the inventory.

Uses the ESGF search API in its classic Solr JSON form (``esg-search/search``
with ``format=application/solr+json``). Two queries per local dataset (all
versions): ``type=Dataset`` for versions/latest/retracted, ``type=File`` for
file names, sizes, checksums and download URLs.

The HTTP layer is a ``Fetcher`` (``get(url, params) -> dict``) so tests use a
fake index and never touch the network. ``CachedFetcher`` keeps every response
in a parquet file, so re-runs only query what's new, and spaces requests by
``min_interval`` seconds.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol, Self

import polars as pl

QUERY_FACETS = (
    "source_id",
    "experiment_id",
    "member_id",
    "table_id",
    "variable_id",
    "grid_label",
)
PAGE = 500

ESGF_DATASETS_SCHEMA = {
    **{f: pl.String for f in QUERY_FACETS},
    "activity_id": pl.String,
    "institution_id": pl.String,
    "master_id": pl.String,
    "version": pl.String,
    "latest": pl.Boolean,
    "retracted": pl.Boolean,
    "n_replicas": pl.Int64,
    "data_nodes": pl.String,
}
ESGF_FILES_SCHEMA = {
    **{f: pl.String for f in QUERY_FACETS},
    "activity_id": pl.String,
    "institution_id": pl.String,
    "version": pl.String,
    "name": pl.String,
    "size_bytes": pl.Int64,
    "checksum": pl.String,
    "checksum_type": pl.String,
    "tracking_id": pl.String,
    "url": pl.String,
    # every HTTP URL: the original's first, then replicas (download fallback)
    "urls": pl.List(pl.String),
    # Globus copies (``globus:<collection>/<path>``), original first
    "globus_urls": pl.List(pl.String),
    "data_node": pl.String,
    "n_replicas": pl.Int64,
    "latest": pl.Boolean,
    "retracted": pl.Boolean,
}


class Fetcher(Protocol):
    def get(self, url: str, params: dict) -> dict: ...


class RequestsFetcher:
    """Plain HTTP GET with retries. Generic User-Agent, no credentials.

    Retries connection errors, timeouts, server errors (5xx) and rate limits
    (429, honoring a numeric ``Retry-After`` up to 5 minutes), backing off
    15, 30, 60 s; other HTTP errors raise at once.
    """

    def __init__(
        self,
        timeout: float = 120.0,
        retries: int = 4,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        import requests

        self.session = requests.Session()
        self.session.headers["User-Agent"] = "whoi-cmip (esgf inventory)"
        self.timeout = timeout
        self.retries = retries
        self.sleep = sleep

    @staticmethod
    def _wait(attempt: int, retry_after: str | None = None) -> float:
        base = 15.0 * 2**attempt
        if retry_after and retry_after.strip().isdigit():
            return min(max(base, float(retry_after)), 300.0)
        return base

    def get(self, url: str, params: dict) -> dict:
        import requests

        r = None
        for attempt in range(self.retries):
            last = attempt == self.retries - 1
            try:
                r = self.session.get(url, params=params, timeout=self.timeout)
            except requests.ConnectionError, requests.Timeout:
                if last:
                    raise
                self.sleep(self._wait(attempt))
                continue
            if r.status_code == 429 or r.status_code >= 500:
                if last:
                    break
                self.sleep(self._wait(attempt, r.headers.get("Retry-After")))
                continue
            r.raise_for_status()
            return r.json()
        r.raise_for_status()
        return r.json()


CACHE_SCHEMA = {"key": pl.String, "fetched_at": pl.String, "response": pl.String}


class CachedFetcher:
    """Wrap a fetcher with a parquet response cache and a minimum spacing
    between live requests. Call ``save()`` (or use as a context manager)."""

    def __init__(
        self,
        inner: Fetcher,
        cache_path: str | os.PathLike | None,
        min_interval: float = 1.0,
        refresh: bool = False,
        save_every: int = 50,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.inner = inner
        self.cache_path = Path(cache_path) if cache_path else None
        self.min_interval = min_interval
        self.refresh = refresh
        self.save_every = save_every
        self.clock, self.sleep = clock, sleep
        self._last: float | None = None
        self._new: list[dict] = []
        self.cache: dict[str, str] = {}
        self.n_live = 0
        if self.cache_path and self.cache_path.exists():
            df = pl.read_parquet(self.cache_path)
            self.cache = dict(zip(df["key"], df["response"]))

    @staticmethod
    def key(url: str, params: dict) -> str:
        return json.dumps([url, sorted(params.items())], default=str)

    def get(self, url: str, params: dict) -> dict:
        k = self.key(url, params)
        if not self.refresh and k in self.cache:
            return json.loads(self.cache[k])
        if self._last is not None:
            wait = self.min_interval - (self.clock() - self._last)
            if wait > 0:
                self.sleep(wait)
        resp = self.inner.get(url, params)
        self._last = self.clock()
        self.n_live += 1
        s = json.dumps(resp)
        self.cache[k] = s
        self._new.append(
            {"key": k, "fetched_at": datetime.now(UTC).isoformat(), "response": s}
        )
        if len(self._new) >= self.save_every:
            self.save()
        return resp

    def save(self) -> None:
        if not self.cache_path or not self._new:
            return
        new = pl.DataFrame(self._new, schema=CACHE_SCHEMA)
        if self.cache_path.exists():
            old = pl.read_parquet(self.cache_path)
            new = pl.concat([old, new]).unique("key", keep="last", maintain_order=True)
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.cache_path.with_name(self.cache_path.name + ".tmp")
        new.write_parquet(tmp)
        tmp.replace(self.cache_path)
        self._new = []

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc) -> None:
        self.save()


def _first(v):
    if isinstance(v, list):
        return v[0] if v else None
    return v


def _vnorm(v: str | None) -> str | None:
    """ESGF versions are ``20190308``; DRS dirs are ``v20190308``."""
    if v is None:
        return None
    v = str(v)
    return v if v.startswith("v") else f"v{v}"


def search_all(fetcher: Fetcher, url: str, params: dict) -> list[dict]:
    """All docs for a query, paging by ``offset``."""
    docs: list[dict] = []
    offset = 0
    while True:
        p = {
            **params,
            "format": "application/solr+json",
            "limit": PAGE,
            "offset": offset,
        }
        resp = fetcher.get(url, p)["response"]
        page = resp.get("docs", [])
        docs.extend(page)
        offset += len(page)
        if not page or offset >= int(resp.get("numFound", 0)):
            return docs


def _base_params(facets: dict, typ: str) -> dict:
    return {
        "type": typ,
        "project": "CMIP6",
        "distrib": "true",
        **{k: facets[k] for k in QUERY_FACETS},
    }


def discover(fetcher: Fetcher, url: str, facets: dict[str, str]) -> list[dict]:
    """Datasets (``QUERY_FACETS`` combinations) on ESGF matching ``facets``
    (any CMIP6 DRS facet; facets left out match anything), latest and not
    retracted unless a ``version`` is given. Sorted, unique."""
    params = {"type": "Dataset", "project": "CMIP6", "distrib": "true"}
    for k, v in facets.items():
        params[k] = v.removeprefix("v") if k == "version" else v
    if "version" not in facets:
        params["latest"] = "true"
    found = set()
    for d in search_all(fetcher, url, params):
        if d.get("retracted"):
            continue
        key = tuple(_first(d.get(f)) for f in QUERY_FACETS)
        if all(key):
            found.add(key)
    return [dict(zip(QUERY_FACETS, k)) for k in sorted(found)]


def dataset_records(facets: dict, docs: list[dict]) -> list[dict]:
    """Collapse Dataset docs (one per replica) to one row per version."""
    by_ver: dict[str, dict] = {}
    for d in docs:
        inst = d.get("instance_id") or d.get("id", "").split("|")[0]
        ver = _vnorm(d.get("version") or inst.rsplit(".", 1)[-1])
        r = by_ver.setdefault(
            ver,
            {
                **{f: facets[f] for f in QUERY_FACETS},
                "activity_id": _first(d.get("activity_id")),
                "institution_id": _first(d.get("institution_id")),
                "master_id": d.get("master_id") or inst.rsplit(".", 1)[0],
                "version": ver,
                "latest": False,
                "retracted": False,
                "n_replicas": 0,
                "data_nodes": set(),
            },
        )
        r["latest"] |= bool(d.get("latest", False))
        r["retracted"] |= bool(d.get("retracted", False))
        r["n_replicas"] += 1
        if d.get("data_node"):
            r["data_nodes"].add(d["data_node"])
    for r in by_ver.values():
        r["data_nodes"] = ",".join(sorted(r["data_nodes"]))
    return list(by_ver.values())


def _http_url(urls) -> str | None:
    for u in urls or []:
        parts = u.split("|")
        if len(parts) >= 3 and parts[2] == "HTTPServer":
            return parts[0]
    return None


def _globus_urls(urls) -> list[str]:
    out = []
    for u in urls or []:
        parts = u.split("|")
        if parts[0].startswith("globus:") or (len(parts) >= 3 and parts[2] == "Globus"):
            out.append(parts[0])
    return out


def file_records(facets: dict, docs: list[dict]) -> list[dict]:
    """Collapse File docs (one per replica) to one row per (version, name).
    The original (``replica: false``) supplies checksum and URL when there is
    one; otherwise the first replica with an HTTP URL. ``urls`` lists every
    HTTP URL, the original's first, for a download to fall back on;
    ``globus_urls`` the same for Globus URLs."""
    out: dict[tuple, dict] = {}
    for d in sorted(docs, key=lambda d: bool(d.get("replica", False))):
        ds_id = (d.get("dataset_id") or "").split("|")[0]
        ver = _vnorm(d.get("version") or (ds_id.rsplit(".", 1)[-1] if ds_id else None))
        name = d.get("title") or _first(d.get("filename"))
        k = (ver, name)
        url = _http_url(d.get("url"))
        if k in out:
            out[k]["n_replicas"] += 1
            if url and url not in out[k]["urls"]:
                out[k]["urls"].append(url)
            for g in _globus_urls(d.get("url")):
                if g not in out[k]["globus_urls"]:
                    out[k]["globus_urls"].append(g)
            if out[k]["url"] is None and url:
                out[k]["url"] = url
                out[k]["data_node"] = d.get("data_node")
            out[k]["retracted"] |= bool(d.get("retracted", False))
            continue
        size = d.get("size")
        out[k] = {
            **{f: facets[f] for f in QUERY_FACETS},
            "activity_id": _first(d.get("activity_id")),
            "institution_id": _first(d.get("institution_id")),
            "version": ver,
            "name": name,
            "size_bytes": int(size) if size is not None else None,
            "checksum": _first(d.get("checksum")),
            "checksum_type": _first(d.get("checksum_type")),
            "tracking_id": _first(d.get("tracking_id")),
            "url": url,
            "urls": [url] if url else [],
            "globus_urls": _globus_urls(d.get("url")),
            "data_node": d.get("data_node"),
            "n_replicas": 1,
            "latest": bool(d.get("latest", False)),
            "retracted": bool(d.get("retracted", False)),
        }
    return list(out.values())


def query_datasets(
    fetcher: Fetcher,
    url: str,
    datasets: Iterable[dict],
    progress: Callable[[int, dict], None] | None = None,
) -> tuple[pl.DataFrame, pl.DataFrame, pl.DataFrame]:
    """Query ESGF for each facet dict in ``datasets``.

    Returns (esgf_datasets, esgf_files, query_errors). A failed query is
    recorded in ``query_errors`` and the run carries on.
    """
    import requests

    ds_rows, f_rows, errs = [], [], []
    for i, facets in enumerate(datasets):
        if progress:
            progress(i, facets)
        try:
            ds_docs = search_all(fetcher, url, _base_params(facets, "Dataset"))
            f_docs = (
                search_all(fetcher, url, _base_params(facets, "File"))
                if ds_docs
                else []
            )
        except (requests.RequestException, KeyError, ValueError) as exc:
            errs.append(
                {
                    **{f: facets[f] for f in QUERY_FACETS},
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            continue
        ds_rows += dataset_records(facets, ds_docs)
        f_rows += file_records(facets, f_docs)
    return (
        pl.DataFrame(ds_rows, schema=ESGF_DATASETS_SCHEMA, orient="row"),
        pl.DataFrame(f_rows, schema=ESGF_FILES_SCHEMA, orient="row"),
        pl.DataFrame(
            errs, schema={**{f: pl.String for f in QUERY_FACETS}, "error": pl.String}
        ),
    )


def local_datasets(holdings: pl.LazyFrame) -> pl.DataFrame:
    """Distinct facet combinations of real, parsed ``.nc`` files."""
    return (
        holdings.filter(pl.col("file_type") == "file", pl.col("facet_parse_ok"))
        .select(QUERY_FACETS)
        .unique()
        .sort(QUERY_FACETS)
        .collect()
    )


ESGF_STATUSES = (
    "match",
    "size_mismatch",
    "not_in_esgf_version",
    "version_not_on_esgf",
    "dataset_not_on_esgf",
    "not_queried",
)


def _match_version() -> pl.Expr:
    """The local version as ESGF spells it: ``vYYYYMMDD`` as is, a bare date
    ``YYYYMMDD`` with ``v`` added, a numeric dir (``1``) unknown (null)."""
    v = pl.col("version")
    return (
        pl.when(v.str.starts_with("v"))
        .then(v)
        .when(v.str.contains(r"^\d{8}$"))
        .then(pl.lit("v") + v)
        .otherwise(pl.lit(None, pl.String))
    )


def _local_dir() -> pl.Expr:
    """For files in a version dir that is not ``vYYYYMMDD`` (numeric ``1``,
    bare date), the dir relative to the scan root, so repairs go in place.
    Null otherwise."""
    v = pl.col("version")
    return (
        pl.when(v.is_not_null() & ~v.str.starts_with("v"))
        .then(pl.col("rel_path").str.replace(r"/[^/]*$", ""))
        .otherwise(pl.lit(None, pl.String))
    )


VERSION_MAP_STATUSES = ("single", "mixed", "none", "all_empty", "not_queried")


def _version_map(
    local: pl.DataFrame,
    ef: pl.DataFrame,
    latest: pl.DataFrame,
    queried: pl.DataFrame,
) -> pl.DataFrame:
    """One row per local numeric version dir: which ESGF version its files are.

    A file *matches* a version when the name and size agree. ``mapped_version``
    is the version most files match (ties: the newest). ``status``: ``single``
    (every file that matches any version matches the mapped one), ``mixed``
    (files from more than one version, e.g. overlapping time chunks), ``none``
    (no file matches), ``all_empty`` (every file is 0 bytes, so nothing can
    match: the dir is a placeholder for the dataset and maps to the latest
    ESGF version, null if the dataset is not on ESGF), ``not_queried`` (the
    dataset was not queried, e.g. a pilot run: no mapping).
    """
    num = local.filter(
        pl.col("local_dir").is_not_null() & pl.col("match_version").is_null()
    )
    dirs = num.group_by("local_dir", *QUERY_FACETS, "version").agg(
        n_files=pl.len(), n_empty=(pl.col("size_bytes") == 0).sum()
    )
    hits = num.join(ef, on=[*QUERY_FACETS, "name"], how="inner").filter(
        pl.col("esgf_size") == pl.col("size_bytes")
    )
    per_v = hits.group_by("local_dir", "esgf_version").agg(
        n_match=pl.col("path").n_unique()
    )
    best = (
        per_v.sort(["n_match", "esgf_version"], descending=True)
        .group_by("local_dir", maintain_order=True)
        .agg(
            mapped_version=pl.col("esgf_version").first(),
            n_mapped=pl.col("n_match").first(),
            esgf_versions=pl.col("esgf_version").sort(),
        )
    )
    any_hit = hits.group_by("local_dir").agg(n_any_match=pl.col("path").n_unique())
    all_empty = pl.col("n_empty") == pl.col("n_files")
    return (
        dirs.join(best, on="local_dir", how="left")
        .join(any_hit, on="local_dir", how="left")
        .join(
            latest.select(*QUERY_FACETS, "latest_version"), on=QUERY_FACETS, how="left"
        )
        .join(queried, on=QUERY_FACETS, how="left")
        .with_columns(
            pl.col("n_mapped", "n_any_match").fill_null(0),
            mapped_version=pl.when(pl.col("_q").is_null())
            .then(pl.lit(None, pl.String))
            .when(all_empty)
            .then(pl.col("latest_version"))
            .otherwise(pl.col("mapped_version")),
            status=pl.when(pl.col("_q").is_null())
            .then(pl.lit("not_queried"))
            .when(all_empty)
            .then(pl.lit("all_empty"))
            .when(pl.col("mapped_version").is_null())
            .then(pl.lit("none"))
            .when(pl.col("n_mapped") == pl.col("n_any_match"))
            .then(pl.lit("single"))
            .otherwise(pl.lit("mixed")),
        )
        .select(
            "local_dir",
            *QUERY_FACETS,
            pl.col("version").alias("local_version"),
            "n_files",
            "n_empty",
            "n_any_match",
            "mapped_version",
            "n_mapped",
            "esgf_versions",
            "status",
        )
        .sort("local_dir")
    )


def compare(
    holdings: pl.LazyFrame,
    esgf_datasets: pl.DataFrame,
    esgf_files: pl.DataFrame,
    queried: pl.DataFrame | None = None,
) -> tuple[pl.DataFrame, pl.DataFrame, pl.DataFrame]:
    """Join local files with ESGF records.

    Returns (local, missing_local, version_map):

    ``local``: one row per local file (path, rel_path, facets, version, name,
    size_bytes) plus ``esgf_status``, ``esgf_version`` (the version matched,
    which for files outside a version dir is the one whose size matches, else
    the latest), ``esgf_size``, ``esgf_checksum``, ``esgf_checksum_type``,
    ``esgf_url``, ``latest_version``, ``superseded``, ``retracted``, and
    ``local_dir`` (set for numeric and bare-date version dirs: repairs go
    there, in place, not to a new ``vYYYYMMDD`` dir), ``version_known``
    (False for a numeric dir's file unless the dir maps to ``esgf_version``
    alone: a size difference then need not mean damage).

    Numeric version dirs (``.../gn/1/``) match ESGF by name, like files outside
    a version dir: size match first, then the dir's mapped version (see
    ``_version_map``), then the latest. Bare-date dirs (``20201224``) match
    ``v20201224``.

    ``missing_local``: ESGF files in a version held locally that are absent
    from that local directory. A numeric dir counts as holding its mapped
    version only when its map status is ``single`` or ``all_empty``. ``local_dir`` is set for
    rows that belong in a numeric or bare-date dir.

    ``version_map``: one row per numeric version dir (``_version_map``).

    ``queried``: the facet combinations that were queried; anything else is
    ``not_queried`` (e.g. a pilot run on one source_id).
    """
    local = (
        holdings.filter(pl.col("file_type") == "file", pl.col("facet_parse_ok"))
        .select("path", "rel_path", *QUERY_FACETS, "version", "name", "size_bytes")
        .collect()
        .with_columns(match_version=_match_version(), local_dir=_local_dir())
    )
    if "urls" not in esgf_files.columns:  # written before urls existed
        esgf_files = esgf_files.with_columns(
            urls=pl.when(pl.col("url").is_not_null())
            .then(pl.concat_list("url"))
            .otherwise(pl.lit([], pl.List(pl.String)))
        )
    if "globus_urls" not in esgf_files.columns:  # written before globus_urls
        esgf_files = esgf_files.with_columns(globus_urls=pl.lit([], pl.List(pl.String)))
    ds = esgf_datasets
    latest = (
        ds.sort("version")
        .group_by(QUERY_FACETS)
        .agg(
            latest_version=pl.col("version").filter(pl.col("latest")).max(),
            max_version=pl.col("version").max(),
            esgf_versions=pl.col("version"),
        )
        .with_columns(latest_version=pl.coalesce("latest_version", "max_version"))
        .drop("max_version")
    )
    ver_flags = ds.select(*QUERY_FACETS, "version", "retracted")
    ef = esgf_files.select(
        *QUERY_FACETS,
        pl.col("version").alias("esgf_version"),
        "name",
        pl.col("size_bytes").alias("esgf_size"),
        pl.col("checksum").alias("esgf_checksum"),
        pl.col("checksum_type").alias("esgf_checksum_type"),
        pl.col("url").alias("esgf_url"),
        pl.col("urls").alias("esgf_urls"),
        pl.col("globus_urls").alias("esgf_globus_urls"),
    )
    queried = (
        (local.select(QUERY_FACETS).unique() if queried is None else queried)
        .select(QUERY_FACETS)
        .unique()
        .with_columns(_q=pl.lit(True))
    )
    vmap = _version_map(local, ef, latest, queried)
    local = local.join(
        vmap.select(
            "local_dir",
            pl.col("mapped_version"),
            pl.col("status").alias("map_status"),
        ),
        on="local_dir",
        how="left",
    )

    # Candidate ESGF records per local file: same name, and same version when
    # the local version is known. Prefer a size match, then the dir's mapped
    # version, then the latest version.
    cand = (
        local.join(ef, on=[*QUERY_FACETS, "name"], how="inner")
        .filter(
            pl.col("match_version").is_null()
            | (pl.col("match_version") == pl.col("esgf_version")),
            # a placeholder dir takes files from its mapped (latest) version only
            (pl.col("map_status") != "all_empty").fill_null(True)
            | (pl.col("esgf_version") == pl.col("mapped_version")),
        )
        .join(latest.select(*QUERY_FACETS, "latest_version"), on=QUERY_FACETS)
        .with_columns(
            _rank=pl.when(pl.col("esgf_size") == pl.col("size_bytes"))
            .then(0)
            .when(pl.col("esgf_version") == pl.col("mapped_version"))
            .then(1)
            .when(pl.col("esgf_version") == pl.col("latest_version"))
            .then(2)
            .otherwise(3)
        )
        .sort("_rank", "esgf_version", descending=[False, True])
        .unique("path", keep="first", maintain_order=True)
        .select("path", *ef.columns[len(QUERY_FACETS) :])
        .drop("name")
    )
    best = (
        local.join(cand, on="path", how="left")
        .join(latest, on=QUERY_FACETS, how="left")
        .join(
            ver_flags.rename({"version": "esgf_version"}),
            on=[*QUERY_FACETS, "esgf_version"],
            how="left",
        )
        .join(queried, on=QUERY_FACETS, how="left")
    )

    on_esgf = pl.col("latest_version").is_not_null()
    ver_known = pl.col("match_version").is_null() | pl.col(
        "esgf_versions"
    ).list.contains(pl.col("match_version"))
    status = (
        pl.when(pl.col("_q").is_null())
        .then(pl.lit("not_queried"))
        .when(~on_esgf)
        .then(pl.lit("dataset_not_on_esgf"))
        .when(
            pl.col("esgf_size").is_not_null()
            & (pl.col("esgf_size") == pl.col("size_bytes"))
        )
        .then(pl.lit("match"))
        .when(pl.col("esgf_size").is_not_null())
        .then(pl.lit("size_mismatch"))
        .when(~ver_known)
        .then(pl.lit("version_not_on_esgf"))
        .otherwise(pl.lit("not_in_esgf_version"))
    )
    # the version a file is held as: its DRS dir, else its dir's single map
    held_version = pl.coalesce(
        "match_version",
        pl.when(pl.col("map_status").is_in(["single", "all_empty"])).then(
            pl.col("mapped_version")
        ),
    )
    local_out = (
        best.with_columns(
            esgf_status=status,
            superseded=held_version.is_not_null()
            & on_esgf
            & (held_version < pl.col("latest_version")),
            retracted=pl.col("retracted").fill_null(False),
            # a numeric dir's file is only known to be in esgf_version when the
            # dir maps to that one version; otherwise a size or checksum
            # difference may just mean an older version
            version_known=pl.col("local_dir").is_null()
            | pl.col("match_version").is_not_null()
            | (
                pl.col("map_status").is_in(["single", "all_empty"])
                & (pl.col("esgf_version") == pl.col("mapped_version"))
            ).fill_null(False),
        )
        .select(
            "path",
            "rel_path",
            *QUERY_FACETS,
            "version",
            "name",
            "size_bytes",
            "esgf_status",
            "esgf_version",
            "esgf_size",
            "esgf_checksum",
            "esgf_checksum_type",
            "esgf_url",
            "esgf_urls",
            "esgf_globus_urls",
            "latest_version",
            "superseded",
            "retracted",
            "local_dir",
            "version_known",
            "map_status",
        )
        .sort("rel_path")
    )

    held = local.with_columns(held=held_version).filter(pl.col("held").is_not_null())
    held_dirs = (
        held.select(*QUERY_FACETS, pl.col("held").alias("version"), "local_dir")
        .sort("local_dir", nulls_last=False)
        .unique([*QUERY_FACETS, "version"], keep="first", maintain_order=True)
    )
    missing = (
        esgf_files.join(held_dirs, on=[*QUERY_FACETS, "version"], how="inner")
        .join(
            held.select(*QUERY_FACETS, pl.col("held").alias("version"), "name"),
            on=[*QUERY_FACETS, "version", "name"],
            how="anti",
        )
        .sort(*QUERY_FACETS, "version", "name")
    )
    return local_out, missing, vmap
