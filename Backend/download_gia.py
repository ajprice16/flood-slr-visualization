#!/usr/bin/env python3
"""Download the Caron et al. (2018) GIA ensemble and convert it to compact JSON.

Source
------
JPL VESL, "GIA_maps_Caron_et_al_2018": a 1-degree grid (nodes at integer
colatitude 0-179 and longitude 0-359) of present-day GIA rates, each as the
expectation and standard deviation of a Bayesian ensemble of GIA models:
vertical land motion (VLM, uplift positive), geoid rate, and gravity rate, in
mm/yr. Citation: Caron, L., Ivins, E. R., Larour, E., Adhikari, S., Nilsson, J.,
& Blewitt, G. (2018). GIA model statistics for GRACE hydrology, cryosphere,
and ocean science. Geophysical Research Letters, 45, 2203-2212.
https://doi.org/10.1002/2017GL076644

GIA sea-surface rate
--------------------
The GIA change of the sea surface is the geoid rate plus a uniform constant
set by mass conservation: GIA adds no water, so the ocean-mean GIA relative
sea-level rate, mean(SSH - VLM), is zero. That gives

    SSH_CONSTANT_MM_YR = ocean mean of (VLM - geoid rate)

area-weighted over the AR6 1-degree grid points that carry an
ocean-dynamics value (AR6's own ocean mask). It was computed once with
scripts/derive_gia_ocean_constant.py and is pinned below, so this
downloader does not need the 8.7 GB AR6 archive.

The file is pinned by md5; a different file stops the script with an error.

Usage:
    python download_gia.py [--out data/gia_caron2018.json] [--cache-dir DIR]
"""

import argparse
import datetime as _dt
import hashlib
import json
import os
import sys
import tempfile
from typing import Dict

import numpy as np

SOURCE_URL = "https://vesl.jpl.nasa.gov/solid-earth/gia/downloads/GIA_maps_Caron_et_al_2018"
FILE_NAME = "GIA_maps_Caron_et_al_2018"
EXPECTED_MD5 = "af3c3f84c30253acad3c48cf1749d6af"
MODEL = "Caron et al. (2018) GIA ensemble"
CITATION = ("Caron, L., Ivins, E. R., Larour, E., Adhikari, S., Nilsson, J., & Blewitt, G. (2018). "
            "GIA model statistics for GRACE hydrology, cryosphere, and ocean science. "
            "Geophysical Research Letters, 45, 2203-2212. https://doi.org/10.1002/2017GL076644")

# Ocean mean of (VLM - geoid rate), mm/yr; see the module docstring.
SSH_CONSTANT_MM_YR = -0.0724  # from scripts/derive_gia_ocean_constant.py (51,152 ocean nodes)

N_LAT, N_LON = 180, 360
DECIMALS = 4


class DownloadError(RuntimeError):
    """Raised when the pinned file cannot be obtained or verified."""


def _md5_of(path: str) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def download(cache_dir: str) -> str:
    """Download (or reuse) the pinned file in cache_dir and verify its md5."""
    dest = os.path.join(cache_dir, FILE_NAME)
    if not os.path.exists(dest):
        try:
            import requests
        except ImportError:
            raise DownloadError("Install requests: pip install requests")
        print(f"  Downloading {SOURCE_URL} ...")
        tmp = dest + ".part"
        with requests.get(SOURCE_URL, stream=True, timeout=120) as r:
            r.raise_for_status()
            with open(tmp, "wb") as f:
                for block in r.iter_content(chunk_size=1 << 20):
                    if block:
                        f.write(block)
        os.replace(tmp, dest)
    else:
        print(f"  ✓ Using cached {dest}")
    actual = _md5_of(dest)
    if actual != EXPECTED_MD5:
        raise DownloadError(f"{dest} has md5 {actual}, expected {EXPECTED_MD5}. "
                            "Review the new file before updating EXPECTED_MD5.")
    print("  ✓ md5 matches")
    return dest


def parse_caron(path: str) -> Dict[str, np.ndarray]:
    """Read the ASCII grid into (N_LAT, N_LON) arrays, row 0 = 90N, column 0 = 0E."""
    data = np.loadtxt(path, comments="%")
    if data.shape != (N_LAT * N_LON, 8):
        raise DownloadError(f"expected {N_LAT * N_LON} rows of 8 columns, got {data.shape}")
    colat = np.rint(data[:, 0]).astype(int)
    lon = np.rint(data[:, 1]).astype(int)
    if colat.min() != 0 or colat.max() != N_LAT - 1 or lon.min() != 0 or lon.max() != N_LON - 1:
        raise DownloadError("coordinates are not the expected 1-degree node grid")
    if len(set(zip(colat.tolist(), lon.tolist()))) != N_LAT * N_LON:
        raise DownloadError("duplicate grid nodes")
    out = {}
    for key, col in (("vlm", 2), ("vlm_sd", 3), ("geoid", 4), ("geoid_sd", 5)):
        grid = np.full((N_LAT, N_LON), np.nan)
        grid[colat, lon] = data[:, col]
        if not np.isfinite(grid).all():
            raise DownloadError(f"{key}: non-finite values")
        out[key] = grid
    return out


def pack_grid(parsed: Dict[str, np.ndarray], ssh_constant: float, md5: str) -> Dict:
    def r(a):
        return np.round(a, DECIMALS).tolist()
    return {
        "source": {
            "model": MODEL,
            "citation": CITATION,
            "url": SOURCE_URL,
            "md5": md5,
            "units": "mm/yr",
            "vlm_sign": "uplift positive",
            "ssh_definition": "geoid rate + ssh_constant_mm_yr (ocean-mean GIA relative sea level rate = 0)",
            "ssh_constant_mm_yr": ssh_constant,
            "grid": "nodes at integer degrees; rows 90N..89S, columns 0E..359E",
            "generated_utc": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
        "lat_start": 90.0, "lat_step": -1.0, "n_lat": N_LAT,
        "lon_start": 0.0, "lon_step": 1.0, "n_lon": N_LON,
        "vlm": r(parsed["vlm"]),
        "vlm_sd": r(parsed["vlm_sd"]),
        "ssh": r(parsed["geoid"] + ssh_constant),
        # A uniform constant adds no spread, so the SSH SD is the geoid-rate SD.
        "ssh_sd": r(parsed["geoid_sd"]),
    }


def main():
    parser = argparse.ArgumentParser(description="Download the Caron et al. (2018) GIA grid")
    parser.add_argument("--out", default=os.path.join(os.path.dirname(__file__), "data", "gia_caron2018.json"))
    parser.add_argument("--cache-dir", default=None)
    args = parser.parse_args()
    cache_dir = args.cache_dir or tempfile.mkdtemp(prefix="gia_")
    os.makedirs(cache_dir, exist_ok=True)
    print(f"=== {MODEL} ===")
    try:
        path = download(cache_dir)
        output = pack_grid(parse_caron(path), SSH_CONSTANT_MM_YR, EXPECTED_MD5)
    except DownloadError as e:
        print(f"✗ {e}")
        sys.exit(1)

    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    tmp_out = args.out + ".tmp"
    with open(tmp_out, "w") as f:
        json.dump(output, f, separators=(",", ":"), allow_nan=False)
    os.replace(tmp_out, args.out)
    print(f"✓ Wrote {args.out} ({os.path.getsize(args.out) / 1e6:.1f} MB)")


if __name__ == "__main__":
    main()
