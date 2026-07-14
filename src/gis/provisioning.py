"""GeoPackage resolution, loading, and JSON-cache management for the RCL layer.

Extracted from server.py to mirror lvf-service's src/gis/provisioning.py
pattern. Only the RCL layer is loaded — the MCS does not consult SSAP (§3.1).
"""

from __future__ import annotations

import datetime
import glob
import json
import logging
import os

import geopandas as gpd
import pandas as pd

from src import runtime_state

log = logging.getLogger(__name__)


def _clean(val) -> str | None:
    """Normalise a GeoPackage value: strip whitespace, return None if blank."""
    if val is None:
        return None
    if isinstance(val, float) and pd.isna(val):
        return None
    s = str(val).strip()
    return s if s else None


def resolve_gpkg_path(path: str) -> str | None:
    """
    Resolve MCS_GPKG_PATH to an actual .gpkg file.

    If path is a directory, auto-discover the .gpkg file inside it by
    extension — no specific file name is required. Returns None (and logs
    an error) if the directory contains zero or multiple .gpkg files.
    If path is not a directory, it is returned unchanged (direct file path).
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


def load(gpkg_path: str) -> None:
    """
    Load the RoadCenterLine layer from the GeoPackage into runtime_state.rcl.
    gpkg_path may be a direct .gpkg file path, or a directory containing
    exactly one .gpkg file (auto-discovered by extension).
    Checks for a JSON cache alongside the resolved GPKG (same name,
    .cache.json extension); on a cache hit, loads from JSON instead of
    re-reading the GPKG. The cache is invalidated when the GPKG mtime changes.
    Writes are atomic (temp file + os.replace) so concurrent workers never
    observe a half-written cache.

    Only the RCL layer is loaded — the MCS does not consult SSAP (§3.1).

    Sets ElementState via runtime_state.element_notifier on load success/failure
    (a no-op if the notifier has not been built yet, e.g. under bare
    programmatic use without core_components.build_core_components()).
    """
    resolved_path = resolve_gpkg_path(gpkg_path)
    if resolved_path is None:
        return
    gpkg_path = resolved_path

    cache_path = os.path.splitext(gpkg_path)[0] + ".cache.json"
    try:
        gpkg_mtime = os.path.getmtime(gpkg_path)
    except OSError as exc:
        log.error("Cannot stat GPKG at %s: %s", gpkg_path, exc)
        return

    if os.path.exists(cache_path):
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data.get("gpkg_mtime") == gpkg_mtime:
                log.info("Cache hit — loading RCL from JSON cache: %s", cache_path)
                runtime_state.rcl = pd.DataFrame(data["rcl"])
                build_rcl_by_state()
                # Re-apply numeric coercion — JSON stores numbers but coerce
                # to be safe against any string bleed from older caches.
                for col in ("FromAddr_L", "ToAddr_L", "FromAddr_R", "ToAddr_R"):
                    if col in runtime_state.rcl.columns:
                        runtime_state.rcl[col] = pd.to_numeric(
                            runtime_state.rcl[col], errors="coerce"
                        )
                log.info(
                    "Loaded %d RCL records from JSON cache", len(runtime_state.rcl)
                )
                return
            else:
                log.info(
                    "Cache miss — GPKG mtime changed, rebuilding: %s", cache_path
                )
        except Exception as exc:
            log.warning(
                "JSON cache load failed (%s) — falling back to GPKG and rebuilding",
                exc,
            )
    else:
        log.info(
            "Cache miss — no JSON cache found, building for the first time: %s",
            cache_path,
        )

    log.info("Loading RoadCenterLine from %s …", gpkg_path)
    try:
        gdf = gpd.read_file(
            gpkg_path, layer=runtime_state.rcl_layer, engine="pyogrio"
        )
    except Exception as exc:
        log.error("Could not load RCL layer '%s': %s", runtime_state.rcl_layer, exc)
        if runtime_state.element_notifier is not None:
            from i3_fe_core.state.element_state import ElementState
            runtime_state.element_notifier.set_state(
                ElementState.SERVICE_DISRUPTION, "GIS data load failed"
            )
        return

    df = pd.DataFrame(gdf.drop(columns=["geometry"]))

    # Normalise string columns — includes both numpy object and Arrow-backed types.
    _numeric_cols = {"FromAddr_L", "ToAddr_L", "FromAddr_R", "ToAddr_R"}
    for col in df.columns:
        if col in _numeric_cols:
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

    for col in _numeric_cols:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")

    runtime_state.rcl = df.reset_index(drop=True)
    build_rcl_by_state()
    log.info("RoadCenterLine loaded: %d records", len(runtime_state.rcl))

    if runtime_state.element_notifier is not None:
        from i3_fe_core.state.element_state import ElementState
        runtime_state.element_notifier.set_state(ElementState.NORMAL, "GIS data loaded")

    # Atomic write — temp file + os.replace so concurrent workers never
    # observe a half-written cache.
    tmp_cache = cache_path + ".tmp"
    try:
        records = runtime_state.rcl.where(
            runtime_state.rcl.notna(), other=None
        ).to_dict(orient="records")
        with open(tmp_cache, "w", encoding="utf-8") as f:
            json.dump(
                {"gpkg_mtime": gpkg_mtime, "rcl": records},
                f,
                default=lambda o: o.isoformat() if isinstance(o, datetime.datetime) else str(o),
            )
        os.replace(tmp_cache, cache_path)
        log.info("RCL data cached to JSON: %s", cache_path)
    except Exception as exc:
        log.warning("Could not write JSON cache: %s", exc)
        try:
            if os.path.exists(tmp_cache):
                os.remove(tmp_cache)
        except OSError:
            pass
