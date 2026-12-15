#!/usr/bin/env python3
"""Derive download_gia.SSH_CONSTANT_MM_YR (run once; the result is pinned there).

The GIA sea-surface rate is SSH = geoid rate + c. GIA adds no water, so the
area-weighted ocean mean of the GIA relative sea-level rate (SSH - VLM) is zero,
which gives c = ocean mean of (VLM - geoid rate). The ocean is the set of AR6
1-degree grid points that carry an ocean-dynamics value: the script range-reads
that one NetCDF member (~140 MB) out of the pinned AR6 novlm zip on Zenodo.

Usage: python derive_gia_ocean_constant.py GIA_maps_Caron_et_al_2018 WORKDIR
Needs requests, numpy and netCDF4. Result on 2026-12-15:
{"ocean_nodes": 51152, "ocean_mean_vlm": -0.0959, "ocean_mean_geoid": -0.0235, "c_mm_per_yr": -0.0724}
"""
import io, json, os, shutil, sys, zipfile

import numpy as np
import requests

GIA_PATH, WORK = sys.argv[1], sys.argv[2]
REC = "https://zenodo.org/api/records/6382554"; ZIP = "ar6-regional_novlm-confidence.zip"
MEMBER = "oceandynamics_ssp245_medium_confidence_values.nc"
class RangeFile(io.RawIOBase):
    def __init__(self, url):
        r = requests.head(url, allow_redirects=True, timeout=60); r.raise_for_status()
        self.url, self.size, self.pos, self.s = r.url, int(r.headers["Content-Length"]), 0, requests.Session()
    def readable(self): return True
    def seekable(self): return True
    def tell(self): return self.pos
    def seek(self, off, whence=0):
        self.pos = off if whence == 0 else self.pos + off if whence == 1 else self.size + off; return self.pos
    def readinto(self, b):
        if self.pos >= self.size: return 0
        end = min(self.pos + len(b), self.size) - 1
        r = self.s.get(self.url, headers={"Range": f"bytes={self.pos}-{end}"}, timeout=300)
        d = r.content; b[:len(d)] = d; self.pos += len(d); return len(d)
files = {f["key"]: f for f in requests.get(REC, timeout=60).json()["files"]}
with zipfile.ZipFile(io.BufferedReader(RangeFile(files[ZIP]["links"]["self"]), buffer_size=16 << 20)) as zf:
    m = [n for n in zf.namelist() if n.endswith("/" + MEMBER) and "/medium_confidence/" in n][0]
    with zf.open(m) as src, open(os.path.join(WORK, "od.nc"), "wb") as dst: shutil.copyfileobj(src, dst, 16 << 20)
import netCDF4
with netCDF4.Dataset(os.path.join(WORK, "od.nc")) as ds:
    v = ds.variables["sea_level_change"]; dims = list(v.dimensions)
    idx = [slice(None)] * 3; idx[dims.index("years")] = 0; idx[dims.index("quantiles")] = 0
    od = np.ma.filled(np.ma.asarray(v[tuple(idx)]).astype("f8"), np.nan)
    lat = np.asarray(ds.variables["lat"][:]); lon = np.asarray(ds.variables["lon"][:])
grid = (np.abs(lat - np.round(lat)) < 1e-6) & (np.abs(lon - np.round(lon)) < 1e-6)
ocean = grid & np.isfinite(od) & (od != 0)
oc = {(int(round(a)), int(round(b)) % 360) for a, b in zip(lat[ocean], lon[ocean])}
g = np.loadtxt(GIA_PATH, comments="%")
glat = 90 - g[:, 0]; glon = g[:, 1] % 360
is_ocean = np.array([(int(round(a)), int(round(b)) % 360) in oc for a, b in zip(glat, glon)])
w = np.cos(np.radians(glat)) * is_ocean
vlm, geoid = g[:, 2], g[:, 4]
c = float((w * (vlm - geoid)).sum() / w.sum())
print(json.dumps({"ocean_nodes": int(is_ocean.sum()), "ocean_mean_vlm": round(float((w*vlm).sum()/w.sum()), 4),
                  "ocean_mean_geoid": round(float((w*geoid).sum()/w.sum()), 4), "c_mm_per_yr": round(c, 4)}))
