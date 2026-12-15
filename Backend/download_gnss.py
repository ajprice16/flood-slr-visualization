#!/usr/bin/env python3
"""Build the GNSS land-motion layer (Phase 2b) from NGL MIDAS station velocities.

What it writes
--------------
``data/vlm_gnss.json``: one row per GNSS station that passed every filter,
holding its *residual* against the GIA model (measured vertical rate minus
the Caron et al. 2018 VLM at that point) and the residual's uncertainty.
land_motion.py spreads these residuals with a distance kernel and adds them
to the GIA land-motion rate, so the map shows measured land motion near
stations and fades back to GIA away from them.

Steps
-----
1. Snapshot NGL's MIDAS IGS20 velocities (Blewitt et al. 2016), updated
   weekly by NGL. The snapshot's md5 and date go in the source block; the
   app's tile caches key on it.
2. Keep stations with at least MIN_YEARS of data, an up-rate uncertainty of
   at most MAX_SIGMA_UP and an up outlier fraction of at most MAX_OUTLIER_FRAC.
3. Drop stations in earthquake zones: within QUAKE_RADIUS_FACTOR times NGL's
   coseismic threshold distance r0 = 10**(0.5*M - 0.79) km of an event of
   magnitude >= QUAKE_MIN_MAG (USGS catalogue), unless the station's record
   starts more than QUAKE_POST_YEARS after the event. Stations whose records
   ended before the quake go too: they measured the pre-quake phase of the
   cycle. Those places fall back to GIA.
4. Residual = MIDAS up-rate - GIA VLM.
5. Drop stations whose residual disagrees with the weighted median of their
   neighbours (within NEIGHBOUR_KM) by more than max(OUTLIER_MM_YR, 3 sigma).

Usage:
    python download_gnss.py [--out data/vlm_gnss.json] [--cache-dir DIR]
Needs data/gia_caron2018.json (download_gia.py) first.
"""

import argparse
import csv
import datetime as _dt
import hashlib
import io
import json
import os
import sys
import tempfile
from typing import Dict, Tuple

import numpy as np

MIDAS_URL = "https://geodesy.unr.edu/gps_timeseries/IGS20/midas/midas.IGS.txt"
QUAKE_URL = ("https://earthquake.usgs.gov/fdsnws/event/1/query?format=csv&minmagnitude=7.0"
             "&starttime=1985-01-01&orderby=time-asc")
CITATION = ("Blewitt, G., C. Kreemer, W. C. Hammond, and J. Gazeaux (2016). MIDAS robust trend "
            "estimator for accurate GPS station velocities without step detection. JGR Solid Earth, 121. "
            "https://doi.org/10.1002/2015JB012552; Blewitt, G., W. C. Hammond, and C. Kreemer (2018). "
            "Harnessing the GPS data explosion for interdisciplinary science. Eos, 99. "
            "https://doi.org/10.1029/2018EO104623")

MIN_YEARS = 3.0
MAX_SIGMA_UP = 2.0          # mm/yr
MAX_OUTLIER_FRAC = 0.2
MAX_ABS_RATE = 100.0        # mm/yr
QUAKE_MIN_MAG = 7.5
QUAKE_POST_YEARS = 20.0
# Fraction of NGL's coseismic threshold distance used as the exclusion radius.
# The full distance (~5,750 km for an M9.1) would empty whole regions, e.g. the
# Sumatra 2004 radius would reach Bangladesh; a quarter keeps the near field.
QUAKE_RADIUS_FACTOR = 0.25
NEIGHBOUR_KM = 50.0
MIN_NEIGHBOURS = 3
OUTLIER_MM_YR = 2.0

# Kernel settings land_motion.py uses to spread the residuals. 45 km gave the
# lowest leave-one-station-out error for stations inside the DEM tiles (0.45
# mm/yr median, vs 0.68 for GIA alone); 30 and 60 km were within 0.02.
KERNEL_KM = 45.0
PRIOR_SD = 1.5              # mm/yr: expected non-GIA motion where no station sees it
SIGMA_FLOOR = 0.5           # mm/yr: added in quadrature to each station's sigma

EARTH_KM = 6371.0


class DownloadError(RuntimeError):
    pass


def _decyear(ts: str) -> float:
    t = _dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    start = _dt.datetime(t.year, 1, 1, tzinfo=t.tzinfo)
    end = _dt.datetime(t.year + 1, 1, 1, tzinfo=t.tzinfo)
    return t.year + (t - start).total_seconds() / (end - start).total_seconds()


def parse_midas(text: str) -> Dict[str, np.ndarray]:
    """Columns per NGL's midas.readme: 1 id, 3-5 start/end/duration, 11 up rate (m/yr),
    14 up sigma (m/yr), 20 up outlier fraction, 25-26 lat/lon."""
    rows = [l.split() for l in text.splitlines() if l.strip() and not l.lstrip().startswith("#")]
    rows = [r for r in rows if len(r) >= 26]
    if not rows:
        raise DownloadError("no station rows in the MIDAS file")
    f = lambda i: np.array([float(r[i]) for r in rows])
    lon = f(25)
    return {
        "id": np.array([r[0] for r in rows]),
        "start": f(2), "end": f(3), "years": f(4),
        "vu": f(10) * 1000.0, "su": f(13) * 1000.0, "out_u": f(19),
        "lat": f(24), "lon": (lon + 180.0) % 360.0 - 180.0,
    }


def parse_quakes(text: str) -> Dict[str, np.ndarray]:
    reader = csv.DictReader(io.StringIO(text))
    t, la, lo, m = [], [], [], []
    for row in reader:
        try:
            t.append(_decyear(row["time"])); la.append(float(row["latitude"]))
            lo.append(float(row["longitude"])); m.append(float(row["mag"]))
        except (KeyError, ValueError):
            continue
    return {"time": np.array(t), "lat": np.array(la), "lon": np.array(lo), "mag": np.array(m)}


def great_circle_km(lat1, lon1, lat2, lon2):
    p1, p2 = np.radians(lat1), np.radians(lat2)
    dphi, dlmb = p2 - p1, np.radians(lon2 - lon1)
    a = np.sin(dphi / 2) ** 2 + np.cos(p1) * np.cos(p2) * np.sin(dlmb / 2) ** 2
    return 2 * EARTH_KM * np.arcsin(np.sqrt(np.clip(a, 0, 1)))


def quake_radius_km(mag: float, factor: float = None) -> float:
    """QUAKE_RADIUS_FACTOR x NGL's coseismic threshold distance, 10**(0.5 M - 0.79) km."""
    return (QUAKE_RADIUS_FACTOR if factor is None else factor) * 10.0 ** (0.5 * mag - 0.79)


def quake_affected(st: Dict[str, np.ndarray], quakes: Dict[str, np.ndarray],
                   min_mag: float = None, post_years: float = QUAKE_POST_YEARS,
                   factor: float = None) -> np.ndarray:
    """True for stations within quake_radius_km of an event of at least min_mag, unless
    their record starts more than post_years after the event."""
    min_mag = QUAKE_MIN_MAG if min_mag is None else min_mag
    hit = np.zeros(len(st["lat"]), dtype=bool)
    big = quakes["mag"] >= min_mag
    for t, la, lo, m in zip(quakes["time"][big], quakes["lat"][big], quakes["lon"][big], quakes["mag"][big]):
        r0 = quake_radius_km(m, factor)
        in_time = t >= st["start"] - post_years
        if not in_time.any():
            continue
        hit |= in_time & (great_circle_km(st["lat"], st["lon"], la, lo) <= r0)
    return hit


def _xyz(lat, lon):
    la, lo = np.radians(lat), np.radians(lon)
    return np.column_stack([np.cos(la) * np.cos(lo), np.cos(la) * np.sin(lo), np.sin(la)]) * EARTH_KM


def neighbour_outliers(lat, lon, res, sig, radius_km=NEIGHBOUR_KM, min_n=MIN_NEIGHBOURS,
                       tol=OUTLIER_MM_YR) -> np.ndarray:
    """True where a station's residual disagrees with its neighbours' weighted median."""
    from scipy.spatial import cKDTree
    tree = cKDTree(_xyz(lat, lon))
    out = np.zeros(len(res), dtype=bool)
    for i, nbrs in enumerate(tree.query_ball_point(_xyz(lat, lon), radius_km)):
        nbrs = [j for j in nbrs if j != i]
        if len(nbrs) < min_n:
            continue
        v, w = res[nbrs], 1.0 / (sig[nbrs] ** 2 + SIGMA_FLOOR ** 2)
        order = np.argsort(v)
        cw = np.cumsum(w[order])
        med = v[order][np.searchsorted(cw, cw[-1] / 2.0)]
        out[i] = abs(res[i] - med) > max(tol, 3.0 * sig[i])
    return out


def build(midas_text: str, quake_text: str, gia_vlm) -> Tuple[Dict, Dict]:
    """gia_vlm(lats, lons) -> GIA VLM in mm/yr. Returns (station arrays, counts)."""
    st = parse_midas(midas_text)
    counts = {"stations": int(len(st["lat"]))}
    keep = ((st["years"] >= MIN_YEARS) & (st["su"] <= MAX_SIGMA_UP)
            & (st["out_u"] <= MAX_OUTLIER_FRAC) & (np.abs(st["vu"]) < MAX_ABS_RATE))
    counts["after_quality_filter"] = int(keep.sum())
    quakes = parse_quakes(quake_text)
    q = quake_affected(st, quakes) & keep
    counts["earthquake_dropped"] = int(q.sum())
    keep &= ~q
    res = st["vu"] - gia_vlm(st["lat"], st["lon"])
    k = np.where(keep)[0]
    outl = neighbour_outliers(st["lat"][k], st["lon"][k], res[k], st["su"][k])
    counts["outliers_dropped"] = int(outl.sum())
    k = k[~outl]
    counts["kept"] = int(len(k))
    stations = {
        "id": st["id"][k].tolist(),
        "lat": np.round(st["lat"][k], 5).tolist(),
        "lon": np.round(st["lon"][k], 5).tolist(),
        "residual": np.round(res[k], 3).tolist(),
        "sigma": np.round(st["su"][k], 3).tolist(),
        "rate": np.round(st["vu"][k], 3).tolist(),
    }
    qi = np.where(q)[0]
    quake_stations = {"lat": np.round(st["lat"][qi], 3).tolist(), "lon": np.round(st["lon"][qi], 3).tolist()}
    return {"stations": stations, "earthquake_stations": quake_stations}, counts


def _fetch(url: str, dest: str) -> bytes:
    if not os.path.exists(dest):
        import requests
        print(f"  Downloading {url} ...")
        r = requests.get(url, timeout=300)
        r.raise_for_status()
        with open(dest + ".part", "wb") as f:
            f.write(r.content)
        os.replace(dest + ".part", dest)
    else:
        print(f"  ✓ Using cached {dest}")
    with open(dest, "rb") as f:
        return f.read()


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    parser = argparse.ArgumentParser(description="Build the GNSS land-motion layer")
    parser.add_argument("--out", default=os.path.join(here, "data", "vlm_gnss.json"))
    parser.add_argument("--gia", default=os.path.join(here, "data", "gia_caron2018.json"))
    parser.add_argument("--cache-dir", default=None)
    args = parser.parse_args()

    sys.path.insert(0, here)
    import land_motion
    if not land_motion.load_gia(args.gia):
        print("✗ Run download_gia.py first: the GNSS residuals are measured against the GIA model")
        sys.exit(1)
    gia_vlm = lambda la, lo: land_motion.gia_rates(la, lo)["vlm"]

    cache = args.cache_dir or tempfile.mkdtemp(prefix="gnss_")
    os.makedirs(cache, exist_ok=True)
    print("=== GNSS land motion (NGL MIDAS IGS20) ===")
    try:
        midas = _fetch(MIDAS_URL, os.path.join(cache, "midas.IGS.txt"))
        quakes = _fetch(QUAKE_URL, os.path.join(cache, "usgs_m7.csv"))
        layers, counts = build(midas.decode(), quakes.decode(), gia_vlm)
    except DownloadError as e:
        print(f"✗ {e}")
        sys.exit(1)
    now = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    output = {
        "source": {
            "dataset": "NGL MIDAS IGS20 station velocities",
            "url": MIDAS_URL,
            "md5": hashlib.md5(midas).hexdigest(),
            "snapshot_utc": now,
            "citation": CITATION,
            "earthquake_catalog": "USGS ComCat, M>=7.0 since 1985",
            "earthquake_catalog_md5": hashlib.md5(quakes).hexdigest(),
            "residual_definition": "MIDAS up-rate minus Caron et al. (2018) GIA VLM, mm/yr",
            "gia_version": land_motion.gia_version(),
            "filters": {"min_years": MIN_YEARS, "max_sigma_up_mm_yr": MAX_SIGMA_UP,
                        "max_outlier_fraction": MAX_OUTLIER_FRAC, "quake_min_mag": QUAKE_MIN_MAG,
                        "quake_radius": f"{QUAKE_RADIUS_FACTOR:g} x 10**(0.5*M - 0.79) km",
                        "quake_post_years": QUAKE_POST_YEARS,
                        "neighbour_km": NEIGHBOUR_KM, "outlier_mm_yr": OUTLIER_MM_YR},
            "counts": counts,
        },
        "kernel": {"length_km": KERNEL_KM, "prior_sd_mm_yr": PRIOR_SD, "sigma_floor_mm_yr": SIGMA_FLOOR},
        **layers,
    }
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out + ".tmp", "w") as f:
        json.dump(output, f, separators=(",", ":"), allow_nan=False)
    os.replace(args.out + ".tmp", args.out)
    print(f"✓ Wrote {args.out} ({os.path.getsize(args.out) / 1e6:.1f} MB): {json.dumps(counts)}")


if __name__ == "__main__":
    main()
