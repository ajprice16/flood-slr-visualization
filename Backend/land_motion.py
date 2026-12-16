"""Vertical land motion (VLM) added on top of the AR6 *novlm* projections.

The AR6 novlm product leaves out AR6's background VLM term, which bundled
long-term land motion (including glacial isostatic adjustment, GIA) with the
GIA sea-surface trend. This module adds both back, per point:

    water level(t) = AR6_novlm(t)
                   + SSH_gia * (t - BASELINE_YEAR)     # GIA sea-surface change
                   - VLM     * (t - DEM_EPOCH)         # land motion since the DEM

* AR6 projections are relative to the 1995-2014 baseline, so the sea-surface
  term accumulates from its centre, 2005.
* The DEM measured the land surface around 2013 (DiluviumDEM corrects
  Copernicus COP30, whose data were gathered 2011-2015), so land motion
  only matters from then on.
* VLM is positive for uplift; uplift lowers the relative water level.

Sources
-------
GIA (Phase 2a): the Caron et al. (2018) GIA ensemble, a 1-degree grid of
present-day VLM and geoid rates with their standard deviations. The GIA
sea-surface rate is the geoid rate plus a uniform constant that keeps the
ocean-mean GIA relative sea level change at zero (see download_gia.py).

GNSS (Phase 2b, optional): NGL MIDAS station velocities, stored as residuals
against the GIA VLM (download_gnss.py). At each point the residuals are
combined with a Gaussian distance kernel and a zero-mean prior:

    residual = sum(w_i r_i) / (sum(w_i) + 1/PRIOR^2),
    w_i = exp(-(d_i/L)^2) / (sigma_i^2 + FLOOR^2)

so VLM = GIA + residual follows the stations where they are dense and fades
back to GIA away from them. The GIA sea-surface term is kept everywhere:
GNSS measures the land, not the sea surface.

InSAR (Phase 2c, optional): EGMS Ortho vertical velocities, resampled by
build_insar.py to 3" rasters on the DEM tiles (vlm_insar/), each with a 0..1
weight from the local density of radar measurements. Where the weight is
above 0 the land-motion rate is blended towards the radar value:

    VLM = w * VLM_insar + (1 - w) * (GIA + GNSS residual)

The tile renderer applies this per pixel (main.py); point lookups here sample
the raster at the point. Radar rates come mostly from buildings and hard
ground, so soft ground between them can sink faster than shown.

All layers are optional: without GIA no land motion is added; without GNSS
or InSAR the remaining layers are used.
"""

import hashlib
import json
import logging
import os
from typing import Dict, List, Optional

import numpy as np

logger = logging.getLogger(__name__)

BASELINE_YEAR = 2005.0
DEM_EPOCH = 2013.0
EARTH_KM = 6371.0

# Flags reported with a point's breakdown.
LARGE_LAND_MOTION_M = 0.5
# Where today's GNSS uplift partly comes from the elastic response to glaciers
# and ice sheets melting now, which AR6's ice terms also model (lat/lon boxes).
ICE_LOSS_REGIONS = {
    "SE Alaska": (54.0, 62.0, -153.0, -129.0),
    "Greenland": (59.0, 84.0, -75.0, -10.0),
    "Iceland": (63.0, 67.0, -25.0, -13.0),
    "Svalbard": (76.0, 81.0, 10.0, 35.0),
    "Patagonia": (-56.0, -45.0, -77.0, -67.0),
    "Antarctica": (-90.0, -60.0, -180.0, 180.0),
}
_GNSS_K = 64
# EGMS gives no uncertainty in our rasters; a nominal SD for blended points.
INSAR_SD_MM_YR = 1.0

_grid: Optional[Dict[str, np.ndarray]] = None
_meta: Dict = {}
_gia_version = "none"

_gnss: Optional[Dict] = None
_gnss_meta: Dict = {}
_gnss_version = "none"

_insar: Optional[Dict] = None


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def load_gia(path: str) -> bool:
    """Load a grid written by download_gia.py. Returns True on success.
    Loading (or failing to load) the GIA grid also unloads any GNSS layer,
    whose residuals are measured against it."""
    global _grid, _meta, _gia_version
    _grid, _meta, _gia_version = None, {}, "none"
    _unload_gnss()
    if not os.path.exists(path):
        logger.info("No GIA grid at %s; land motion disabled", path)
        print(f"ℹ No GIA grid at {path} — land motion disabled")
        return False
    try:
        with open(path, "rb") as fh:
            doc = json.loads(fh.read())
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
    # Hash the values, not the file, so regenerating identical data keeps the version.
    h = hashlib.md5()
    for key in ("vlm", "vlm_sd", "ssh", "ssh_sd"):
        h.update(np.ascontiguousarray(arrays[key]).tobytes())
    _gia_version = h.hexdigest()[:8]
    print(f"✓ Loaded GIA grid ({_meta.get('model', 'unknown model')}): {n_lat}x{n_lon}, version {_gia_version}")
    return True


def _unload_gnss():
    global _gnss, _gnss_meta, _gnss_version
    _gnss, _gnss_meta, _gnss_version = None, {}, "none"


def _xyz(lats, lons) -> np.ndarray:
    la, lo = np.radians(lats), np.radians(lons)
    return np.stack([np.cos(la) * np.cos(lo), np.cos(la) * np.sin(lo), np.sin(la)], axis=-1) * EARTH_KM


def load_gnss(path: str) -> bool:
    """Load station residuals written by download_gnss.py (needs the GIA grid first)."""
    global _gnss, _gnss_meta, _gnss_version
    _unload_gnss()
    if not os.path.exists(path):
        print(f"ℹ No GNSS layer at {path} — land motion uses the GIA model alone")
        return False
    if _grid is None:
        print("ℹ GNSS layer not loaded: it needs the GIA grid")
        return False
    try:
        from scipy.spatial import cKDTree
        with open(path, "rb") as fh:
            raw = fh.read()
        doc = json.loads(raw)
        st = doc["stations"]
        lat = np.asarray(st["lat"], dtype=np.float64)
        lon = np.asarray(st["lon"], dtype=np.float64)
        res = np.asarray(st["residual"], dtype=np.float64)
        sig = np.asarray(st["sigma"], dtype=np.float64)
        if not (len(lat) == len(lon) == len(res) == len(sig)) or len(lat) == 0:
            raise ValueError("station arrays are empty or of different lengths")
        if not (np.isfinite(lat).all() and np.isfinite(lon).all() and np.isfinite(res).all()
                and np.isfinite(sig).all()):
            raise ValueError("non-finite station values")
        kernel = doc["kernel"]
        length = float(kernel["length_km"])
        prior = float(kernel["prior_sd_mm_yr"])
        floor = float(kernel["sigma_floor_mm_yr"])
        if length <= 0 or prior <= 0 or floor < 0:
            raise ValueError("bad kernel settings")
        q = doc.get("earthquake_stations") or {"lat": [], "lon": []}
        qlat = np.asarray(q["lat"], dtype=np.float64)
        qlon = np.asarray(q["lon"], dtype=np.float64)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        logger.error("Could not load GNSS layer %s: %s", path, exc)
        print(f"✗ Could not load GNSS layer {path}: {exc} — land motion uses the GIA model alone")
        return False
    gia_basis = (doc.get("source") or {}).get("gia_version")
    if gia_basis and gia_basis != _gia_version:
        print(f"⚠ GNSS residuals were built against GIA {gia_basis}, loaded GIA is {_gia_version}; rebuild them")
    _gnss = {
        "tree": cKDTree(_xyz(lat, lon)),
        "res": res,
        "inv_var": 1.0 / (sig ** 2 + floor ** 2),
        "length": length,
        "prior_w": 1.0 / prior ** 2,
        "quake_tree": cKDTree(_xyz(qlat, qlon)) if len(qlat) else None,
    }
    _gnss_meta = dict(doc.get("source") or {})
    _gnss_meta["kernel"] = kernel
    _gnss_version = hashlib.md5(raw).hexdigest()[:8]
    print(f"✓ Loaded GNSS layer: {len(res)} stations, kernel {length:g} km, version {_gnss_version}")
    return True


def load_insar(directory: str) -> bool:
    """Index the per-DEM-tile rasters written by build_insar.py."""
    global _insar
    _insar = None
    manifest = os.path.join(directory, "manifest.json")
    if not os.path.exists(manifest):
        print(f"ℹ No InSAR layer at {directory} — land motion uses GNSS + GIA")
        return False
    try:
        with open(manifest) as fh:
            doc = json.load(fh)
        files = {}
        for entry in doc.get("dem_tiles", []):
            cell = dem_cell(entry["dem"])
            path = os.path.join(directory, entry["file"])
            if cell and os.path.exists(path):
                files[cell] = path
        if not files:
            raise ValueError("manifest lists no rasters that exist")
        version_tag = str(doc["version"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"✗ Could not load InSAR layer {directory}: {exc} — land motion uses GNSS + GIA")
        return False
    _insar = {"files": files, "version": version_tag,
              "meta": {k: doc.get(k) for k in ("source", "release", "settings", "built_utc", "egms_tiles")}}
    print(f"✓ Loaded InSAR layer ({doc.get('source')} {doc.get('release')}): {len(files)} DEM tiles, version {version_tag}")
    return True


def dem_cell(name: str):
    """(lat, lon) of a DiluviumDEM tile name or path, e.g. DiluviumDEM_N52_00_E004_00.tif -> (52, 4)."""
    import re
    m = re.search(r"DiluviumDEM_([NS])(\d+)_\d+_([EW])(\d+)_\d+\.tif$", os.path.basename(name))
    if not m:
        return None
    return (int(m.group(2)) * (1 if m.group(1) == "N" else -1),
            int(m.group(4)) * (1 if m.group(3) == "E" else -1))


def insar_loaded() -> bool:
    return _insar is not None and _grid is not None


def insar_files_for(dem_paths) -> List[str]:
    """InSAR rasters for the given DEM tile paths (only those that have one)."""
    if not insar_loaded():
        return []
    out = []
    for p in dem_paths:
        cell = dem_cell(p)
        if cell in _insar["files"]:
            out.append(_insar["files"][cell])
    return out


def insar_sample(lat: float, lon: float):
    """(vlm mm/yr, weight) of the InSAR raster at a point, or None."""
    if not insar_loaded():
        return None
    import math
    path = _insar["files"].get((int(math.floor(lat)), int(math.floor(lon))))
    if path is None:
        return None
    import rasterio
    with rasterio.open(path) as src:
        v, w = next(src.sample([(lon, lat)], indexes=[1, 2]))
    if not (np.isfinite(v) and np.isfinite(w)) or w <= 0:
        return None
    return float(v), float(w)


def is_loaded() -> bool:
    return _grid is not None


def gnss_loaded() -> bool:
    return _gnss is not None


def gia_version() -> str:
    return _gia_version


def version() -> str:
    """Short tag for the loaded land-motion data ("none" when not loaded); part of tile cache keys."""
    if _grid is None:
        return "none"
    tag = _gia_version if _gnss is None else f"{_gia_version}-g{_gnss_version}"
    return tag if _insar is None else f"{tag}-i{_insar['version']}"


def get_info() -> Dict:
    loaded = is_loaded()
    info = {
        "loaded": loaded,
        "source": source_label() if loaded else None,
        "gia_model": _meta.get("model") if loaded else None,
        "citation": _meta.get("citation") if loaded else None,
        "ssh_constant_mm_yr": _meta.get("ssh_constant_mm_yr") if loaded else None,
        "baseline_year": BASELINE_YEAR,
        "dem_epoch": DEM_EPOCH,
        "version": version(),
        "gnss": None,
        "insar": None,
    }
    if insar_loaded():
        info["insar"] = {**_insar["meta"], "dem_tiles": len(_insar["files"]), "version": _insar["version"]}
    if _gnss is not None:
        info["gnss"] = {
            "dataset": _gnss_meta.get("dataset"),
            "snapshot_utc": _gnss_meta.get("snapshot_utc"),
            "md5": _gnss_meta.get("md5"),
            "stations": int(len(_gnss["res"])),
            "counts": _gnss_meta.get("counts"),
            "kernel": _gnss_meta.get("kernel"),
            "citation": _gnss_meta.get("citation"),
        }
    return info


def source_label() -> str:
    label = "GNSS + GIA" if _gnss is not None else "GIA model"
    return f"InSAR (EGMS) + {label}" if insar_loaded() else label


# ---------------------------------------------------------------------------
# Rates
# ---------------------------------------------------------------------------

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


def gia_rates(lats, lons) -> Optional[Dict[str, np.ndarray]]:
    """GIA model rates in mm/yr: vlm (uplift +), ssh, and their SDs."""
    if _grid is None:
        return None
    lats = np.asarray(lats, dtype=np.float64)
    lons = np.asarray(lons, dtype=np.float64)
    return {key: _bilinear(_grid[key], lats, lons) for key in ("vlm", "vlm_sd", "ssh", "ssh_sd")}


def _gnss_field(lats: np.ndarray, lons: np.ndarray) -> Dict[str, np.ndarray]:
    """Kernel-weighted GNSS residual (mm/yr), its SD, the GNSS weight (0 = prior/GIA
    only, 1 = all stations) and the distance to the nearest station (km)."""
    g = _gnss
    shape = np.shape(lats)
    pts = _xyz(np.ravel(lats), np.ravel(lons))
    k = min(_GNSS_K, len(g["res"]))
    d, idx = g["tree"].query(pts, k=k, distance_upper_bound=3.0 * g["length"])
    d = d.reshape(len(pts), k)
    idx = idx.reshape(len(pts), k)
    valid = np.isfinite(d)
    safe = np.where(valid, idx, 0)
    w = np.where(valid, np.exp(-(np.where(valid, d, 0.0) / g["length"]) ** 2) * g["inv_var"][safe], 0.0)
    den = w.sum(axis=1)
    total = den + g["prior_w"]
    res = (w * g["res"][safe]).sum(axis=1) / total
    nearest, _ = g["tree"].query(pts, k=1)
    return {
        "residual": res.reshape(shape),
        "residual_sd": np.sqrt(1.0 / total).reshape(shape),
        "gnss_weight": (den / total).reshape(shape),
        "nearest_km": np.asarray(nearest).reshape(shape),
    }


def rates(lats, lons) -> Optional[Dict[str, np.ndarray]]:
    """Land-motion rates in mm/yr at the given points: vlm (uplift +) and its SD from
    GNSS + GIA (or GIA alone), the GIA sea-surface rate and its SD, and gnss_weight."""
    r = gia_rates(lats, lons)
    if r is None:
        return None
    out = dict(r)
    out["gnss_weight"] = np.zeros_like(r["vlm"])
    if _gnss is not None:
        f = _gnss_field(np.asarray(lats, dtype=np.float64), np.asarray(lons, dtype=np.float64))
        prior_frac = 1.0 - f["gnss_weight"]
        out["vlm"] = r["vlm"] + f["residual"]
        # Near stations the GNSS residual absorbs the GIA error; far away the
        # uncertainty is the GIA spread plus the prior for unobserved motion.
        out["vlm_sd"] = np.sqrt(f["residual_sd"] ** 2 + (prior_frac * r["vlm_sd"]) ** 2)
        out["gnss_weight"] = f["gnss_weight"]
        out["nearest_station_km"] = f["nearest_km"]
    return out


def water_level_term(lats, lons, year: float) -> Optional[np.ndarray]:
    """Metres to add to the AR6 novlm water level at ``year`` (same shape as lats)."""
    r = rates(lats, lons)
    if r is None:
        return None
    return (r["ssh"] * (year - BASELINE_YEAR) - r["vlm"] * (year - DEM_EPOCH)) / 1000.0


def ice_loss_region(lat: float, lon: float) -> Optional[str]:
    for name, (s, n, w, e) in ICE_LOSS_REGIONS.items():
        if s <= lat <= n and w <= lon <= e:
            return name
    return None


def flags_at(lat: float, lon: float, total_m: float, gnss_weight: float) -> List[str]:
    """Caveats for one point: large straight-line land motion, GNSS uplift near melting
    ice, and GNSS stations left out because of large earthquakes."""
    flags = []
    if abs(total_m) > LARGE_LAND_MOTION_M:
        flags.append("large_land_motion")
    if gnss_weight >= 0.5 and ice_loss_region(lat, lon):
        flags.append("near_ice_loss")
    if _gnss is not None and _gnss["quake_tree"] is not None and gnss_weight < 0.5:
        d, _ = _gnss["quake_tree"].query(_xyz(np.array([lat]), np.array([lon])), k=1)
        if float(np.ravel(d)[0]) <= _gnss["length"]:
            flags.append("earthquake_zone")
    return flags


def breakdown(lat: float, lon: float, year: float) -> Optional[Dict]:
    """Per-term values at one point for API responses (metres and mm/yr)."""
    r = rates(np.array([lat]), np.array([lon]))
    if r is None:
        return None
    vlm, vlm_sd, ssh, ssh_sd = (float(r[k][0]) for k in ("vlm", "vlm_sd", "ssh", "ssh_sd"))
    weight = float(r["gnss_weight"][0])
    insar = insar_sample(lat, lon)
    insar_w = 0.0
    if insar is not None:
        v_insar, insar_w = insar
        vlm = insar_w * v_insar + (1.0 - insar_w) * vlm
        vlm_sd = insar_w * INSAR_SD_MM_YR + (1.0 - insar_w) * vlm_sd
    ssh_term = ssh * (year - BASELINE_YEAR) / 1000.0
    vlm_term = -vlm * (year - DEM_EPOCH) / 1000.0
    total = ssh_term + vlm_term
    out = {
        "gia_sea_surface_m": round(ssh_term, 4),
        "land_motion_m": round(vlm_term, 4),
        "total_m": round(total, 4),
        "vlm_rate_mm_yr": round(vlm, 3),
        "vlm_rate_sd_mm_yr": round(vlm_sd, 3),
        "gia_sea_surface_rate_mm_yr": round(ssh, 3),
        "gia_sea_surface_rate_sd_mm_yr": round(ssh_sd, 3),
        "vlm_source": ("InSAR (EGMS)" if insar_w >= 0.5
                       else "GNSS + GIA" if weight >= 0.5 else "GIA model"),
        "gnss_weight": round(weight, 3),
        "insar_weight": round(insar_w, 3),
        "flags": flags_at(lat, lon, total, weight),
    }
    if "nearest_station_km" in r:
        out["nearest_station_km"] = round(float(r["nearest_station_km"][0]), 1)
    return out
