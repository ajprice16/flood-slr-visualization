#!/usr/bin/env python3
"""Turn EGMS Ortho vertical tiles into per-DEM-tile land-motion rasters (Phase 2c).

Input: the zips from download_egms.py (Backend/egms/). Each holds the 100 m
vertical velocity of one 100 km EPSG:3035 tile, either as a GeoTIFF or as the
CSV point file (columns easting, northing, mean_velocity, ...).

Output: Backend/vlm_insar/EGMS_VLM_<Nyy_00_Exxx_00>.tif, one per DiluviumDEM
tile with EGMS data, on the DEM tile's exact 1-degree footprint at 3 arc-
seconds (1200 x 1200, an exact 3x step of the DEM's 1"), two float32 bands:

  1. vlm     vertical land motion, mm/yr, uplift positive (EGMS sign)
  2. weight  0..1, how much to trust it over the GNSS + GIA field

Radar only measures where it sees stable reflectors (buildings, rock, bare
ground), so the 100 m grid has holes in fields, wetlands and water. The holes
are filled with a normalised Gaussian average (FILL_SIGMA_M), and the weight
is the local fraction of cells with data, scaled so that FULL_DENSITY or more
counts fully. Far from any data the weight is 0 and the map keeps GNSS + GIA.
Each DEM tile is computed with a BUFFER_DEG margin so the fill is seamless
across tile edges.

A manifest (vlm_insar/manifest.json) records the EGMS release, the zips'
md5s, these settings and a version hash that goes into tile cache keys.

Usage:
    python3 Backend/build_insar.py [--egms Backend/egms] [--out Backend/vlm_insar]
CSV zips need pandas (pip install pandas).
"""

import argparse
import datetime as _dt
import hashlib
import io
import json
import math
import os
import re
import sys
import zipfile
from collections import OrderedDict
from typing import Dict, Optional, Tuple

import numpy as np

CELL_M = 100.0                 # EGMS Ortho grid
TILE_M = 100000.0              # EGMS tile size
OUT_PX = 1200                  # 3" over 1 degree
BUFFER_DEG = 0.05
FILL_SIGMA_M = 400.0
FULL_DENSITY = 0.25
MIN_DENSITY = 0.02
MAX_ABS_RATE = 100.0           # mm/yr; beyond this is mining or processing artefacts

TILE_RE = re.compile(r"EGMS_L3_E(\d+)N(\d+)_100km_U_(\d{4}_\d{4})_(\d+)\.zip$")


def read_egms_zip(path: str) -> np.ndarray:
    """Mean vertical velocity (mm/yr) on the tile's 1000 x 1000 grid, row 0 = north.
    NaN where EGMS has no measurement."""
    m = TILE_RE.search(os.path.basename(path))
    if not m:
        raise ValueError(f"not an EGMS L3 U tile name: {path}")
    x0, y0 = int(m.group(1)) * TILE_M, int(m.group(2)) * TILE_M
    n = int(TILE_M / CELL_M)
    grid = np.full((n, n), np.nan, dtype=np.float32)
    with zipfile.ZipFile(path) as zf:
        names = zf.namelist()
        tifs = [x for x in names if x.lower().endswith((".tif", ".tiff"))]
        if tifs:
            import rasterio
            from rasterio.warp import Resampling, reproject
            with rasterio.open(f"/vsizip/{path}/{tifs[0]}") as src:
                data = src.read(1, masked=True).astype(np.float32).filled(np.nan)
                dst_t = _tile_transform(x0, y0, n)
                reproject(data, grid, src_transform=src.transform, src_crs=src.crs, src_nodata=np.nan,
                          dst_transform=dst_t, dst_crs="EPSG:3035", dst_nodata=np.nan,
                          resampling=Resampling.nearest)
            return grid
        csvs = [x for x in names if x.lower().endswith(".csv")]
        if not csvs:
            raise ValueError(f"{path}: no GeoTIFF or CSV inside")
        import pandas as pd
        with zf.open(csvs[0]) as fh:
            df = pd.read_csv(io.TextIOWrapper(fh), usecols=["easting", "northing", "mean_velocity"])
    col = np.floor((df["easting"].to_numpy() - x0) / CELL_M).astype(int)
    row = np.floor((y0 + TILE_M - df["northing"].to_numpy()) / CELL_M).astype(int)
    ok = (col >= 0) & (col < n) & (row >= 0) & (row < n)
    grid[row[ok], col[ok]] = df["mean_velocity"].to_numpy()[ok].astype(np.float32)
    return grid


def _tile_transform(x0: float, y0: float, n: int):
    from affine import Affine
    return Affine(CELL_M, 0.0, x0, 0.0, -CELL_M, y0 + TILE_M)


def dem_tile_bounds(name: str) -> Optional[Tuple[int, int]]:
    m = re.match(r"DiluviumDEM_([NS])(\d+)_\d+_([EW])(\d+)_\d+\.tif$", name)
    if not m:
        return None
    lat = int(m.group(2)) * (1 if m.group(1) == "N" else -1)
    lon = int(m.group(4)) * (1 if m.group(3) == "E" else -1)
    return lat, lon


def out_name(dem_name: str) -> str:
    return "EGMS_VLM_" + dem_name[len("DiluviumDEM_"):]


def fill_and_weight(v: np.ndarray, lat_centre: float, px_deg: float) -> Tuple[np.ndarray, np.ndarray]:
    """Normalised Gaussian fill of NaN holes; weight = local data density / FULL_DENSITY."""
    from scipy.ndimage import gaussian_filter
    m = np.isfinite(v).astype(np.float32)
    vz = np.where(m > 0, v, 0.0).astype(np.float32)
    dy = px_deg * 111320.0
    dx = dy * max(math.cos(math.radians(lat_centre)), 0.05)
    sigma = (FILL_SIGMA_M / dy, FILL_SIGMA_M / dx)
    num = gaussian_filter(vz, sigma, mode="nearest")
    den = gaussian_filter(m, sigma, mode="nearest")
    with np.errstate(invalid="ignore", divide="ignore"):
        filled = np.where(den >= MIN_DENSITY, num / den, np.nan)
    weight = np.clip(den / FULL_DENSITY, 0.0, 1.0)
    weight[den < MIN_DENSITY] = 0.0
    return filled.astype(np.float32), weight.astype(np.float32)


class _TileCache:
    def __init__(self, paths: Dict[Tuple[int, int], str], size: int = 48):
        self.paths, self.size, self.cache = paths, size, OrderedDict()

    def get(self, key):
        if key in self.cache:
            self.cache.move_to_end(key)
            return self.cache[key]
        arr = read_egms_zip(self.paths[key])
        self.cache[key] = arr
        if len(self.cache) > self.size:
            self.cache.popitem(last=False)
        return arr


def build_dem_tile(lat: int, lon: int, tiles: _TileCache) -> Optional[Tuple[np.ndarray, np.ndarray]]:
    """Warp every EGMS tile touching the buffered 1-degree cell onto its 3" grid."""
    from rasterio.crs import CRS
    from rasterio.transform import from_bounds
    from rasterio.warp import Resampling, reproject, transform
    px = 1.0 / OUT_PX
    pad = int(round(BUFFER_DEG / px))
    n = OUT_PX + 2 * pad
    west, north = lon - pad * px, lat + 1 + pad * px
    dst_t = from_bounds(west, north - n * px, west + n * px, north, n, n)
    s = np.linspace(0.0, 1.0, 7)
    gx, gy = np.meshgrid(west + s * n * px, north - s * n * px)
    x, y = transform(CRS.from_epsg(4326), CRS.from_epsg(3035), gx.ravel().tolist(), gy.ravel().tolist())
    keys = {(int(a // TILE_M), int(b // TILE_M)) for a, b in zip(x, y)}
    keys = [k for k in keys if k in tiles.paths]
    if not keys:
        return None
    mosaic = np.full((n, n), np.nan, dtype=np.float32)
    for e, nn in keys:
        part = np.full((n, n), np.nan, dtype=np.float32)
        reproject(tiles.get((e, nn)), part, src_transform=_tile_transform(e * TILE_M, nn * TILE_M, int(TILE_M / CELL_M)),
                  src_crs="EPSG:3035", src_nodata=np.nan, dst_transform=dst_t, dst_crs="EPSG:4326",
                  dst_nodata=np.nan, resampling=Resampling.nearest)
        take = np.isfinite(part) & ~np.isfinite(mosaic)
        mosaic[take] = part[take]
    mosaic[np.abs(mosaic) > MAX_ABS_RATE] = np.nan
    if not np.isfinite(mosaic[pad:-pad, pad:-pad]).any():
        return None
    filled, weight = fill_and_weight(mosaic, lat + 0.5, px)
    return filled[pad:-pad, pad:-pad], weight[pad:-pad, pad:-pad]


def write_tile(path: str, lat: int, lon: int, vlm: np.ndarray, weight: np.ndarray, tags: Dict):
    import rasterio
    from rasterio.transform import from_bounds
    profile = dict(driver="GTiff", width=OUT_PX, height=OUT_PX, count=2, dtype="float32", crs="EPSG:4326",
                   transform=from_bounds(lon, lat, lon + 1, lat + 1, OUT_PX, OUT_PX), nodata=np.nan,
                   compress="deflate", predictor=3, tiled=True, blockxsize=256, blockysize=256)
    with rasterio.open(path + ".tmp", "w", **profile) as dst:
        dst.write(vlm, 1)
        dst.write(weight, 2)
        dst.set_band_description(1, "vlm_mm_per_yr")
        dst.set_band_description(2, "weight")
        dst.update_tags(**tags)
    os.replace(path + ".tmp", path)


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    p = argparse.ArgumentParser(description="Build per-DEM-tile EGMS land-motion rasters")
    p.add_argument("--egms", default=os.path.join(here, "egms"))
    p.add_argument("--out", default=os.path.join(here, "vlm_insar"))
    p.add_argument("--dem", default=os.path.join(here, "dem"))
    args = p.parse_args()

    zips = {}
    releases = set()
    for name in sorted(os.listdir(args.egms)):
        m = TILE_RE.search(name)
        if m:
            key = (int(m.group(1)), int(m.group(2)))
            # keep the highest version of each tile
            if key not in zips or name > os.path.basename(zips[key]):
                zips[key] = os.path.join(args.egms, name)
            releases.add(m.group(3))
    if not zips:
        print(f"✗ No EGMS_L3_*_U_*.zip files in {args.egms}; run download_egms.py first")
        sys.exit(1)
    if len(releases) > 1:
        print(f"✗ Mixed EGMS releases in {args.egms}: {sorted(releases)}")
        sys.exit(1)
    os.makedirs(args.out, exist_ok=True)
    h = hashlib.md5()
    for key in sorted(zips):
        h.update(os.path.basename(zips[key]).encode())
        h.update(str(os.path.getsize(zips[key])).encode())
    settings = {"out_px_per_degree": OUT_PX, "fill_sigma_m": FILL_SIGMA_M, "full_density": FULL_DENSITY,
                "min_density": MIN_DENSITY, "buffer_deg": BUFFER_DEG, "max_abs_rate_mm_yr": MAX_ABS_RATE}
    h.update(json.dumps(settings, sort_keys=True).encode())
    version = h.hexdigest()[:8]
    tags = {"source": "EGMS Ortho vertical", "release": releases.pop(), "version": version}

    cache = _TileCache(zips)
    dem_names = [n for n in sorted(os.listdir(args.dem)) if dem_tile_bounds(n)]
    written = []
    for i, name in enumerate(dem_names, 1):
        lat, lon = dem_tile_bounds(name)
        if not (25 <= lat <= 72 and -35 <= lon <= 46):
            continue
        result = build_dem_tile(lat, lon, cache)
        if result is not None:
            vlm, weight = result
            write_tile(os.path.join(args.out, out_name(name)), lat, lon, vlm, weight, tags)
            written.append({"dem": name, "file": out_name(name),
                            "covered": round(float((weight > 0).mean()), 4),
                            "median_vlm": round(float(np.nanmedian(np.where(weight >= 0.5, vlm, np.nan))), 3)
                            if (weight >= 0.5).any() else None})
        if i % 200 == 0:
            print(f"  {i}/{len(dem_names)} DEM tiles checked, {len(written)} written", flush=True)
    manifest = {"version": version, **tags, "settings": settings,
                "egms_tiles": len(zips), "dem_tiles": written,
                "built_utc": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    with open(os.path.join(args.out, "manifest.json"), "w") as f:
        json.dump(manifest, f, indent=1)
    print(f"✓ {len(written)} DEM tiles with EGMS land motion in {args.out} (version {version})")


if __name__ == "__main__":
    main()
