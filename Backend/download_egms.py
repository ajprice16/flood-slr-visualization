#!/usr/bin/env python3
"""Download EGMS Ortho vertical (L3 "U") tiles for the European DEM coverage (Phase 2c).

The European Ground Motion Service (Copernicus Land Monitoring Service, CLMS)
gives vertical ground velocities on a 100 m grid in 100 km x 100 km tiles of
the ETRS89-LAEA grid (EPSG:3035).

Access uses the EGMS API (https://github.com/copernicus-land/egms-api), not the
EGMS Explorer website. It needs a CLMS API key, once: sign in at
https://land.copernicus.eu, open your profile, "API Tokens", "Create new Token",
and save the JSON it shows (it is shown only once) as a private file. The script
signs a short-lived grant with that key, searches for the tiles that touch our
DEM tiles, and downloads them. It never prints the key or any token.

Finished zips are kept, so re-running resumes. A manifest records what was fetched.

Usage (on the server; deploy/fetch-egms.sh wraps this):
    python3 Backend/download_egms.py --key ~/.config/egms/clms_key.json [--check]
        [--release 2020-2024] [--out Backend/egms]
--check signs in and reports how many tiles and GB there are, without downloading.
Needs requests, numpy, rasterio and the openssl command.
"""

import argparse
import base64
import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from typing import Dict, List

API = "https://egms.land.copernicus.eu/insar-api/archive"
CLMS = "https://land.copernicus.eu/"
EUROPE_BOX = (27, 71, -32, 44)          # lat min, lat max, lon min, lon max (DEM tile corners)
BLOCK_DEG = 5                           # the API's largest search box
PRODUCT_TYPE = "ORTHO-UP"
ATTEMPTS = 5
KEY_FIELDS = ("client_id", "user_id", "token_uri", "private_key")
FILE_RE = re.compile(r"^EGMS_L3_(E\d+N\d+)_100km_U_\d{4}_\d{4}_\d+\.zip$")


class EgmsError(RuntimeError):
    """Something the person has to act on; the message says what."""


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


def search_boxes(cells: List[tuple]) -> List[list]:
    """[[lon min, lat min], [lon max, lat max]] boxes of at most 5 degrees covering the cells."""
    blocks: Dict[tuple, List[tuple]] = {}
    for lat, lon in cells:
        blocks.setdefault((lat // BLOCK_DEG, lon // BLOCK_DEG), []).append((lat, lon))
    return [[[min(c[1] for c in b), min(c[0] for c in b)],
             [max(c[1] for c in b) + 1, max(c[0] for c in b) + 1]] for _, b in sorted(blocks.items())]


def _md5(path: str) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Signing in
# ---------------------------------------------------------------------------

def load_key(path: str) -> Dict:
    try:
        with open(path) as f:
            key = json.load(f)
    except OSError as exc:
        raise EgmsError(f"cannot read the CLMS key file: {exc.strerror}")
    except ValueError:
        raise EgmsError("the CLMS key file is not valid JSON; copy the whole {...} block again")
    absent = [k for k in KEY_FIELDS if not (isinstance(key, dict) and key.get(k))]
    if absent:
        raise EgmsError(f"the CLMS key file lacks {', '.join(absent)}")
    if not key["token_uri"].startswith(CLMS):
        raise EgmsError(f"the key's token_uri is not on {CLMS}; refusing to use it")
    return key


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def signed_grant(key: Dict, now: float) -> str:
    """RS256 JWT for the OAuth2 jwt-bearer grant, signed with the openssl command."""
    claims = {"iss": key["client_id"], "sub": key["user_id"], "aud": key["token_uri"],
              "iat": int(now), "exp": int(now) + 3600}
    text = ".".join(_b64(json.dumps(part, separators=(",", ":")).encode())
                    for part in ({"alg": "RS256", "typ": "JWT"}, claims))
    with tempfile.TemporaryDirectory() as d:  # mode 0700, removed right after
        pem = os.path.join(d, "k")
        with open(os.open(pem, os.O_WRONLY | os.O_CREAT, 0o600), "w") as f:
            f.write(key["private_key"])
        r = subprocess.run(["openssl", "dgst", "-sha256", "-sign", pem], input=text.encode(), capture_output=True)
    if r.returncode != 0:
        raise EgmsError("openssl could not sign with the key's private_key; copy the key again")
    return text + "." + _b64(r.stdout)


class Api:
    """EGMS archive API with sign-in, token renewal and retries."""

    def __init__(self, key: Dict, session=None, sleep=time.sleep):
        import requests
        self.requests, self.key, self.sleep = requests, key, sleep
        self.session = session or requests.Session()
        self.token, self.renew_at = None, 0.0

    def _retry(self, what: str, call):
        """Run call() until it returns a response below HTTP 500, backing off in between."""
        problem = ""
        for attempt in range(ATTEMPTS):
            if attempt:
                self.sleep(5 * 2 ** (attempt - 1))
            try:
                r = call()
            except self.requests.RequestException as exc:  # includes redirect loops and timeouts
                problem = type(exc).__name__
            else:
                if r.status_code < 500:
                    return r
                problem = f"HTTP {r.status_code}"
                r.close()
            print(f"  {what}: {problem} (try {attempt + 1}/{ATTEMPTS})", flush=True)
        raise EgmsError(f"{what} kept failing ({problem}); the service may be down, try again later")

    def headers(self) -> Dict[str, str]:
        if self.token is None or time.time() >= self.renew_at:
            r = self._retry("CLMS sign-in", lambda: self.requests.post(
                self.key["token_uri"], timeout=60, headers={"Accept": "application/json"},
                data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                      "assertion": signed_grant(self.key, time.time())}))
            try:
                doc = r.json()
            except ValueError:
                doc = {}
            if not doc.get("access_token"):
                why = doc.get("error_description") or doc.get("error") or doc.get("message") or "no reason given"
                raise EgmsError(f"CLMS did not accept the key (HTTP {r.status_code}: {why})")
            self.token = doc["access_token"]
            self.renew_at = time.time() + 0.8 * float(doc.get("expires_in", 3600))
        return {"Authorization": f"Bearer {self.token}", "Accept": "application/json"}

    def _json(self, what: str, call):
        r = self._retry(what, call)
        try:
            doc = r.json()
        except ValueError:
            raise EgmsError(f"{what}: unexpected reply (HTTP {r.status_code}), not JSON")
        if r.status_code >= 400 or (isinstance(doc, dict) and doc.get("status") is False):
            why = doc.get("message") if isinstance(doc, dict) else None
            raise EgmsError(f"{what}: EGMS said \"{why or r.status_code}\"")
        return doc

    def releases(self) -> List[str]:
        return self._json("release list", lambda: self.session.get(f"{API}/releases", headers=self.headers(), timeout=60))

    def search(self, box: list, release: str) -> Dict:
        body = json.dumps({"id": None, "bbox": box, "levels": ["L3"], "releases": [release],
                           "productType": PRODUCT_TYPE})
        return self._json("search", lambda: self.session.post(f"{API}/search", headers=self.headers(),
                                                              data=body, timeout=180))

    def download(self, hit: Dict, query_id: str, dest: str) -> bool:
        """Fetch one zip to dest. False if EGMS refused the query id (it expires when idle)."""
        name = hit["filename"]
        part = dest + ".part"
        for attempt in range(ATTEMPTS):
            r = self._retry(name, lambda: self.session.get(f"{API}/download/{name}", params={"id": query_id},
                                                           stream=True, timeout=300))
            if r.status_code in (401, 403):
                r.close()
                return False
            if r.status_code == 200:
                try:
                    with open(part, "wb") as f:
                        for block in r.iter_content(chunk_size=1 << 20):
                            f.write(block)
                    if zipfile.is_zipfile(part):
                        os.replace(part, dest)
                        return True
                    problem = "not a zip"
                except self.requests.RequestException as exc:
                    problem = type(exc).__name__
            else:
                problem = f"HTTP {r.status_code}"
            r.close()
            print(f"  {name}: {problem} (try {attempt + 1}/{ATTEMPTS})", flush=True)
            self.sleep(5 * 2 ** attempt)
        if os.path.exists(part):
            os.remove(part)
        raise EgmsError(f"{name} kept failing")


# ---------------------------------------------------------------------------
# Finding and fetching the tiles
# ---------------------------------------------------------------------------

def wanted_hits(result: Dict, needed: set) -> Dict[str, Dict]:
    """tile id -> newest hit, for vertical tiles that touch our DEM tiles."""
    out: Dict[str, Dict] = {}
    for hit in result.get("hits", []):
        m = FILE_RE.match(hit.get("filename", ""))
        if m and m.group(1) in needed:
            old = out.get(m.group(1))
            if old is None or int(hit.get("sub_release") or 0) > int(old.get("sub_release") or 0):
                out[m.group(1)] = hit
    return out


def is_done(path: str) -> bool:
    return os.path.exists(path) and zipfile.is_zipfile(path)


def survey(api: Api, boxes: List[list], release: str, needed: set) -> List[Dict[str, Dict]]:
    """Search every box; returns one {tile: hit} per box, each tile listed once."""
    seen, plan = set(), []
    for i, box in enumerate(boxes, 1):
        found = {t: h for t, h in wanted_hits(api.search(box, release), needed).items() if t not in seen}
        seen.update(found)
        plan.append(found)
        if i % 20 == 0 or i == len(boxes):
            print(f"  searched {i}/{len(boxes)} areas: {len(seen)} tiles", flush=True)
    return plan


def fetch_all(api: Api, boxes: List[list], plan: List[Dict[str, Dict]], release: str, out_dir: str) -> None:
    total = sum(len(p) for p in plan)
    done = 0
    for box, found in zip(boxes, plan):
        query_id = None
        for tile, hit in sorted(found.items()):
            dest = os.path.join(out_dir, hit["filename"])
            if not is_done(dest):
                for fresh in (False, True):
                    if query_id is None or fresh:
                        query_id = api.search(box, release)["id"]
                    if api.download(hit, query_id, dest):
                        break
                else:
                    raise EgmsError(f"EGMS refused {hit['filename']} even with a new search id")
            done += 1
            if done % 25 == 0 or done == total:
                print(f"  {done}/{total} tiles downloaded or already here", flush=True)


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    p = argparse.ArgumentParser(description="Download EGMS Ortho vertical tiles for the DEM coverage")
    p.add_argument("--key", default=os.path.expanduser("~/.config/egms/clms_key.json"), help="CLMS API key (JSON)")
    p.add_argument("--release", default="2020-2024")
    p.add_argument("--out", default=os.path.join(here, "egms"))
    p.add_argument("--dem", default=os.path.join(here, "dem"))
    p.add_argument("--check", action="store_true", help="sign in and report the size, download nothing")
    args = p.parse_args()

    cells = dem_cells(args.dem)
    needed = set(egms_tiles_for(cells))
    boxes = search_boxes(cells)
    print(f"{len(needed)} EGMS grid tiles touch the European DEM tiles ({len(boxes)} search areas)", flush=True)
    try:
        api = Api(load_key(args.key))
        releases = api.releases()
        print("✓ Signed in to the EGMS API", flush=True)
        if args.release not in releases:
            raise EgmsError(f"release {args.release} is not offered; available: {', '.join(map(str, releases))}")
        plan = survey(api, boxes, args.release, needed)
        hits = {t: h for found in plan for t, h in found.items()}
        if not hits:
            raise EgmsError("the search found no vertical Ortho tiles")
        os.makedirs(args.out, exist_ok=True)
        left = [h for h in hits.values() if not is_done(os.path.join(args.out, h["filename"]))]
        size, todo = (sum(int(h.get("filesize") or 0) for h in x) for x in (hits.values(), left))
        free = shutil.disk_usage(args.out).free
        print(f"✓ {len(hits)} tiles, {size / 1e9:.1f} GB; {len(left)} still to download ({todo / 1e9:.1f} GB). "
              f"Free disk: {free / 1e9:.0f} GB", flush=True)
        if args.check:
            return
        if todo * 1.1 > free:
            raise EgmsError("not enough free disk space")
        fetch_all(api, boxes, plan, args.release, args.out)
    except EgmsError as exc:
        print(f"✗ {exc}. Finished tiles are kept; run again to resume.")
        sys.exit(2)
    manifest = {
        "dataset": "EGMS Ortho (L3) vertical component",
        "release": args.release,
        "source": API,
        "citation": "European Ground Motion Service, Copernicus Land Monitoring Service (EEA). "
                    "Produced with funding by the European Union; modified (resampled) for this app.",
        "downloaded_utc": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tiles": {t: {"file": h["filename"], "bytes": os.path.getsize(os.path.join(args.out, h["filename"])),
                      "md5": _md5(os.path.join(args.out, h["filename"]))} for t, h in sorted(hits.items())},
        "not_in_egms": sorted(needed - set(hits)),
    }
    with open(os.path.join(args.out, "manifest.json"), "w") as f:
        json.dump(manifest, f, indent=1)
    print(f"✓ Finished: {len(hits)} tiles in {args.out}; {len(manifest['not_in_egms'])} grid tiles are outside EGMS")


if __name__ == "__main__":
    main()
