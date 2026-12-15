"""Vertical land motion (VLM) added on top of the AR6 *novlm* projections.

The AR6 novlm product leaves out AR6's background VLM term, which bundled
long-term land motion (including glacial isostatic adjustment, GIA) with the
GIA sea-surface trend. This module adds both back from a GIA model, per point:

    water level(t) = AR6_novlm(t)
                   + SSH_gia * (t - BASELINE_YEAR)     # GIA sea-surface change
                   - VLM     * (t - DEM_EPOCH)         # land motion since the DEM

* AR6 projections are relative to the 1995-2014 baseline, so the sea-surface
  term accumulates from its centre, 2005.
* The DEM measured the land surface around 2013 (DiluviumDEM corrects
  Copernicus COP30, whose data were gathered 2011-2015), so land motion
  only matters from then on.
* VLM is positive for uplift; uplift lowers the relative water level.

Phase 2a source: the Caron et al. (2018) GIA ensemble, a 1-degree grid of
present-day VLM and geoid rates with their standard deviations. The GIA
sea-surface rate is the geoid rate plus a uniform constant that keeps the
ocean-mean GIA relative sea level change at zero (no water added); the
constant is fixed in download_gia.py and recorded in the grid's source block.

The grid is optional: without it, ``is_loaded()`` is False and callers add
no land motion.
"""

import hashlib
import json
import logging
import os
from typing import Dict, Optional

import numpy as np

logger = logging.getLogger(__name__)

BASELINE_YEAR = 2005.0
DEM_EPOCH = 2013.0

_grid: Optional[Dict[str, np.ndarray]] = None
_meta: Dict = {}
_version = "none"


def load_gia(path: str) -> bool:
    """Load a grid written by download_gia.py. Returns True on success."""
    global _grid, _meta, _version
    _grid, _meta, _version = None, {}, "none"
    if not os.path.exists(path):
        logger.info("No GIA grid at %s; land motion disabled", path)
        print(f"ℹ No GIA grid at {path} — land motion disabled")
        return False
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
        doc = json.loads(raw)
        n_lat, n_lon = int(doc["n_lat"]), int(doc["n_lon"])
        arrays = {}
        for key in ("vlm", "vlm_sd", "ssh", "ssh_sd"):
            arr = np.asarray(doc[key], dtype=np.float64)
            if arr.shape != (n_lat, n_lon) or not np.isfinite(arr).all():
                raise ValueError(f"{key}: bad shape {arr.shape} or non-finite values")
            arrays[key] = arr
        arrays["lat_start"] = float(doc["lat_start"])
        arrays["lat_step"] = float(doc["lat_step"])
        arrays["lon_start"] = float(doc["lon_start"])
        arrays["lon_step"] = float(doc["lon_step"])
        if arrays["lat_step"] >= 0 or arrays["lon_step"] <= 0:
            raise ValueError("expected lat_step < 0 (north to south) and lon_step > 0")
        if abs(n_lon * arrays["lon_step"] - 360.0) > 1e-6:
            raise ValueError("grid must span 360 degrees of longitude")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        logger.error("Could not load GIA grid %s: %s", path, exc)
        print(f"✗ Could not load GIA grid {path}: {exc} — land motion disabled")
        return False
    _grid = arrays
    _meta = dict(doc.get("source") or {})
    _version = hashlib.md5(raw).hexdigest()[:8]
    print(f"✓ Loaded GIA grid ({_meta.get('model', 'unknown model')}): {n_lat}x{n_lon}, version {_version}")
    return True


def is_loaded() -> bool:
    return _grid is not None


def version() -> str:
    """Short content hash of the loaded grid ("none" when not loaded); part of tile cache keys."""
    return _version


def get_info() -> Dict:
    return {
        "loaded": is_loaded(),
        "source": _meta.get("model") if is_loaded() else None,
        "citation": _meta.get("citation") if is_loaded() else None,
        "ssh_constant_mm_yr": _meta.get("ssh_constant_mm_yr") if is_loaded() else None,
        "baseline_year": BASELINE_YEAR,
        "dem_epoch": DEM_EPOCH,
        "version": _version,
    }


def _bilinear(field: np.ndarray, lats: np.ndarray, lons: np.ndarray) -> np.ndarray:
    g = _grid
    n_lat, n_lon = field.shape
    fy = np.clip((lats - g["lat_start"]) / g["lat_step"], 0.0, n_lat - 1.0)
    fx = np.mod(lons - g["lon_start"], 360.0) / g["lon_step"]
    y0 = np.minimum(np.floor(fy).astype(int), n_lat - 2)
    x0 = np.floor(fx).astype(int) % n_lon
    x1 = (x0 + 1) % n_lon
    ty = fy - y0
    tx = fx - np.floor(fx)
    return ((field[y0, x0] * (1 - tx) + field[y0, x1] * tx) * (1 - ty)
            + (field[y0 + 1, x0] * (1 - tx) + field[y0 + 1, x1] * tx) * ty)


def rates(lats, lons) -> Optional[Dict[str, np.ndarray]]:
    """GIA rates in mm/yr at the given points: vlm (uplift +), ssh, and their SDs."""
    if _grid is None:
        return None
    lats = np.asarray(lats, dtype=np.float64)
    lons = np.asarray(lons, dtype=np.float64)
    return {key: _bilinear(_grid[key], lats, lons) for key in ("vlm", "vlm_sd", "ssh", "ssh_sd")}


def water_level_term(lats, lons, year: float) -> Optional[np.ndarray]:
    """Metres to add to the AR6 novlm water level at ``year`` (same shape as lats)."""
    r = rates(lats, lons)
    if r is None:
        return None
    return (r["ssh"] * (year - BASELINE_YEAR) - r["vlm"] * (year - DEM_EPOCH)) / 1000.0


def breakdown(lat: float, lon: float, year: float) -> Optional[Dict]:
    """Per-term values at one point for API responses (metres and mm/yr)."""
    r = rates(np.array([lat]), np.array([lon]))
    if r is None:
        return None
    vlm, vlm_sd, ssh, ssh_sd = (float(r[k][0]) for k in ("vlm", "vlm_sd", "ssh", "ssh_sd"))
    ssh_term = ssh * (year - BASELINE_YEAR) / 1000.0
    vlm_term = -vlm * (year - DEM_EPOCH) / 1000.0
    return {
        "gia_sea_surface_m": round(ssh_term, 4),
        "land_motion_m": round(vlm_term, 4),
        "total_m": round(ssh_term + vlm_term, 4),
        "vlm_rate_mm_yr": round(vlm, 3),
        "vlm_rate_sd_mm_yr": round(vlm_sd, 3),
        "gia_sea_surface_rate_mm_yr": round(ssh, 3),
        "gia_sea_surface_rate_sd_mm_yr": round(ssh_sd, 3),
    }
