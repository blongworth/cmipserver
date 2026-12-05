"""Copernicus Climate Data Store (CDS) products: plan, fetch, check.

A product manifest with ``source.kind: cds`` (ERA5) fetches the groups that
have a ``cds`` block, one variable per request, one request per store file:

- daily files (``{date:%Y-%m-%d}``): the hours listed in the group's
  ``time``;
- year files of monthly means (``{year}``): the months of that year that
  are final. The current year's file grows each month, so it is re-fetched
  and replaced (``present_incomplete``).

Only final data is planned: a period is planned once it is
``final_lag_months`` old (``final_through``), and every downloaded time step
must carry the source's ``expver`` (``0001``, final ERA5; ERA5T is
``0005``). Present files can be audited for ERA5T (``check_expver``):
those are ``present_preliminary`` and planned for replacement.

Planning reads the store only inside the window (``stat``, plus a header
read for year files and, with ``check_expver``, every present file). It
never lists the whole product tree and makes no network calls; the CDS has
no listing to compare with.

Nothing here writes to the store.
"""

from __future__ import annotations

import calendar
import json
import os
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path

import polars as pl

from whoi_cmip.download import FetchError
from whoi_cmip.manifest import FetchItem, ProductGroup, ProductManifest

STATUSES = (
    "missing",
    "present_ok",
    "present_incomplete",
    "present_preliminary",
    "present_unreadable",
)
# Statuses that plan a fetch, and whether the fetch replaces a store file.
PLANNED = {"missing": False, "present_incomplete": True, "present_preliminary": True}

EXPECTED_SCHEMA = {
    "rel_path": pl.String,
    "product": pl.String,
    "group": pl.String,
    "frequency": pl.String,
    "level": pl.String,
    "variable_id": pl.String,
    "period": pl.String,
    "cds_dataset": pl.String,
    "request": pl.String,  # JSON
    "n_steps": pl.Int64,
    "time_first": pl.String,
    "time_last": pl.String,
}
STATUS_SCHEMA = {
    **EXPECTED_SCHEMA,
    "local_path": pl.String,
    "local_size": pl.Int64,
    "local_n_time": pl.Int64,
    "local_expver": pl.String,
    "reference_path": pl.String,
    "status": pl.String,
    "detail": pl.String,
}


# --- dates -------------------------------------------------------------------


def month_end(y: int, m: int) -> date:
    return date(y, m, calendar.monthrange(y, m)[1])


def add_months(d: date, n: int) -> date:
    """First day of the month ``n`` months from ``d``'s month."""
    k = d.year * 12 + d.month - 1 + n
    return date(k // 12, k % 12 + 1, 1)


def final_through(today: date, lag_months: int) -> date:
    """Last day of the newest month that is final: the month ``lag_months``
    before ``today``'s month (2026-11-19, lag 3 -> 2026-08-31)."""
    m = add_months(today, -lag_months)
    return month_end(m.year, m.month)


def default_window(today: date, lag_months: int, months: int = 12) -> tuple[date, date]:
    end = final_through(today, lag_months)
    return add_months(end, -(months - 1)), end


# --- expected files ------------------------------------------------------------


def _request(
    g: ProductGroup, var: str, year: int, months: list[int], day: int | None
) -> dict:
    r: dict = {
        "product_type": [g.cds.product_type],
        "variable": [var],
        "year": [f"{year:04d}"],
        "month": [f"{m:02d}" for m in months],
    }
    if day is not None:
        r["day"] = [f"{day:02d}"]
    r |= g.cds.request
    r.setdefault("data_format", "netcdf")
    r.setdefault("download_format", "unarchived")
    return r


def _local(m: ProductManifest, g: ProductGroup, var: str, fields: dict) -> str:
    fname = g.file_pattern.format(variable=var, **fields)
    local = g.template.format(
        remote_dir=g.remote_dir,
        file=fname,
        frequency=g.frequency,
        level=g.level,
        variable=var,
        year=fields.get("year"),
    )
    return f"{m.store_prefix}/{local}"


def expected(m: ProductManifest, start: date, end: date) -> pl.DataFrame:
    """One row per file of the cds groups inside [start, end]: daily files for
    each day, year files for each year with the months through ``end``."""
    if not m.is_cds:
        raise ValueError(f"{m.product}: not a cds product")
    rows = []
    for g in m.groups:
        if g.cds is None:
            continue
        lo = max(start, g.cds.start)
        base = {
            "product": m.product,
            "group": g.remote_dir,
            "frequency": g.frequency,
            "level": g.level,
            "cds_dataset": g.cds.dataset,
        }
        if g.cds_daily:
            times = sorted(g.cds.request["time"])
            d = lo
            while d <= end:
                for var in g.cds_variables:
                    rows.append(
                        base
                        | {
                            "rel_path": _local(m, g, var, {"date": d}),
                            "variable_id": var,
                            "period": d.isoformat(),
                            "request": json.dumps(
                                _request(g, var, d.year, [d.month], d.day)
                            ),
                            "n_steps": len(times),
                            "time_first": f"{d.isoformat()}T{times[0]}:00",
                            "time_last": f"{d.isoformat()}T{times[-1]}:00",
                        }
                    )
                d += timedelta(days=1)
            continue
        yr = m.year_range(g)
        for y in range(lo.year, end.year + 1):
            if yr and y < yr[0]:
                continue
            first = g.cds.start.month if y == g.cds.start.year else 1
            last = 12 if y < end.year else end.month
            if y == end.year and end != month_end(y, end.month):
                last -= 1
            if last < first:
                continue
            months = list(range(first, last + 1))
            for var in g.cds_variables:
                rows.append(
                    base
                    | {
                        "rel_path": _local(m, g, var, {"year": y}),
                        "variable_id": var,
                        "period": str(y),
                        "request": json.dumps(_request(g, var, y, months, None)),
                        "n_steps": len(months),
                        "time_first": f"{y:04d}-{first:02d}-01T00:00:00",
                        "time_last": f"{y:04d}-{last:02d}-01T00:00:00",
                    }
                )
    return pl.DataFrame(rows, schema=EXPECTED_SCHEMA)


# --- store -------------------------------------------------------------------


def read_expver(path: str | os.PathLike) -> tuple[int | None, list[str] | None]:
    """(time steps, expver per step) of a file; expver None if the file has
    none (old-CDS files). Raises on unreadable files."""
    import netCDF4

    from whoi_cmip.ncinfo import time_var

    with netCDF4.Dataset(path, mode="r") as ds:
        t = time_var(ds)
        n = int(ds.variables[t].shape[0]) if t and ds.variables[t].ndim else None
        if "expver" not in ds.variables:
            return n, None
        v = ds.variables["expver"][...]
        vals = v.tolist() if hasattr(v, "tolist") else v
        return n, [str(x) for x in (vals if isinstance(vals, list) else [vals])]


def _newest_in_dir(store: Path, m: ProductManifest, g: ProductGroup, var: str):
    """Newest store file of (group, variable) by its date/year in the name,
    from one directory listing (names only, no stat)."""
    from whoi_cmip.catalog.reanalysis import group_regex

    probe = _local(m, g, var, {"date": date(2000, 1, 1)} if g.dated else {"year": 0})
    d = store / Path(probe).parent
    rx = group_regex(g)
    root = store / m.store_prefix
    best = None
    try:
        names = os.listdir(d)
    except FileNotFoundError:
        return None
    for name in names:
        rel = (d / name).relative_to(root).as_posix()
        hit = rx.fullmatch(rel)
        if hit and hit["variable"] == var:
            key = hit.groupdict().get("date") or hit.groupdict().get("year")
            if best is None or key > best[0]:
                best = (key, d / name)
    return str(best[1]) if best else None


def status(
    exp: pl.DataFrame,
    m: ProductManifest,
    store_root: str | os.PathLike,
    check_expver: bool = False,
) -> pl.DataFrame:
    """Store status of each expected file. ``missing``; ``present_ok``;
    ``present_incomplete`` (a year file with fewer months than now final);
    ``present_preliminary`` (``check_expver``: some step is not the
    source's expver, i.e. ERA5T); ``present_unreadable`` (report only: the
    repair path handles damaged files)."""
    store = Path(store_root)
    want = m.source.expver
    groups = {g.remote_dir: g for g in m.groups if g.cds is not None}
    rows = []
    for r in exp.to_dicts():
        p = store / r["rel_path"]
        r |= {k: None for k in STATUS_SCHEMA if k not in r}
        try:
            st = p.stat()
        except FileNotFoundError:
            r["status"] = "missing"
            rows.append(r)
            continue
        r["local_path"], r["local_size"] = str(p), st.st_size
        yearly = groups[r["group"]].yearly
        r["status"] = "present_ok"
        if yearly or check_expver:
            try:
                n, ev = read_expver(p)
            except OSError, RuntimeError, ValueError, KeyError, IndexError:
                r["status"], r["detail"] = "present_unreadable", "header not readable"
                rows.append(r)
                continue
            r["local_n_time"] = n
            if ev is not None:
                r["local_expver"] = ",".join(sorted(set(ev)))
            if check_expver and ev is not None and set(ev) != {want}:
                r["status"] = "present_preliminary"
                r["detail"] = f"expver {r['local_expver']}, want {want}"
            elif yearly and n is not None and n < r["n_steps"]:
                r["status"] = "present_incomplete"
                r["detail"] = f"{n} months, {r['n_steps']} final"
        rows.append(r)
    out = pl.DataFrame(rows, schema=STATUS_SCHEMA)
    return _references(out, m, store)


def _references(st: pl.DataFrame, m: ProductManifest, store: Path) -> pl.DataFrame:
    """reference_path: for a replacement, the file it replaces; otherwise the
    newest present file of the same (group, variable) in the window, else the
    newest one in the variable's directory."""
    groups = {g.remote_dir: g for g in m.groups if g.cds is not None}
    newest: dict[tuple[str, str], str | None] = {}
    present = st.filter(pl.col("status") == "present_ok").sort("period")
    for r in present.iter_rows(named=True):
        newest[(r["group"], r["variable_id"])] = r["local_path"]
    refs = []
    for r in st.iter_rows(named=True):
        key = (r["group"], r["variable_id"])
        if r["status"] in ("present_incomplete", "present_preliminary"):
            refs.append(r["local_path"])
            continue
        if key not in newest:
            newest[key] = _newest_in_dir(store, m, groups[key[0]], key[1])
        refs.append(newest[key])
    return st.with_columns(reference_path=pl.Series(refs, dtype=pl.String))


def fetch_items(st: pl.DataFrame, m: ProductManifest) -> list[FetchItem]:
    todo = st.filter(pl.col("status").is_in(list(PLANNED)))
    return [
        FetchItem(
            rel_path=r["rel_path"],
            variable_id=r["variable_id"],
            cds_dataset=r["cds_dataset"],
            request=json.loads(r["request"]),
            n_steps=r["n_steps"],
            time_first=r["time_first"],
            time_last=r["time_last"],
            expver=m.source.expver,
            reference_path=r["reference_path"],
            replaces=PLANNED[r["status"]],
            reason=r["status"],
        )
        for r in todo.sort("rel_path").iter_rows(named=True)
    ]


# --- fetch -------------------------------------------------------------------

# fetcher(item, target) writes the requested file to target, or raises.
Fetcher = Callable[[FetchItem, Path], None]


def cdsapi_fetcher() -> Fetcher:
    """Fetch with ``cdsapi``. Credentials come from the account's own
    ``~/.cdsapirc`` (or CDSAPI_URL / CDSAPI_KEY); never from the repo."""
    import threading

    import cdsapi

    local = threading.local()

    def fetch(item: FetchItem, target: Path) -> None:
        try:
            if not hasattr(local, "client"):
                local.client = cdsapi.Client(quiet=True, progress=False)
            local.client.retrieve(item.cds_dataset, dict(item.request), str(target))
        except Exception as exc:  # cdsapi raises bare Exception
            raise FetchError(f"{type(exc).__name__}: {exc}") from exc

    return fetch


# --- check -------------------------------------------------------------------


def _iso(s: str | None) -> str | None:
    return s[:19] if s else None


def _shape(ds, var: str, time_name: str | None) -> tuple:
    v = ds.variables[var]
    return tuple(n for d, n in zip(v.dimensions, v.shape) if d != time_name)


def _levels(ds) -> list[float] | None:
    for name in ("pressure_level", "level"):
        if name in ds.variables:
            return sorted(float(x) for x in ds.variables[name][:])
    return None


def check_fetched(path: str | os.PathLike, item: FetchItem) -> str | None:
    """Content check for a downloaded CDS file. Returns the problem or None.

    Readable NetCDF with one data variable; exactly ``n_steps`` time steps
    from ``time_first`` to ``time_last``; every step's ``expver`` is the
    source's; same variable name, units, grid and levels as
    ``reference_path``; for a replacement, the months the old file held as
    final are unchanged."""
    import netCDF4
    import numpy as np

    from whoi_cmip.ncinfo import NC_ERRORS, check_file, time_var

    row = check_file(path)
    if row["nc_status"] != "ok":
        return f"nc_status={row['nc_status']}: {row['nc_error']}"
    dv = row["data_vars"] or []
    if len(dv) != 1:
        return f"expected one data variable, got {dv}"
    var = dv[0]
    if row["n_time"] != item.n_steps:
        return f"{row['n_time']} time steps, expected {item.n_steps}"
    got = (_iso(row["time_first"]), _iso(row["time_last"]))
    want = (item.time_first, item.time_last)
    if "day" not in (item.request or {}):
        # monthly means: accumulations are stamped 06:00, others 00:00
        got, want = tuple(g and g[:10] for g in got), tuple(w[:10] for w in want)
    if got != want:
        return f"time {got[0]}..{got[1]}, expected {want[0]}..{want[1]}"
    try:
        _, ev = read_expver(path)
    except NC_ERRORS as exc:
        return f"expver: {type(exc).__name__}: {exc}"
    if item.expver is not None:
        if ev is None:
            return "no expver variable"
        if set(ev) != {item.expver}:
            return f"expver {sorted(set(ev))}, expected {item.expver}"
    ref = item.reference_path
    if not ref or not os.path.exists(ref):
        return None
    try:
        with (
            netCDF4.Dataset(path, mode="r") as new,
            netCDF4.Dataset(ref, mode="r") as old,
        ):
            if var not in old.variables:
                return f"variable {var} not in reference {ref}"
            tn, to = time_var(new), time_var(old)
            for what, a, b in (
                (
                    "units",
                    getattr(new.variables[var], "units", None),
                    getattr(old.variables[var], "units", None),
                ),
                ("grid", _shape(new, var, tn), _shape(old, var, to)),
                ("levels", _levels(new), _levels(old)),
            ):
                if a != b:
                    return f"{what} {a!r} differs from reference {b!r} ({ref})"
            if item.replaces and "expver" in old.variables and to and tn:
                return _same_final_steps(new, old, var, tn, to, item.expver, np)
    except NC_ERRORS as exc:
        return f"reference compare: {type(exc).__name__}: {exc}"
    return None


def _same_final_steps(new, old, var, tn, to, want, np) -> str | None:
    """Steps the old file held with the final expver must be equal in the
    new file (a year-file rewrite only adds months)."""
    ot, nt = old.variables[to][:].tolist(), new.variables[tn][:].tolist()
    if getattr(old.variables[to], "units", None) != getattr(
        new.variables[tn], "units", None
    ):
        return "time units differ from the replaced file"
    oe = [str(x) for x in old.variables["expver"][:].tolist()]
    pos = {t: i for i, t in enumerate(nt)}
    for i, (t, e) in enumerate(zip(ot, oe)):
        if e != want:
            continue
        j = pos.get(t)
        if j is None:
            return f"final step {t} of the replaced file is missing"
        a, b = old.variables[var][i], new.variables[var][j]
        if not np.ma.allequal(a, b):
            return f"final step {t} differs from the replaced file"
    return None


# --- report helpers ----------------------------------------------------------


def summary(st: pl.DataFrame) -> pl.DataFrame:
    """Files and period range by (group, status)."""
    return (
        st.group_by("group", "status")
        .agg(
            files=pl.len(),
            first=pl.col("period").min(),
            last=pl.col("period").max(),
        )
        .sort("group", "status")
    )
