#!/usr/bin/env python3
"""Download EGMS Ortho vertical (L3 "U") tiles for the European DEM coverage (Phase 2c).

The European Ground Motion Service (Copernicus Land Monitoring Service) gives
vertical ground velocities on a 100 m grid in 100 km x 100 km tiles of the
ETRS89-LAEA grid (EPSG:3035), named EGMS_L3_E<xx>N<yy>_100km_U_<release>_<v>.zip.
Downloads need an EU Login account: sign in to the EGMS Explorer
(https://egms.land.copernicus.eu), open any download link, and copy the value
after "?id=" at its end. That temporary token goes in the EGMS_TOKEN
environment variable; this script never prints or stores it.

Which tiles: every 100 km tile that touches a DiluviumDEM tile in the Europe
box (27-71 N, 32 W-44 E). Tiles outside EGMS coverage (North Africa, Turkey,
...) do not exist and are skipped. Finished zips are kept, so re-running
resumes. A manifest records what was fetched.

Usage (on the server, from the repo root):
    EGMS_TOKEN=... python3 Backend/download_egms.py [--release 2020_2024] [--out Backend/egms]
"""

import argparse
import datetime as _dt
import hashlib
import json
import os
import re
import sys
import time
import zipfile
from typing import Dict, List, Optional

BASE_URL = "https://egms.land.copernicus.eu/insar-api/archive/download/"
EUROPE_BOX = (27, 71, -32, 44)          # lat min, lat max, lon min, lon max (DEM tile corners)
RELEASE_VERSIONS = ("2", "1")           # a patched tile is "_2"; try it first
CHECK_TILE = "E39N32"                   # Amsterdam area: certainly in EGMS, used to test the token


class TokenError(RuntimeError):
    """The server refused the token (missing, wrong or expired)."""


def clean_token(raw: str) -> str:
    """Accept the bare token, '?id=<token>', 'id=<token>' or a whole download link."""
    t = raw.strip().strip("'\"")
    if "id=" in t:
        t = t.split("id=", 1)[1]
    return t.split("&", 1)[0].strip()


def check_token(session, release: str, token: str) -> None:
    """Raise TokenError unless EGMS accepts the token for a tile that certainly exists."""
    for version in RELEASE_VERSIONS:
        name = file_name(CHECK_TILE, release, version)
        r = session.get(BASE_URL + name, params={"id": token}, stream=True, timeout=120)
        status, ctype = r.status_code, r.headers.get("content-type", "")
        body = "" if status == 200 else r.text[:200].strip()
        r.close()
        if status == 200 and not ctype.startswith(("text/", "application/json")):
            return
        if status == 404:
            continue
        raise TokenError(f"EGMS refused the token (HTTP {status}): {body or ctype}")
    raise TokenError(f"{CHECK_TILE} not found for release {release}; check --release")


def dem_cells(dem_dir: str) -> List[tuple]:
    cells = []
    for name in sorted(os.listdir(dem_dir)):
        m = re.match(r"DiluviumDEM_([NS])(\d+)_\d+_([EW])(\d+)_\d+\.tif$", name)
        if not m:
            continue
        lat = int(m.group(2)) * (1 if m.group(1) == "N" else -1)
        lon = int(m.group(4)) * (1 if m.group(3) == "E" else -1)
        s, n, w, e = EUROPE_BOX
        if s <= lat <= n and w <= lon <= e:
            cells.append((lat, lon))
    return cells


def egms_tiles_for(cells: List[tuple]) -> List[str]:
    """100 km EPSG:3035 tile ids ("E40N32") touching any of the 1-degree cells."""
    import numpy as np
    from rasterio.crs import CRS
    from rasterio.warp import transform
    s = np.linspace(0.0, 1.0, 6)
    tiles = set()
    for lat, lon in cells:
        gx, gy = np.meshgrid(lon + s, lat + s)
        x, y = transform(CRS.from_epsg(4326), CRS.from_epsg(3035), gx.ravel().tolist(), gy.ravel().tolist())
        tiles.update(f"E{int(a // 100000)}N{int(b // 100000)}" for a, b in zip(x, y))
    return sorted(tiles)


def file_name(tile: str, release: str, version: str) -> str:
    return f"EGMS_L3_{tile}_100km_U_{release}_{version}.zip"


def _md5(path: str) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def fetch_tile(session, tile: str, release: str, token: str, out_dir: str) -> Optional[str]:
    """Download one tile; returns its path, or None if EGMS has no such tile."""
    for version in RELEASE_VERSIONS:
        name = file_name(tile, release, version)
        dest = os.path.join(out_dir, name)
        if os.path.exists(dest) and zipfile.is_zipfile(dest):
            return dest
    for version in RELEASE_VERSIONS:
        name = file_name(tile, release, version)
        dest = os.path.join(out_dir, name)
        for attempt in range(3):
            try:
                r = session.get(BASE_URL + name, params={"id": token}, stream=True, timeout=600)
            except Exception as exc:  # network hiccup: retry
                print(f"  {name}: {type(exc).__name__}, retrying")
                time.sleep(5 * (attempt + 1))
                continue
            if r.status_code in (401, 403):
                # A tile EGMS lacks may also be refused: decide by re-testing the token.
                r.close()
                check_token(session, release, token)
                break
            if r.status_code == 404:
                break  # try the next version suffix
            if r.status_code != 200:
                print(f"  {name}: HTTP {r.status_code}, retrying")
                time.sleep(5 * (attempt + 1))
                continue
            with open(dest + ".part", "wb") as f:
                for block in r.iter_content(chunk_size=1 << 20):
                    f.write(block)
            if not zipfile.is_zipfile(dest + ".part"):
                os.remove(dest + ".part")
                head = r.headers.get("content-type", "")
                if "html" in head or "json" in head:
                    raise TokenError(f"{name}: got {head} instead of a zip; token probably expired")
                print(f"  {name}: not a zip, retrying")
                continue
            os.replace(dest + ".part", dest)
            return dest
    return None


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    p = argparse.ArgumentParser(description="Download EGMS Ortho vertical tiles for the DEM coverage")
    p.add_argument("--release", default="2020_2024")
    p.add_argument("--out", default=os.path.join(here, "egms"))
    p.add_argument("--dem", default=os.path.join(here, "dem"))
    p.add_argument("--list-only", action="store_true", help="print the tile list and stop")
    args = p.parse_args()

    tiles = egms_tiles_for(dem_cells(args.dem))
    print(f"{len(tiles)} EGMS tiles touch the European DEM tiles")
    if args.list_only:
        print("\n".join(tiles))
        return
    token = clean_token(os.environ.get("EGMS_TOKEN", ""))
    if not token:
        print("✗ Set EGMS_TOKEN (the value after '?id=' in any EGMS Explorer download link)")
        sys.exit(1)
    import requests
    os.makedirs(args.out, exist_ok=True)
    session = requests.Session()
    got: Dict[str, Dict] = {}
    missing: List[str] = []
    try:
        check_token(session, args.release, token)
        print(f"✓ EGMS accepted the token (tested on {CHECK_TILE}); downloading {len(tiles)} tiles", flush=True)
        for i, tile in enumerate(tiles, 1):
            path = fetch_tile(session, tile, args.release, token, args.out)
            if path:
                got[tile] = {"file": os.path.basename(path), "bytes": os.path.getsize(path)}
            else:
                missing.append(tile)
            if i % 25 == 0 or i == len(tiles):
                print(f"  {i}/{len(tiles)}: {len(got)} downloaded or cached, {len(missing)} not in EGMS", flush=True)
    except TokenError as exc:
        print(f"✗ {exc}. Get a fresh token and re-run; finished tiles are kept.")
        sys.exit(2)
    for t in got.values():
        t["md5"] = _md5(os.path.join(args.out, t["file"]))
    manifest = {
        "dataset": "EGMS Ortho (L3) vertical component",
        "release": args.release,
        "source": BASE_URL,
        "citation": "European Ground Motion Service, Copernicus Land Monitoring Service (EEA). "
                    "Produced with funding by the European Union; modified (resampled) for this app.",
        "downloaded_utc": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tiles": got,
        "not_in_egms": missing,
    }
    with open(os.path.join(args.out, "manifest.json"), "w") as f:
        json.dump(manifest, f, indent=1)
    total = sum(t["bytes"] for t in got.values()) / 1e9
    print(f"✓ {len(got)} tiles ({total:.1f} GB) in {args.out}; {len(missing)} tiles are outside EGMS")


if __name__ == "__main__":
    main()
