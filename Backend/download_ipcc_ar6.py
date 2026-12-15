#!/usr/bin/env python3
"""Download IPCC AR6 regional sea-level projections and convert them to compact JSON.

Product
-------
AR6 regional *novlm* confidence output (Garner et al.; Zenodo record 6382554,
file ``ar6-regional_novlm-confidence.zip``). These are relative sea-level
projections WITHOUT AR6's background vertical-land-motion term. That term
bundled long-term land motion (GIA included) with the GIA sea-surface trend,
so neither is in these values. The app adds land motion as a separate layer.

This script pins that one product. It never falls back to another file: if
the zip is missing from the record, or its checksum differs from the one
pinned below, it stops with an error so a product swap cannot happen silently.

Usage:
    python download_ipcc_ar6.py [--out data/ipcc_ar6_slr.json] [--cache-dir DIR]
"""

import argparse
import datetime as _dt
import hashlib
import json
import os
import sys
import tempfile
import zipfile
import shutil
from typing import Dict, List, Tuple

import numpy as np

ZENODO_RECORD = "6382554"
ZENODO_API = f"https://zenodo.org/api/records/{ZENODO_RECORD}"
ZENODO_DOI = "10.5281/zenodo.6382554"

PRODUCT = "ar6-regional_novlm-confidence"
ZIP_NAME = f"{PRODUCT}.zip"
# md5 of ZIP_NAME as listed on the Zenodo record. If Zenodo ever reports a
# different checksum, review the new file before updating this pin.
EXPECTED_MD5 = "a3cdd7aecf7e12cb672ba3dc8c4ba72c"
INCLUDES_VLM = False

SCENARIOS = ["ssp126", "ssp245", "ssp370", "ssp585"]
TARGET_QUANTILES = [0.05, 0.50, 0.95]
PCT_KEYS = ["5", "50", "95"]
CONFIDENCE = "medium_confidence"
BASELINE = "1995-2014"

# AR6 NetCDF fill values are huge sentinels; anything beyond this is missing data.
FILL_THRESHOLD = 1e10


class DownloadError(RuntimeError):
    """Raised when the pinned product cannot be obtained or verified."""


# ---------------------------------------------------------------------------
# Download + verification
# ---------------------------------------------------------------------------

def _md5_of(path: str, chunk: int = 8 * 1024 * 1024) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


def find_zip_entry(record: dict) -> dict:
    """Return the Zenodo file entry for the pinned zip, or raise DownloadError."""
    for info in record.get("files", []):
        if info.get("key") == ZIP_NAME:
            checksum = str(info.get("checksum", ""))
            if checksum and checksum != f"md5:{EXPECTED_MD5}":
                raise DownloadError(
                    f"Zenodo lists {ZIP_NAME} with checksum {checksum}, not the pinned "
                    f"md5:{EXPECTED_MD5}. Review the new file before updating EXPECTED_MD5."
                )
            return info
    keys = [f.get("key") for f in record.get("files", [])]
    raise DownloadError(f"{ZIP_NAME} not found in Zenodo record {ZENODO_RECORD} (files: {keys})")


def download_zip(cache_dir: str) -> str:
    """Download (or reuse) the pinned zip in cache_dir and verify its md5."""
    try:
        import requests
    except ImportError:
        raise DownloadError("Install requests: pip install requests")

    dest = os.path.join(cache_dir, ZIP_NAME)
    if not os.path.exists(dest):
        print(f"Fetching Zenodo record {ZENODO_RECORD}...")
        resp = requests.get(ZENODO_API, timeout=30)
        resp.raise_for_status()
        info = find_zip_entry(resp.json())
        url = info["links"]["self"]
        print(f"  Downloading {ZIP_NAME} ({info.get('size', '?')} bytes)...")
        tmp = dest + ".part"
        with requests.get(url, stream=True, timeout=300) as r:
            r.raise_for_status()
            with open(tmp, "wb") as f:
                for block in r.iter_content(chunk_size=8 * 1024 * 1024):
                    if block:
                        f.write(block)
        os.replace(tmp, dest)
    else:
        print(f"  ✓ Using cached {dest}")

    print("  Verifying md5...")
    actual = _md5_of(dest)
    if actual != EXPECTED_MD5:
        raise DownloadError(f"{dest} has md5 {actual}, expected {EXPECTED_MD5}")
    print("  ✓ md5 matches")
    return dest


def extract_scenarios(zip_path: str, out_dir: str) -> List[Tuple[str, str]]:
    """Extract the total_<ssp>_medium_confidence_values.nc file for every scenario."""
    extracted = []
    with zipfile.ZipFile(zip_path, "r") as zf:
        members = zf.namelist()
        for scenario in SCENARIOS:
            target = f"total_{scenario}_{CONFIDENCE}_values.nc"
            matches = [m for m in members if m.endswith("/" + target) or m == target]
            if len(matches) != 1:
                raise DownloadError(f"Expected exactly one {target} in {ZIP_NAME}, found {matches}")
            dest = os.path.join(out_dir, f"{PRODUCT}_{target}")
            if not os.path.exists(dest):
                with zf.open(matches[0]) as src, open(dest, "wb") as dst:
                    shutil.copyfileobj(src, dst)
            print(f"  ✓ {target}")
            extracted.append((scenario, dest))
    return extracted


# ---------------------------------------------------------------------------
# Conversion
# ---------------------------------------------------------------------------

def read_nc(nc_path: str, target_quantiles=TARGET_QUANTILES) -> Dict:
    """Read one AR6 NetCDF file. Returns metres, with missing data as NaN.

    Only the quantiles nearest to ``target_quantiles`` are read (the files hold
    ~100), which keeps memory small. sea_level_change is normalised to
    (locations, years, quantiles).
    """
    try:
        import netCDF4
    except ImportError:
        raise DownloadError("Install netCDF4: pip install netCDF4")

    with netCDF4.Dataset(nc_path, "r") as ds:
        var = ds.variables["sea_level_change"]
        var.set_auto_maskandscale(True)
        units = str(getattr(var, "units", "mm")).strip().lower()
        scale = {"mm": 1e-3, "millimeters": 1e-3, "millimetres": 1e-3, "m": 1.0, "meters": 1.0, "metres": 1.0}.get(units)
        if scale is None:
            raise DownloadError(f"Unexpected sea_level_change units '{units}' in {nc_path}")

        dims = list(var.dimensions)
        if not {"locations", "years", "quantiles"}.issubset(dims):
            raise DownloadError(f"Unexpected sea_level_change dimensions {dims} in {nc_path}")
        all_q = np.asarray(ds.variables["quantiles"][:], dtype="f8")
        q_idx = [int(np.argmin(np.abs(all_q - q))) for q in target_quantiles]
        index = [slice(None)] * len(dims)
        index[dims.index("quantiles")] = q_idx
        raw = np.ma.filled(np.ma.asarray(var[tuple(index)]).astype("f8"), np.nan)
        slc = np.moveaxis(raw, [dims.index("locations"), dims.index("years"), dims.index("quantiles")], [0, 1, 2])
        slc[np.abs(slc) > FILL_THRESHOLD] = np.nan

        return {
            "lats": np.asarray(ds.variables["lat"][:], dtype="f8"),
            "lons": np.asarray(ds.variables["lon"][:], dtype="f8"),
            "years": np.asarray(ds.variables["years"][:]).astype(int).tolist(),
            "quantiles": all_q[q_idx].tolist(),
            "slc_m": slc * scale,
        }


def pack_projections(per_scenario: Dict[str, Dict], source_meta: Dict) -> Dict:
    """Turn per-scenario arrays (from read_nc) into the JSON structure the app loads.

    Locations with missing data in any scenario, percentile or year are dropped
    rather than written as 0, so they cannot enter the interpolation.
    """
    scenarios = [s for s in SCENARIOS if s in per_scenario]
    if not scenarios:
        raise ValueError("No scenarios to pack")

    ref = per_scenario[scenarios[0]]
    lats, lons, years = ref["lats"], ref["lons"], ref["years"]

    picked: Dict[str, Dict[str, np.ndarray]] = {}
    valid = np.ones(len(lats), dtype=bool)
    for scenario in scenarios:
        d = per_scenario[scenario]
        if len(d["lats"]) != len(lats) or not (np.allclose(d["lats"], lats) and np.allclose(d["lons"], lons)):
            raise ValueError(f"{scenario} has a different location set from {scenarios[0]}")
        if list(d["years"]) != list(years):
            raise ValueError(f"{scenario} has different years from {scenarios[0]}")
        slc = np.array(d["slc_m"], dtype="f8")
        slc[np.abs(slc) > FILL_THRESHOLD] = np.nan
        picked[scenario] = {}
        for q, key in zip(TARGET_QUANTILES, PCT_KEYS):
            q_idx = int(np.argmin(np.abs(np.asarray(d["quantiles"]) - q)))
            arr = slc[:, :, q_idx]
            picked[scenario][key] = arr
            valid &= np.isfinite(arr).all(axis=1)

    keep = np.flatnonzero(valid)
    out = {
        "source": dict(source_meta),
        "grid_points": [[round(float(lats[i]), 4), round(float(lons[i]), 4)] for i in keep],
        "scenarios": scenarios,
        "years": [int(y) for y in years],
        "percentiles": [int(k) for k in PCT_KEYS],
        "values": {},
        "global_mean": {},  # mean over the kept locations, not GMSL
        "dropped_locations": int(len(lats) - len(keep)),
    }
    for scenario in scenarios:
        out["values"][scenario] = {}
        out["global_mean"][scenario] = {}
        for key in PCT_KEYS:
            arr = picked[scenario][key][keep]
            out["values"][scenario][key] = [[round(float(v), 4) for v in row] for row in arr]
            out["global_mean"][scenario][key] = [round(float(v), 4) for v in arr.mean(axis=0)]
    return out


def source_metadata(md5: str) -> Dict:
    return {
        "dataset": "IPCC AR6 Sea Level Projections (Garner et al.)",
        "doi": ZENODO_DOI,
        "zenodo_record": ZENODO_RECORD,
        "file": ZIP_NAME,
        "md5": md5,
        "product": PRODUCT,
        "confidence": CONFIDENCE,
        "includes_vlm": INCLUDES_VLM,
        "baseline": BASELINE,
        "units": "m",
        "generated_utc": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def main():
    parser = argparse.ArgumentParser(description="Download IPCC AR6 regional novlm SLR projections")
    parser.add_argument("--out", default=os.path.join(os.path.dirname(__file__), "data", "ipcc_ar6_slr.json"))
    parser.add_argument("--cache-dir", default=None, help="Directory to cache the zip and NetCDF files")
    args = parser.parse_args()

    cache_dir = args.cache_dir or tempfile.mkdtemp(prefix="ar6_")
    os.makedirs(cache_dir, exist_ok=True)

    print("=== IPCC AR6 regional sea-level projections (novlm) ===")
    print(f"Cache dir: {cache_dir}")
    print(f"Output:    {args.out}")

    try:
        zip_path = download_zip(cache_dir)
        nc_files = extract_scenarios(zip_path, cache_dir)
        per_scenario = {}
        for scenario, path in nc_files:
            print(f"  Reading {scenario}...")
            per_scenario[scenario] = read_nc(path)
        output = pack_projections(per_scenario, source_metadata(EXPECTED_MD5))
    except DownloadError as e:
        print(f"✗ {e}")
        sys.exit(1)

    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    tmp_out = args.out + ".tmp"
    with open(tmp_out, "w") as f:
        json.dump(output, f, separators=(",", ":"), allow_nan=False)
    os.replace(tmp_out, args.out)

    size_mb = os.path.getsize(args.out) / (1024 * 1024)
    print(f"✓ Wrote {args.out} ({size_mb:.1f} MB, {len(output['grid_points'])} locations kept, "
          f"{output['dropped_locations']} dropped for missing data, product {PRODUCT})")


if __name__ == "__main__":
    main()
