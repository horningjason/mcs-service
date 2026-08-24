"""GeoPackage resolution, loading, caching, and hot-reload for the RCL layer.

Backed by i3_fe_core.gis.DatasetCache — McsDatasetSpec below is the seam that
plugs MCS's GeoPackage into that shared cache/reload engine, exactly as LVF's
LvfDatasetSpec and the GCS's GcsDatasetSpec do.

Only the RCL layer is loaded — the MCS does not consult SSAP (§3.1). That is
unchanged by the DatasetCache port, which is about the caching and reload
mechanism, not about which layers are read.

SCOPE OF THIS MODULE

This module owns resolution, loading, caching and reload state. Reload
success/failure NOTIFICATION is the caller's job via the on_success/on_failure
callbacks passed to watch() — the same split both siblings use. This module
therefore has no dependency on state notifiers or metrics; before the port it
set ElementState inline, which duplicated (and raced) the decision
src/app/lifecycle.py was already making.

DATA REPRESENTATION

Unlike both siblings, which hold list[RCLRecord] built by their own
src/gis/records.py, MCS holds a pandas DataFrame in runtime_state.rcl: Gate 2
filters it with vectorised pandas operations, and runtime_state.rcl_by_state
partitions it. The spec below therefore adapts the DataFrame into the cache
seam rather than converting to record objects — the representation is
deliberately unchanged.

CACHE FILE NAMING

DatasetCache derives its own cache path as
``splitext(source_path)[0] + f".{cache_key}.cache.json"``, so the cache file is
``<gpkg>.mcs.cache.json`` — NOT the ``<gpkg>.cache.json`` this module wrote
before the port. Any pre-port cache file is orphaned and can be deleted.
.gitignore's ``*.cache.json`` / ``*.cache.json.tmp`` patterns still match both.

JSON-ABILITY IS THIS MODULE'S RESPONSIBILITY

DatasetCache._write_cache calls ``json.dump(data, f)`` with no ``default=``
handler and catches only OSError. Before the port this module passed its own
``default=`` coercion, so non-JSON-able values were silently stringified. They
are not any more: a pd.Timestamp reaching core raises TypeError straight out of
DatasetCache.load(). The RoadCenterLine layer has three datetime columns
(DateUpdate, Effective, Expire), so serialize() below coerces them explicitly.
That also fixes a pre-port bug: the old ``default=`` handler called
``.isoformat()`` on pd.NaT — which is a datetime subclass — and cached null
dates as the literal string "NaT" rather than null.
"""

from __future__ import annotations

import datetime
import glob
import logging
import os
from typing import Callable, Optional

import geopandas as gpd
import pandas as pd

from i3_fe_core.gis import DatasetCache

from src import runtime_state

log = logging.getLogger(__name__)

# Columns coerced to numeric for Gate 2's house-number range comparison.
_NUMERIC_COLS = ("FromAddr_L", "ToAddr_L", "FromAddr_R", "ToAddr_R")

_gis_last_loaded: Optional[datetime.datetime] = None
_cache: Optional[DatasetCache] = None


def _clean(val) -> str | None:
    """Normalise a GeoPackage value: strip whitespace, return None if blank."""
    if val is None:
        return None
    if isinstance(val, float) and pd.isna(val):
        return None
    s = str(val).strip()
    return s if s else None


def _poll_interval_seconds() -> int:
    return int(os.environ.get("MCS_GPKG_POLL_INTERVAL_SECONDS", "60"))


def resolve_gpkg_path(path: str) -> str | None:
    """
    Resolve MCS_GPKG_PATH to an actual .gpkg file.

    If path is a directory, auto-discover the .gpkg file inside it by
    extension — no specific file name is required. Returns None (and logs
    an error) if the directory contains zero or multiple .gpkg files.
    If path is not a directory, it is returned unchanged (direct file path).

    Callers must resolve BEFORE building McsDatasetSpec: DatasetCache derives
    its cache filename from spec.source_path and stats that same path in
    watch(), so it has to be the concrete .gpkg file, never the directory.
    """
    if not os.path.isdir(path):
        return path

    candidates = sorted(glob.glob(os.path.join(path, "*.gpkg")))
    if not candidates:
        log.error("No .gpkg file found in directory: %s", path)
        return None
    if len(candidates) > 1:
        log.error(
            "Multiple .gpkg files found in %s — resolve the ambiguity by "
            "removing extras or pointing MCS_GPKG_PATH at the exact file: %s",
            path, candidates,
        )
        return None
    log.info("Auto-discovered GeoPackage: %s", candidates[0])
    return candidates[0]


def build_rcl_by_state() -> None:
    """
    Partition runtime_state.rcl by state into runtime_state.rcl_by_state, so
    Gate 2 Step 1 can look up a state's candidate set directly instead of
    scanning the full RCL table on every request. Mirrors the A1_L/A1_R match
    in gate2.run().
    """
    rcl = runtime_state.rcl
    if rcl.empty or "A1_L" not in rcl.columns or "A1_R" not in rcl.columns:
        runtime_state.rcl_by_state = {}
        return
    a1_l = rcl["A1_L"].fillna("").str.upper()
    a1_r = rcl["A1_R"].fillna("").str.upper()
    runtime_state.rcl_by_state = {
        state: rcl[a1_l.eq(state) | a1_r.eq(state)]
        for state in pd.concat([a1_l, a1_r]).unique()
        if state
    }


def _coerce_numeric_columns(df: pd.DataFrame) -> None:
    """In-place numeric coercion of the house-number range columns."""
    for col in _NUMERIC_COLS:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")


class McsDatasetSpec:
    """DatasetSpec adapter: plugs the MCS GeoPackage's RoadCenterLine layer
    into i3_fe_core.gis.DatasetCache.

    Structural Protocol (i3_fe_core.gis.dataset.DatasetSpec) — there is no base
    class to inherit; supplying the members is what makes this a spec.
    """

    def __init__(self, gpkg_path: str) -> None:
        self._gpkg_path = gpkg_path

    @property
    def source_path(self) -> str:
        return self._gpkg_path

    @property
    def cache_key(self) -> str:
        return "mcs"

    def populate_from_source(self, now: datetime.datetime) -> None:
        """Read the RoadCenterLine layer and normalise its columns.

        Builds into a local frame and publishes to runtime_state only once the
        read and normalisation have both succeeded, so a failed hot reload
        leaves the previously-loaded dataset serving rather than emptying it.
        Exceptions propagate: DatasetCache.watch() turns them into on_failure,
        and the startup path in src/app/lifecycle.py catches them there.
        """
        global _gis_last_loaded

        log.info("Loading RoadCenterLine from %s …", self._gpkg_path)
        gdf = gpd.read_file(
            self._gpkg_path, layer=runtime_state.rcl_layer, engine="pyogrio"
        )

        df = pd.DataFrame(gdf.drop(columns=["geometry"]))

        # Normalise string columns — includes both numpy object and Arrow-backed
        # types (pyogrio yields Arrow-backed string dtypes under pandas 3.x, so
        # select_dtypes(include="object") would miss them).
        for col in df.columns:
            if col in _NUMERIC_COLS:
                continue
            dtype_str = str(df[col].dtype)
            if any(t in dtype_str for t in ("object", "string", "str", "large_string")):
                df[col] = df[col].apply(_clean)
            elif any(t in dtype_str for t in ("int", "float", "date")):
                pass
            else:
                try:
                    df[col] = df[col].apply(_clean)
                except Exception:
                    pass

        _coerce_numeric_columns(df)

        runtime_state.rcl = df.reset_index(drop=True)
        build_rcl_by_state()
        _gis_last_loaded = now
        log.info("RoadCenterLine loaded: %d records", len(runtime_state.rcl))

    def populate_from_cache(self, payload: dict, now: datetime.datetime) -> None:
        global _gis_last_loaded

        runtime_state.rcl = pd.DataFrame(payload["rcl"])
        # Re-apply numeric coercion: JSON stores numbers, but coerce to stay
        # safe against string bleed from a hand-edited or older cache.
        _coerce_numeric_columns(runtime_state.rcl)
        build_rcl_by_state()
        _gis_last_loaded = now
        log.info("Loaded %d RCL records from cache", len(runtime_state.rcl))

    def serialize(self) -> dict:
        """Return a strictly JSON-able payload of runtime_state.rcl.

        Strictness matters: core's _write_cache has no ``default=`` fallback and
        catches only OSError, so anything it cannot serialise raises TypeError
        out of DatasetCache.load(). Datetime columns become ISO-8601 strings
        (NaT -> None) and every remaining null becomes None.
        """
        df = runtime_state.rcl
        if df.empty:
            return {"rcl": []}

        out = df.copy()
        for col in out.columns:
            if "datetime" in str(out[col].dtype):
                out[col] = out[col].apply(
                    lambda v: None if pd.isna(v) else v.isoformat()
                )

        # astype(object) first so None survives — .where() on a float column
        # coerces None straight back to NaN, which is not valid JSON.
        out = out.astype(object).where(out.notna(), other=None)
        return {"rcl": out.to_dict(orient="records")}


def load(gpkg_path: str, now: datetime.datetime) -> None:
    """
    Load the RoadCenterLine layer into runtime_state.rcl — from the JSON cache
    when the GeoPackage mtime is unchanged, otherwise from the GeoPackage.

    gpkg_path may be a direct .gpkg file path, or a directory containing
    exactly one .gpkg file (auto-discovered by extension). A directory holding
    zero or multiple .gpkg files is logged and returns without loading, leaving
    runtime_state.rcl empty — the caller decides what that means for
    ElementState.

    Raises whatever the underlying read raises (missing file, unreadable
    GeoPackage, absent layer). src/app/lifecycle.py catches those and degrades
    to ServiceDisruption rather than aborting startup.
    """
    global _cache

    resolved_path = resolve_gpkg_path(gpkg_path)
    if resolved_path is None:
        return

    _cache = DatasetCache(
        McsDatasetSpec(resolved_path),
        poll_interval_seconds=_poll_interval_seconds(),
    )
    _cache.load(now)


def watch(
    get_now: Callable[[], datetime.datetime],
    on_success: Callable[[], None],
    on_failure: Callable[[Exception], None],
) -> None:
    """Blocking loop (run in a daemon thread): poll the GeoPackage mtime and
    hot-reload on change via the DatasetCache built by load(). No-op if load()
    has not been called or resolved to a file."""
    if _cache is not None:
        _cache.watch(get_now, on_success, on_failure)


def is_reloading() -> bool:
    """True while a hot reload is in flight."""
    return _cache.is_reloading if _cache is not None else False


def rcl_count() -> int:
    return len(runtime_state.rcl)


def last_loaded() -> Optional[datetime.datetime]:
    return _gis_last_loaded
