
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import JSONResponse, FileResponse, Response
import rasterio
from rasterio.merge import merge
from rasterio.windows import from_bounds, Window
from rasterio.transform import xy, rowcol
import numpy as np
import os
import mercantile
from PIL import Image
import math
import io
from functools import lru_cache
from collections import defaultdict
from rasterio.warp import reproject, Resampling
from affine import Affine
import re
import threading
import time as _time
from typing import Any, Dict, List, Tuple, Optional
from scipy.ndimage import binary_propagation

try:
    import redis as _redis_module
    _REDIS_AVAILABLE = True
except ImportError:
    _redis_module = None
    _REDIS_AVAILABLE = False
import logging

logger = logging.getLogger(__name__)

import projection
import land_motion
import water_mask


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Build tile index, load population dataset, and pro...
    build_tile_index()
    load_population_data()
    global WATER_MASK_PROVIDER
    WATER_MASK_PROVIDER = water_mask.load_provider()

    # IPCC AR6 projections (optional — falls back to embedded global mean)
    proj_path = os.path.join(BASE_DIR, "data", "ipcc_ar6_slr.json")
    projection.load_projections(proj_path)

    # GIA land motion (optional — without it, scenario levels are AR6 novlm only)
    land_motion.load_gia(os.path.join(BASE_DIR, "data", "gia_caron2018.json"))
    # GNSS station residuals on top of GIA (optional)
    land_motion.load_gnss(os.path.join(BASE_DIR, "data", "vlm_gnss.json"))
    # EGMS radar rasters per DEM tile, blended in per pixel (optional, Europe)
    land_motion.load_insar(os.path.join(BASE_DIR, "vlm_insar"))

    yield


app = FastAPI(lifespan=lifespan)


def _csv_env_list(name: str, default: str) -> List[str]:
    raw = os.environ.get(name, default)
    return [v.strip() for v in raw.split(",") if v.strip()]


trusted_hosts = _csv_env_list("TRUSTED_HOSTS", "localhost,127.0.0.1")
cors_origins = _csv_env_list("CORS_ALLOW_ORIGINS", "http://localhost,http://127.0.0.1")

# The app is deployed behind Docker/Nginx/Caddy and may be accessed through
# different public hostnames, IPs, or local development URLs. Accepting any
# host here prevents Starlette from rejecting valid proxied requests with
# "Invalid host header" before they reach the API.
if "*" not in trusted_hosts:
    trusted_hosts.append("*")

app.add_middleware(TrustedHostMiddleware, allowed_hosts=trusted_hosts)
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=False,
    allow_methods=["GET", "OPTIONS"],
    allow_headers=["content-type", "accept"],
)

BASE_DIR = os.path.dirname(__file__)
DATA_DIR = os.path.join(BASE_DIR, "dem")
TILE_CACHE = os.path.join(BASE_DIR, "tile_cache")
POPULATION_DATA_DIR = os.path.join(BASE_DIR, "wp_2020")
os.makedirs(TILE_CACHE, exist_ok=True)
os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(POPULATION_DATA_DIR, exist_ok=True)

# ---------------------------------------------------------------------------
# DigitalOcean Spaces configuration (S3-compatible)
# Set DEM_BUCKET to enable remote DEM/WorldPop access via GDAL /vsis3/ paths.
# Leave unset to use local DATA_DIR / POPULATION_DATA_DIR (default dev mode).
# ---------------------------------------------------------------------------
DEM_BUCKET = os.environ.get("DEM_BUCKET", "")
WORLDPOP_BUCKET = os.environ.get("WORLDPOP_BUCKET", DEM_BUCKET)


def _configure_gdal_spaces() -> None:
    # Set GDAL/AWS env vars for DigitalOcean Spaces acce...
    endpoint = os.environ.get("SPACES_ENDPOINT_URL", "https://nyc3.digitaloceanspaces.com")
    host = endpoint.replace("https://", "").replace("http://", "")
    os.environ.setdefault("AWS_ACCESS_KEY_ID", os.environ.get("SPACES_ACCESS_KEY", ""))
    os.environ.setdefault("AWS_SECRET_ACCESS_KEY", os.environ.get("SPACES_SECRET_KEY", ""))
    os.environ.setdefault("AWS_S3_ENDPOINT", host)
    os.environ.setdefault("AWS_HTTPS", "YES")
    os.environ.setdefault("AWS_VIRTUAL_HOSTING", "FALSE")
    os.environ.setdefault("GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR")
    os.environ.setdefault("CPL_VSIL_CURL_CACHE_SIZE", "200000000")
    logger.info("GDAL configured for Spaces: %s", host)


def _list_bucket_tifs(bucket: str, prefix: str = "") -> List[Tuple[str, str]]:
    # List .tif objects in a Spaces bucket. Returns (obj...
    try:
        import boto3
        s3 = boto3.client(
            "s3",
            endpoint_url=os.environ.get("SPACES_ENDPOINT_URL", "https://nyc3.digitaloceanspaces.com"),
            aws_access_key_id=os.environ.get("SPACES_ACCESS_KEY", ""),
            aws_secret_access_key=os.environ.get("SPACES_SECRET_KEY", ""),
            region_name=os.environ.get("SPACES_REGION", "nyc3"),
        )
        results: List[Tuple[str, str]] = []
        paginator = s3.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
            for obj in page.get("Contents", []):
                key: str = obj["Key"]
                if key.lower().endswith((".tif", ".tiff")):
                    results.append((key, os.path.basename(key)))
        logger.info("Listed %d .tif objects in %s/%s", len(results), bucket, prefix)
        return results
    except Exception as e:
        logger.error("Failed to list Spaces bucket %s prefix %s: %s", bucket, prefix, e)
        return []


# ---------------------------------------------------------------------------
# Redis client (optional — tile L2 cache + session tracking)
# Falls back gracefully to in-memory LRU + file-based sessions if unavailable.
# Retries the connection every 30 s so a slow-starting Redis is picked up.
# ---------------------------------------------------------------------------
_redis_client: Optional[Any] = None
_redis_last_attempt: float = 0.0
_REDIS_RETRY_INTERVAL = 30.0  # seconds between reconnection attempts


def _get_redis() -> Optional[Any]:
    # Return a connected Redis client, or None if not co...
    global _redis_client, _redis_last_attempt
    if _redis_client is not None:
        return _redis_client
    if not _REDIS_AVAILABLE:
        return None
    url = os.environ.get("REDIS_URL")
    if not url:
        return None
    now = _time.time()
    if now - _redis_last_attempt < _REDIS_RETRY_INTERVAL:
        return None  # too soon to retry after last failure
    _redis_last_attempt = now
    try:
        redis_module = _redis_module
        if redis_module is None:
            return None
        client = redis_module.from_url(url, decode_responses=False, socket_connect_timeout=2)
        client.ping()
        _redis_client = client
        logger.info("Redis connected: %s", url.split("@")[-1])
    except Exception as e:
        logger.warning("Redis unavailable, will retry in %ds: %s", int(_REDIS_RETRY_INTERVAL), e)
    return _redis_client

# ---------------------------------------------------------------------------
# Active-user session tracking
# Written to a shared file so all uvicorn workers contribute.
# One append per IP per _WRITE_INTERVAL seconds → minimal I/O.
# ---------------------------------------------------------------------------
_SESSION_FILE = os.path.join(TILE_CACHE, ".sessions")
_ACTIVE_WINDOW = 300          # 5-minute active window (seconds)
_WRITE_INTERVAL = 60          # write to file at most once/minute per IP
_local_seen: Dict[str, float] = {}   # IP → last file-write timestamp (per-worker)
_local_lock = threading.Lock()

# Paths that should not count as active-user activity
_SKIP_SESSION_PATHS = {"/health", "/stats", "/cities"}


def _record_session(ip: str, path: str) -> None:
    # Record an active session. Uses Redis if available,...
    if not ip or any(path.startswith(p) for p in _SKIP_SESSION_PATHS):
        return
    r = _get_redis()
    if r is not None:
        try:
            r.setex(f"session:{ip}", _ACTIVE_WINDOW, "1")
            return
        except (ValueError, KeyError, TypeError):
            pass
    # Fallback: file-based tracking
    now = _time.time()
    with _local_lock:
        if now - _local_seen.get(ip, 0) < _WRITE_INTERVAL:
            return
        _local_seen[ip] = now
    try:
        with open(_SESSION_FILE, "a") as f:
            f.write(f"{ip} {now:.0f}\n")
    except (ValueError, KeyError, TypeError):
        pass


def _read_active_sessions() -> int:
    # Count unique IPs active in the last _ACTIVE_WINDOW...
    r = _get_redis()
    if r is not None:
        try:
            return sum(1 for _ in r.scan_iter("session:*", count=1000))
        except (ValueError, KeyError, TypeError):
            pass
    # Fallback: file-based
    cutoff = _time.time() - _ACTIVE_WINDOW
    active: set = set()
    total = 0
    try:
        with open(_SESSION_FILE, "r") as f:
            for line in f:
                parts = line.split()
                if len(parts) == 2:
                    total += 1
                    try:
                        if float(parts[1]) >= cutoff:
                            active.add(parts[0])
                    except ValueError:
                        pass
    except FileNotFoundError:
        pass
    if total > 20000:
        _compact_sessions()
    return len(active)


def _compact_sessions() -> None:
    # Truncate expired entries from the sessions file....
    cutoff = _time.time() - _ACTIVE_WINDOW
    try:
        with open(_SESSION_FILE, "r") as f:
            lines = f.readlines()
        fresh = [
            l for l in lines
            if len(l.split()) == 2 and _safe_float(l.split()[1]) >= cutoff
        ]
        with open(_SESSION_FILE, "w") as f:
            f.writelines(fresh)
    except (ValueError, KeyError, TypeError):
        pass


def _safe_float(s: str) -> float:
    try:
        return float(s)
    except ValueError:
        return 0.0

# In-memory caches
ANALYSIS_CACHE_SIZE = 256
try:
    TILE_CACHE_SIZE = int(os.environ.get("TILE_CACHE_SIZE", 512))  # configurable via env variable
except (ValueError, TypeError):
    TILE_CACHE_SIZE = 512
TILE_CACHE_SIZE = max(1, TILE_CACHE_SIZE)

# Web Mercator tile zoom bounds
MAX_ZOOM_LEVEL = 22

# Spatial tile index: {tile_name: {"bounds": (lon_min, lat_min, lon_max, lat_max), "path": ...}}
TILE_INDEX: Dict[str, Dict] = {}

# Grid-based spatial index for O(1) tile lookup (keyed by integer degree cell)
TILE_GRID: Dict[Tuple[int, int], List[str]] = defaultdict(list)

# WorldPop population raster datasets (support multiple GeoTIFFs for cross-border sampling)
POPULATION_DATASET = None  # legacy single-file support
POPULATION_RASTERS: List[Dict] = []  # each: {"ds": rasterio.DatasetReader, "bounds": (l,b,r,t), "crs": crs}
WATER_MASK_PROVIDER = None


def parse_dem_filename(filename: str) -> Dict:
    """Parse DEM filename like 'DiluviumDEM_N34_00_E118_00.tif' to extract bounds.
    
    Returns dict with:
        - lat_min, lat_max: latitude range in decimal degrees
        - lon_min, lon_max: longitude range in decimal degrees
        - bounds: (lon_min, lat_min, lon_max, lat_max) tuple for rasterio
    
    Returns None if filename doesn't match expected pattern.
    """
    # Pattern: DiluviumDEM_{N|S}DD_MM_{E|W}DDD_MM
    pattern = r'DiluviumDEM_([NS])(\d{2})_(\d{2})_([EW])(\d{3})_(\d{2})'
    match = re.search(pattern, filename)
    
    if not match:
        return {}
    
    lat_hem, lat_deg, lat_min, lon_hem, lon_deg, lon_min = match.groups()
    
    # Convert to decimal degrees
    lat = float(lat_deg) + float(lat_min) / 60.0
    if lat_hem == 'S':
        lat = -lat
    
    lon = float(lon_deg) + float(lon_min) / 60.0
    if lon_hem == 'W':
        lon = -lon
    
    # Each tile is 1 degree x 1 degree
    lat_min_val = lat
    lat_max_val = lat + 1.0
    lon_min_val = lon
    lon_max_val = lon + 1.0
    
    return {
        "lat_min": lat_min_val,
        "lat_max": lat_max_val,
        "lon_min": lon_min_val,
        "lon_max": lon_max_val,
        "bounds": (lon_min_val, lat_min_val, lon_max_val, lat_max_val)
    }


def build_tile_index():
    """Build spatial index of all DEM tiles.

    Sources from DO Spaces if DEM_BUCKET env variable is set (objects under dem/ prefix),
    otherwise scans DATA_DIR on the local filesystem.
    """
    global TILE_INDEX, TILE_GRID
    TILE_INDEX = {}
    TILE_GRID = defaultdict(list)

    if DEM_BUCKET:
        _configure_gdal_spaces()
        file_entries: List[Tuple[str, str]] = [
            (f"/vsis3/{DEM_BUCKET}/{key}", basename)
            for key, basename in _list_bucket_tifs(DEM_BUCKET, prefix="dem/")
        ]
    else:
        file_entries = [
            (os.path.join(DATA_DIR, f), f)
            for f in os.listdir(DATA_DIR)
            if f.lower().endswith((".tif", ".tiff"))
        ]

    for path, filename in file_entries:
        tile_info = parse_dem_filename(filename)
        if tile_info:
            tile_name = os.path.splitext(filename)[0]
            TILE_INDEX[tile_name] = {
                "bounds": tile_info["bounds"],
                "lat_min": tile_info["lat_min"],
                "lat_max": tile_info["lat_max"],
                "lon_min": tile_info["lon_min"],
                "lon_max": tile_info["lon_max"],
                "path": path,
            }
            # Insert into all grid cells this tile overlaps (1° x 1° cells)
            for lat_cell in range(math.floor(tile_info["lat_min"]), math.ceil(tile_info["lat_max"])):
                for lon_cell in range(math.floor(tile_info["lon_min"]), math.ceil(tile_info["lon_max"])):
                    TILE_GRID[(lat_cell, lon_cell)].append(tile_name)

    print(f"Built spatial index with {len(TILE_INDEX)} tiles, {len(TILE_GRID)} grid cells")
    return TILE_INDEX


def load_population_data():
    # Load WorldPop population rasters. Supports single ...
    global POPULATION_DATASET, POPULATION_RASTERS

    POPULATION_RASTERS = []

    # Collect (path, fname) pairs from Spaces bucket or local directory
    if WORLDPOP_BUCKET:
        _configure_gdal_spaces()
        pop_entries: List[Tuple[str, str]] = [
            (f"/vsis3/{WORLDPOP_BUCKET}/{key}", basename)
            for key, basename in _list_bucket_tifs(WORLDPOP_BUCKET, prefix="worldpop/")
        ]
    else:
        local_files = [f for f in os.listdir(POPULATION_DATA_DIR) if f.lower().endswith((".tif", ".tiff"))]
        pop_entries = [(os.path.join(POPULATION_DATA_DIR, f), f) for f in local_files]

    if not pop_entries:
        print(f"ℹ No population GeoTIFFs found (bucket={WORLDPOP_BUCKET or POPULATION_DATA_DIR})")
        print("  Upload worldpop .tif files to the worldpop/ prefix in your Spaces bucket, or place them in Backend/wp_2020/")
        POPULATION_DATASET = None
        return False

    loaded = 0
    for fpath, fname in pop_entries:
        try:
            ds = rasterio.open(fpath)
            b = (ds.bounds.left, ds.bounds.bottom, ds.bounds.right, ds.bounds.top)
            POPULATION_RASTERS.append({"ds": ds, "bounds": b, "crs": ds.crs, "transform": ds.transform, "name": fname})
            loaded += 1
        except Exception as e:
            print(f"✗ Failed to open population raster {fname}: {e}")

    # Backward compatibility: legacy single-file mode (local only)
    single_path = os.path.join(POPULATION_DATA_DIR, "worldpop_2020_1km.tif")
    if not WORLDPOP_BUCKET and os.path.exists(single_path):
        try:
            POPULATION_DATASET = rasterio.open(single_path)
            print(f"✓ Legacy WorldPop loaded: {single_path}")
        except Exception as e:
            print(f"⚠ Failed to load legacy WorldPop: {e}")
            POPULATION_DATASET = None

    print(f"✓ Loaded {loaded} population raster(s)")
    for r in POPULATION_RASTERS[:10]:
        print(f"  - {r['name']} bounds={r['bounds']} crs={r['crs']}")
    return loaded > 0


# Simple health endpoint
@app.get("/health")
def health():
    try:
        tiles = len(TILE_INDEX)
        return {"status": "ok", "tiles_indexed": tiles}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/stats")
def get_stats():
    return {
        "active_users_5m": _read_active_sessions(),
        "tiles_indexed": len(TILE_INDEX),
    }

# Request timing middleware for diagnostics
@app.middleware("http")
async def timing_logger(request, call_next):
    import time
    start = time.perf_counter()
    try:
        response = await call_next(request)
        return response
    finally:
        duration_ms = (time.perf_counter() - start) * 1000.0
        try:
            path = request.url.path
            method = request.method
            client_ip = (
                request.headers.get("x-real-ip")
                or request.headers.get("x-forwarded-for", "").split(",")[0].strip()
                or (request.client.host if request.client else "")
            )
            _record_session(client_ip, path)
            print(f"[API] {method} {path} {client_ip} took {duration_ms:.1f} ms")
        except (ValueError, KeyError, TypeError):
            pass


def find_tiles_in_bbox(lon_min: float, lat_min: float, lon_max: float, lat_max: float, padding_deg: float = 0.0) -> List[str]:
    """Find all DEM tiles that intersect the given bounding box using grid index.

    O(k) where k = number of matching tiles, instead of O(n) scanning all 6000+ tiles.
    """
    results = []
    seen = set()

    lon_min = lon_min - padding_deg
    lat_min = lat_min - padding_deg
    lon_max = lon_max + padding_deg
    lat_max = lat_max + padding_deg

    # Check all grid cells the bbox could overlap (with 1-cell margin for safety)
    lat_start = math.floor(lat_min) - 1
    lat_end = math.floor(lat_max) + 1
    lon_start = math.floor(lon_min) - 1
    lon_end = math.floor(lon_max) + 1

    for lat_cell in range(lat_start, lat_end + 1):
        for lon_cell in range(lon_start, lon_end + 1):
            for tile_name in TILE_GRID.get((lat_cell, lon_cell), []):
                if tile_name in seen:
                    continue
                seen.add(tile_name)
                t = TILE_INDEX[tile_name]
                t_lon_min, t_lat_min, t_lon_max, t_lat_max = t["bounds"]
                # Exact intersection check
                if not (lon_max < t_lon_min or lon_min > t_lon_max or
                        lat_max < t_lat_min or lat_min > t_lat_max):
                    results.append(tile_name)

    return results


@app.get("/tiles/info")
def get_tile_info():
    # Get information about available DEM tiles.
    return {
        "total_tiles": len(TILE_INDEX),
        "coverage": {
            "lat_min": min(t["lat_min"] for t in TILE_INDEX.values()) if TILE_INDEX else None,
            "lat_max": max(t["lat_max"] for t in TILE_INDEX.values()) if TILE_INDEX else None,
            "lon_min": min(t["lon_min"] for t in TILE_INDEX.values()) if TILE_INDEX else None,
            "lon_max": max(t["lon_max"] for t in TILE_INDEX.values()) if TILE_INDEX else None,
        }
    }


@app.get("/debug/tiles_in_bbox")
def debug_tiles_in_bbox(lon_min: float, lat_min: float, lon_max: float, lat_max: float):
    if os.environ.get("DEBUG_MODE") != "true":
        raise HTTPException(status_code=404, detail="Not found")
    tiles = find_tiles_in_bbox(lon_min, lat_min, lon_max, lat_max)
    return {
        "request_bbox": [lon_min, lat_min, lon_max, lat_max],
        "count": len(tiles),
        "tiles": tiles[:50]  # cap for brevity
    }


@app.get("/cities")
def list_cities():
    # Deprecated: city-based model removed. Returns empt...
    return {"cities": []}


# Cached transparent tile (avoid regenerating for every empty/no-dataset tile)
_TRANSPARENT_TILE_PNG = None

def _get_transparent_tile(size: int = 256) -> bytes:
    # Return a cached fully-transparent 256x256 PNG....
    global _TRANSPARENT_TILE_PNG
    if _TRANSPARENT_TILE_PNG is None:
        rgba = np.zeros((size, size, 4), dtype=np.uint8)
        buf = io.BytesIO()
        Image.fromarray(rgba, mode='RGBA').save(buf, format='PNG')
        _TRANSPARENT_TILE_PNG = buf.getvalue()
    return _TRANSPARENT_TILE_PNG


def _keep_boundary_connected_flood(mask: np.ndarray) -> np.ndarray:
    # Keep only flooded pixels connected to the tile bou...
    if not np.any(mask):
        return np.zeros_like(mask, dtype=bool)

    boundary = np.zeros_like(mask, dtype=bool)
    boundary[0, :] = mask[0, :]
    boundary[-1, :] = mask[-1, :]
    boundary[:, 0] |= mask[:, 0]
    boundary[:, -1] |= mask[:, -1]

    if not np.any(boundary):
        return np.zeros_like(mask, dtype=bool)

    return binary_propagation(
        boundary,
        structure=np.ones((3, 3), dtype=bool),
        mask=mask,
    )


def _make_dst_transform(bounds, size: int) -> Affine:
    # Build a north-up affine transform for a bounding b...
    left, bottom, right, top = bounds
    return Affine(
        (right - left) / size, 0.0, left,
        0.0, -(top - bottom) / size, top,
    )



# ---------------------------------------------------------------------------
# Per-pixel water level
#
# A "level" is either a number (a uniform water level in metres, used by the
# legacy ?slr= mode) or a hashable tuple
#   ("scenario", scenario, year, percentile, projection.data_version(), lm)
# that is resolved to a smooth water-level surface. ``lm`` is "off", or the
# loaded GIA grid's version when land motion is added (see land_motion.py). The surface is evaluated on
# a coarse lattice (LATTICE_SEGMENTS cells per 256-px tile) and bilinearly
# upsampled. Lattice nodes sit on tile edges in Web Mercator, so neighbouring
# tiles share edge values and the surface has no seams.
# ---------------------------------------------------------------------------

LATTICE_SEGMENTS = 16
_EARTH_RADIUS_M = 6378137.0

# Flood tiles below this zoom are not rendered: a z4 tile spans ~22 degrees, so
# the overlay is meaningless and the DEM reads touch hundreds of files.
MIN_FLOOD_ZOOM = 5
# DEMs are read at this many samples per output pixel (never finer than their
# native ~1 arc-second), so zoomed-out tiles don't load full-resolution rasters.
DEM_OVERSAMPLE = 2.0


def _mercator_to_lonlat(x: np.ndarray, y: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    lon = np.degrees(x / _EARTH_RADIUS_M)
    lat = np.degrees(2.0 * np.arctan(np.exp(y / _EARTH_RADIUS_M)) - np.pi / 2.0)
    return lon, lat


def _upsample_bilinear(lattice: np.ndarray, out_h: int, out_w: int) -> np.ndarray:
    """Bilinear interpolation of a lattice whose nodes span the output's outer
    edges, sampled at output pixel centres."""
    n_y, n_x = lattice.shape[0] - 1, lattice.shape[1] - 1
    fy = (np.arange(out_h) + 0.5) / out_h * n_y
    fx = (np.arange(out_w) + 0.5) / out_w * n_x
    y0 = np.clip(np.floor(fy).astype(int), 0, n_y - 1)
    x0 = np.clip(np.floor(fx).astype(int), 0, n_x - 1)
    ty = (fy - y0)[:, None]
    tx = (fx - x0)[None, :]
    a = lattice[y0][:, x0]
    b = lattice[y0][:, x0 + 1]
    c = lattice[y0 + 1][:, x0]
    d = lattice[y0 + 1][:, x0 + 1]
    return (a * (1 - ty) * (1 - tx) + b * (1 - ty) * tx + c * ty * (1 - tx) + d * ty * tx)


def _render_bounds(x: int, y: int, z: int, connectivity_mode: str):
    """Web Mercator render bounds, render size factor and matching lon/lat bounds.

    'full' connectivity renders the 3x3 neighbourhood; the lon/lat bounds are
    that neighbourhood exactly (latitudes clamped to Web Mercator's limit).
    """
    wm = mercantile.xy_bounds(x, y, z)
    if connectivity_mode == "full":
        w, h = wm.right - wm.left, wm.top - wm.bottom
        render_bounds = (wm.left - w, wm.bottom - h, wm.right + w, wm.top + h)
    else:
        render_bounds = (wm.left, wm.bottom, wm.right, wm.top)
    (west, east), (south, north) = (
        _mercator_to_lonlat(np.array([render_bounds[0], render_bounds[2]]),
                            np.array([render_bounds[1], render_bounds[3]]))
    )
    lonlat_bounds = (float(west), float(max(south, -85.0511)), float(east), float(min(north, 85.0511)))
    return render_bounds, lonlat_bounds


def _read_resolution(x: int, y: int, z: int, size: int) -> float:
    """Degrees per DEM sample needed for a tile of ``size`` px at zoom ``z``."""
    b = mercantile.bounds(x, y, z)
    deg_per_px = min((b.east - b.west) / size, (b.north - b.south) / size)
    return deg_per_px / DEM_OVERSAMPLE


def _is_uniform_level(level) -> bool:
    return isinstance(level, (int, float, np.floating))


def _level_cache_key(level) -> str:
    if _is_uniform_level(level):
        return f"u{float(level):.3f}"
    _, scenario, year, pct, version, lm = level
    return f"s:{scenario}:{year}:{pct}:{version}:lm-{lm}"


def _land_motion_tag(vlm: bool) -> str:
    """Level-tuple tag: the GIA grid version when land motion is applied, else "off"."""
    return land_motion.version() if (vlm and land_motion.is_loaded()) else "off"


def _scenario_level(scenario: str, year: int, pct: int, vlm: bool) -> tuple:
    return ("scenario", scenario, int(year), int(pct), projection.data_version(), _land_motion_tag(vlm))


def _point_water_level(lat: float, lon: float, scenario: str, year: int, pct: int,
                       vlm: bool) -> Optional[float]:
    """Water level at one point: AR6 novlm, plus land motion when applied."""
    base = projection.resolve_slr(lat, lon, scenario, year, pct)
    if base is None or _land_motion_tag(vlm) == "off":
        return base
    if land_motion.insar_loaded():
        return base + land_motion.breakdown(lat, lon, year)["total_m"]
    return base + float(land_motion.water_level_term(np.array([lat]), np.array([lon]), year)[0])


def _scenario_lattice(level, lons: np.ndarray, lats: np.ndarray) -> Optional[np.ndarray]:
    _, scenario, year, pct, _version, lm = level
    values = projection.sea_level_at(lats, lons, scenario, year, pct)
    if values is None or lm == "off":
        return values
    term = land_motion.water_level_term(lats, lons, year)
    return values if term is None else values + term


def _water_level_mercator(level, bounds_3857, size: int):
    """Water level for a square EPSG:3857 render grid: a scalar for a uniform
    level, else a (size, size) float32 array (row 0 = north)."""
    if _is_uniform_level(level):
        return float(level)
    left, bottom, right, top = bounds_3857
    n = LATTICE_SEGMENTS * max(1, size // 256)
    xs = np.linspace(left, right, n + 1)
    ys = np.linspace(top, bottom, n + 1)
    lon2d, lat2d = _mercator_to_lonlat(*np.meshgrid(xs, ys))
    lattice = _scenario_lattice(level, lon2d, lat2d)
    if lattice is None:
        return 0.0
    return _upsample_bilinear(lattice, size, size).astype(np.float32)


def _uses_insar(level) -> bool:
    return (not _is_uniform_level(level)) and level[5] != "off" and land_motion.insar_loaded()


def _insar_correction(level, insar_files: List[str], read_bounds_4326, read_res: float,
                      dst_transform, dst_crs: str, shape: Tuple[int, int], lon2d: np.ndarray,
                      lat2d: np.ndarray) -> Optional[np.ndarray]:
    """Per-pixel water-level change (m) from blending EGMS radar land motion over the
    GNSS + GIA rate: -(t - DEM epoch) * w * (VLM_insar - VLM_base) / 1000.

    lon2d/lat2d: lattice nodes spanning ``shape`` (for the smooth base rate)."""
    datasets = []
    try:
        for path in insar_files:
            try:
                datasets.append(rasterio.open(path))
            except (OSError, ValueError):
                continue
        if not datasets:
            return None
        native = min(abs(datasets[0].res[0]), abs(datasets[0].res[1]))
        kwargs = dict(bounds=read_bounds_4326, nodata=np.nan, indexes=[1, 2])
        if read_res > native * 1.5:
            kwargs.update(res=read_res, resampling=Resampling.average)
        arr, transform = merge(datasets, **kwargs)
        src_crs = datasets[0].crs
    finally:
        for ds in datasets:
            ds.close()
    vlm_insar = np.full(shape, np.nan, dtype=np.float32)
    weight = np.full(shape, np.nan, dtype=np.float32)
    for band, dst in ((0, vlm_insar), (1, weight)):
        reproject(arr[band], dst, src_transform=transform, src_crs=src_crs, src_nodata=np.nan,
                  dst_transform=dst_transform, dst_crs=dst_crs, dst_nodata=np.nan,
                  resampling=Resampling.bilinear)
    w = np.where(np.isfinite(weight) & np.isfinite(vlm_insar), np.clip(weight, 0.0, 1.0), 0.0)
    if not np.any(w > 0):
        return None
    base = land_motion.rates(lat2d, lon2d)
    if base is None:
        return None
    base_vlm = _upsample_bilinear(base["vlm"], shape[0], shape[1])
    years = level[2] - land_motion.DEM_EPOCH
    delta = np.where(w > 0, np.nan_to_num(vlm_insar) - base_vlm, 0.0)
    return (-years * w * delta / 1000.0).astype(np.float32)


def _insar_adjust_mercator(level, water_level, dem_paths, render_bounds, render_size: int,
                           lonlat_bounds, read_res: float):
    if not _uses_insar(level) or np.isscalar(water_level):
        return water_level
    files = land_motion.insar_files_for(dem_paths)
    if not files:
        return water_level
    left, bottom, right, top = render_bounds
    n = LATTICE_SEGMENTS * max(1, render_size // 256)
    lon2d, lat2d = _mercator_to_lonlat(*np.meshgrid(np.linspace(left, right, n + 1),
                                                    np.linspace(top, bottom, n + 1)))
    corr = _insar_correction(level, files, lonlat_bounds, read_res, _make_dst_transform(render_bounds, render_size),
                             "EPSG:3857", (render_size, render_size), lon2d, lat2d)
    return water_level if corr is None else water_level + corr


def _insar_adjust_lonlat(level, water_level, dem_path: str, bounds_4326, shape: Tuple[int, int]):
    if not _uses_insar(level) or np.isscalar(water_level):
        return water_level
    files = land_motion.insar_files_for([dem_path])
    if not files:
        return water_level
    from rasterio.transform import from_bounds as _from_bounds
    left, bottom, right, top = bounds_4326
    lon2d, lat2d = np.meshgrid(np.linspace(left, right, LATTICE_SEGMENTS + 1),
                               np.linspace(top, bottom, LATTICE_SEGMENTS + 1))
    corr = _insar_correction(level, files, bounds_4326, 0.0,
                             _from_bounds(left, bottom, right, top, shape[1], shape[0]), "EPSG:4326",
                             shape, lon2d, lat2d)
    return water_level if corr is None else water_level + corr


def _water_level_lonlat(level, bounds_4326, shape: Tuple[int, int]):
    """Water level for an EPSG:4326 raster window of ``shape`` (rows, cols):
    a scalar for a uniform level, else an array of that shape."""
    if _is_uniform_level(level):
        return float(level)
    left, bottom, right, top = bounds_4326
    lons = np.linspace(left, right, LATTICE_SEGMENTS + 1)
    lats = np.linspace(top, bottom, LATTICE_SEGMENTS + 1)
    lon2d, lat2d = np.meshgrid(lons, lats)
    lattice = _scenario_lattice(level, lon2d, lat2d)
    if lattice is None:
        return 0.0
    return _upsample_bilinear(lattice, shape[0], shape[1]).astype(np.float32)


@lru_cache(maxsize=TILE_CACHE_SIZE)
def render_tile_png_multi_cached(tile_paths_tuple: Tuple[str, ...], slr_meters: float, z: int, x: int, y: int, size: int = 256, connectivity_mode: str = "boundary", water_mask_mode: str = "none") -> bytes:
    # Cached wrapper for render_tile_png_multi. Uses tup...
    return render_tile_png_multi(
        list(tile_paths_tuple),
        slr_meters,
        z,
        x,
        y,
        size,
        connectivity_mode=connectivity_mode,
        water_mask_mode=water_mask_mode,
    )

def render_tile_png_multi(tile_paths: List[str], slr_meters, z: int, x: int, y: int, size: int = 256, connectivity_mode: str = "boundary", water_mask_mode: str = "none") -> bytes:
    """Render a flood overlay PNG tile using windowed DEM reads.

    Uses windowed reads to only load the portion of each DEM that intersects
    the requested map tile, dramatically reducing I/O and memory usage.

    ``slr_meters`` is a water level: a number (uniform level) or a scenario
    tuple resolved to a per-pixel surface (see _water_level_mercator).
    A pixel floods where its elevation is below the water level and the
    water level there is above zero.
    """
    if not tile_paths or z < MIN_FLOOD_ZOOM:
        return _get_transparent_tile(size)
    if _is_uniform_level(slr_meters) and slr_meters <= 0:
        return _get_transparent_tile(size)

    if connectivity_mode not in {"boundary", "none", "full"}:
        raise ValueError(f"Invalid connectivity mode: {connectivity_mode}")
    if water_mask_mode not in {"none", "raster"}:
        raise ValueError(f"Invalid water mask mode: {water_mask_mode}")

    # Output grid in Web Mercator; DEM reads over the matching lon/lat bounds at
    # a resolution tied to the output pixel size (see DEM_OVERSAMPLE).
    render_size = size * 3 if connectivity_mode == "full" else size
    render_bounds, lonlat_bounds = _render_bounds(x, y, z, connectivity_mode)
    read_res = _read_resolution(x, y, z, size)

    water_level = _water_level_mercator(slr_meters, render_bounds, render_size)
    water_level = _insar_adjust_mercator(slr_meters, water_level, tile_paths, render_bounds, render_size,
                                         lonlat_bounds, read_res)
    if np.all(np.asarray(water_level) <= 0):
        return _get_transparent_tile(size)

    try:
        if len(tile_paths) == 1:
            # Single DEM tile: windowed read of just the intersecting region
            with rasterio.open(tile_paths[0]) as src:
                left = max(lonlat_bounds[0], src.bounds.left)
                right = min(lonlat_bounds[2], src.bounds.right)
                bottom = max(lonlat_bounds[1], src.bounds.bottom)
                top = min(lonlat_bounds[3], src.bounds.top)

                if left >= right or bottom >= top:
                    return _get_transparent_tile(size)

                window = from_bounds(left, bottom, right, top, transform=src.transform)
                native = min(abs(src.res[0]), abs(src.res[1]))
                if read_res > native * 1.5:
                    out_w = max(1, int(math.ceil(window.width * native / read_res)))
                    out_h = max(1, int(math.ceil(window.height * native / read_res)))
                    mosaic_arr = src.read(1, window=window, out_shape=(out_h, out_w),
                                          resampling=Resampling.bilinear)
                    mosaic_transform = src.window_transform(window) * Affine.scale(
                        window.width / out_w, window.height / out_h)
                else:
                    mosaic_arr = src.read(1, window=window)
                    mosaic_transform = src.window_transform(window)
                nodata = src.nodata
                src_crs = src.crs
        else:
            # Multiple DEM tiles: merge over the requested bounds. In full mode the
            # bounds are expanded to the surrounding 3x3 neighborhood so connectivity
            # can propagate across seams before we crop back to the center tile.
            datasets = []
            try:
                for path in tile_paths:
                    try:
                        datasets.append(rasterio.open(path))
                    except (ValueError, KeyError, TypeError):
                        continue
                if not datasets:
                    return _get_transparent_tile(size)

                # Fill gaps between DEMs with NaN. DiluviumDEM has no nodata tag,
                # so merge would otherwise fill uncovered area (e.g. inland where
                # only stub DEM files exist) with 0.0 — which is below any positive
                # SLR and renders as solid flooded blocks at low zoom.
                merge_bounds = lonlat_bounds
                native = min(min(abs(d.res[0]), abs(d.res[1])) for d in datasets)
                if read_res > native * 1.5:
                    mosaic_arr, mosaic_transform = merge(datasets, bounds=merge_bounds, nodata=np.nan,
                                                         res=read_res, resampling=Resampling.bilinear)
                else:
                    mosaic_arr, mosaic_transform = merge(datasets, bounds=merge_bounds, nodata=np.nan)
                mosaic_arr = mosaic_arr[0]  # merge returns (bands, h, w)
                nodata = np.nan
                src_crs = datasets[0].crs
            finally:
                for ds in datasets:
                    try:
                        ds.close()
                    except (ValueError, KeyError, TypeError):
                        pass

        # Reproject windowed source to EPSG:3857 output grid.
        # dst_arr initialised to NaN so any destination pixel not written by
        # the warp (outside source coverage) is correctly treated as no-dataset.
        dst_transform = _make_dst_transform(render_bounds, render_size)
        dst_arr = np.full((render_size, render_size), np.nan, dtype=np.float32)

        reproject(
            source=mosaic_arr,
            destination=dst_arr,
            src_transform=mosaic_transform,
            src_crs=src_crs,
            src_nodata=nodata if nodata is not None else None,
            dst_transform=dst_transform,
            dst_crs='EPSG:3857',
            dst_nodata=np.nan,
            resampling=Resampling.bilinear  # bilinear gives smooth elevation at seams
        )

        del mosaic_arr

        # Compute flood mask and keep only boundary-connected flooding.
        finite = np.isfinite(dst_arr)
        flooded = finite & (dst_arr < water_level) & (np.asarray(water_level) > 0)
        del dst_arr

        if water_mask_mode != "none" and WATER_MASK_PROVIDER is not None:
            try:
                water_mask_arr = WATER_MASK_PROVIDER.mask_for_bounds(
                    lonlat_bounds,
                    flooded.shape,
                    dst_transform,
                    "EPSG:3857",
                )
                if water_mask_arr is not None:
                    flooded &= water_mask_arr
            except Exception:
                logger.warning("Water mask application failed; continuing without mask", exc_info=True)

        if connectivity_mode != "none":
            flooded = _keep_boundary_connected_flood(flooded)

        if connectivity_mode == "full":
            start = size
            end = start + size
            flooded = flooded[start:end, start:end]

        if not np.any(flooded):
            return _get_transparent_tile(size)

        rgba = np.zeros((size, size, 4), dtype=np.uint8)
        rgba[flooded] = [0, 0, 255, 160]

        buf = io.BytesIO()
        Image.fromarray(rgba, mode='RGBA').save(buf, format='PNG')
        return buf.getvalue()

    except Exception as e:
        logger.error("Tile render error z=%s x=%s y=%s: %s", z, x, y, e, exc_info=True)
        return _get_transparent_tile(size)


@app.get("/tiles/{z}/{x}/{y}")
def get_tile(z: int, x: int, y: int,
             slr: Optional[float] = None,
             scenario: Optional[str] = None,
             year: Optional[int] = None,
             pct: int = 50,
             connectivity: str = "boundary",
             water_mask: str = "none",
             vlm: bool = True):
    """Return a PNG flood overlay tile for z/x/y.

    Two modes:
      - Legacy: ?slr=1.0 (a uniform water level; no land motion)
      - Scenario: ?scenario=ssp245&year=2100&pct=50 (per-pixel IPCC AR6 novlm
        level, plus land motion (GNSS + GIA) unless ?vlm=false or no GIA grid is loaded)
    """
    # Validate tile coordinates
    if z < 0 or z > MAX_ZOOM_LEVEL:
        raise HTTPException(status_code=400, detail=f"Invalid zoom level {z}; must be 0-{MAX_ZOOM_LEVEL}")
    max_xy = (1 << z) - 1
    if x < 0 or x > max_xy or y < 0 or y > max_xy:
        raise HTTPException(status_code=400, detail=f"Tile x/y out of range for zoom {z}")

    b = mercantile.bounds(x, y, z)

    if connectivity not in {"boundary", "none", "full"}:
        raise HTTPException(status_code=400, detail="Invalid connectivity mode")
    if water_mask not in {"none", "raster"}:
        raise HTTPException(status_code=400, detail="Invalid water mask mode")

    # Resolve the water level: uniform for ?slr=, a per-pixel surface for scenarios.
    # slr_meters is the value at the tile centre, reported in X-Effective-SLR.
    if slr is not None:
        slr_meters = slr
        level = round(float(slr), 3)
    elif scenario and year:
        center_lat = (b.south + b.north) / 2
        center_lon = (b.west + b.east) / 2
        center_value = _point_water_level(center_lat, center_lon, scenario, year, pct, vlm)
        if center_value is None:  # unknown scenario or percentile
            slr_meters, level = 0.0, 0.0
        else:
            slr_meters = center_value
            level = _scenario_level(scenario, year, pct, vlm)
    else:
        slr_meters = 1.0  # default fallback
        level = 1.0

    _, (lb_w, lb_s, lb_e, lb_n) = _render_bounds(x, y, z, connectivity)
    tile_names = [] if z < MIN_FLOOD_ZOOM else find_tiles_in_bbox(lb_w, lb_s, lb_e, lb_n)
    tile_paths = [TILE_INDEX[name]["path"] for name in tile_names if name in TILE_INDEX]

    # L2 cache: Redis (shared across workers, survives restarts)
    _r = _get_redis()
    _rkey = f"tile:{z}:{x}:{y}:{_level_cache_key(level)}:{connectivity}:{water_mask}"
    if _r is not None:
        try:
            _cached = _r.get(_rkey)
            if _cached:
                return Response(
                    content=_cached,
                    media_type="image/png",
                    headers={
                        "Cache-Control": "public, max-age=3600",
                        "X-Tiles-Used": str(len(tile_paths)),
                        "X-Effective-SLR": f"{slr_meters:.3f}",
                        "X-Cache": "HIT",
                    },
                )
        except (ValueError, KeyError, TypeError):
            pass

    try:
        png_bytes = render_tile_png_multi_cached(tuple(tile_paths), level, z, x, y, 256, connectivity, water_mask)
        if _r is not None:
            try:
                _r.setex(_rkey, 3600, png_bytes)
            except (ValueError, KeyError, TypeError):
                pass
        return Response(
            content=png_bytes,
            media_type="image/png",
            headers={
                "Cache-Control": "public, max-age=3600",
                "X-Tiles-Used": str(len(tile_paths)),
                "X-Effective-SLR": f"{slr_meters:.3f}",
            },
        )
    except Exception as e:
        logger.error("Tile endpoint error z=%s x=%s y=%s: %s", z, x, y, e, exc_info=True)
        raise HTTPException(status_code=500, detail="Tile rendering failed")


@app.get("/analyze_region")
def analyze_region(
    lon_min: float = Query(..., ge=-180.0, le=180.0),
    lon_max: float = Query(..., ge=-180.0, le=180.0),
    lat_min: float = Query(..., ge=-90.0, le=90.0),
    lat_max: float = Query(..., ge=-90.0, le=90.0),
    slr: Optional[float] = Query(None, ge=-5.0, le=100.0),
    scenario: Optional[str] = None,
    year: Optional[int] = Query(None, ge=2020, le=2200),
    pct: int = Query(50, ge=1, le=99),
    sample_limit: int = Query(100, ge=1, le=10000),
    vlm: bool = True,
):
    """Analyze a geographic region for flood risk with SLR.

    Two modes:
      - Legacy: ?slr=1.0
      - Scenario: ?scenario=ssp245&year=2100&pct=50 (resolved from IPCC AR6)
    """
    # Resolve effective SLR for the region center
    center_lat = (lat_min + lat_max) / 2
    center_lon = (lon_min + lon_max) / 2

    # effective_slr is the value at the region centre (reported as "slr");
    # flooding uses a per-pixel water level in scenario mode.
    if slr is not None:
        effective_slr = slr
        level = float(slr)
    elif scenario and year:
        center_value = _point_water_level(center_lat, center_lon, scenario, year, pct, vlm)
        effective_slr = center_value or 0.0
        level = 0.0 if center_value is None else _scenario_level(scenario, year, pct, vlm)
    else:
        effective_slr = 1.0
        level = 1.0

    tile_names = find_tiles_in_bbox(lon_min, lat_min, lon_max, lat_max)

    if not tile_names:
        raise HTTPException(status_code=404, detail="No DEM dataset available for this region")

    tile_paths = [TILE_INDEX[name]["path"] for name in tile_names]

    try:
        if _is_uniform_level(level) and level <= 0:
            return {
                "bbox": {
                    "lon_min": lon_min,
                    "lat_min": lat_min,
                    "lon_max": lon_max,
                    "lat_max": lat_max
                },
                "slr": float(effective_slr),
                "tiles_used": tile_names,
                "crs": "EPSG:4326",
                "elevation_min": None,
                "elevation_max": None,
                "elevation_mean": None,
                "flooded_count": 0,
                "total_valid": 0,
                "flood_ratio": 0.0,
                "flooded_pixels": [],
                "estimated_population_affected": 0,
            }
        # Iterate tiles and read only intersecting windows
        elev_min = None
        elev_max = None
        elev_sum = 0.0
        valid_count = 0
        flooded_count = 0
        flooded_pixels = []
        population_affected = 0.0
        has_pop_data = bool(POPULATION_RASTERS) or POPULATION_DATASET is not None

        # Pre-filter population rasters to those intersecting the request bbox
        bbox_pop_rasters = []
        if has_pop_data:
            for r in POPULATION_RASTERS:
                pl, pb, pr, pt = r["bounds"]
                if not (lon_max < pl or lon_min > pr or lat_max < pb or lat_min > pt):
                    bbox_pop_rasters.append(r)

        for path in tile_paths:
            try:
                with rasterio.open(path) as src:
                    # Intersect with requested bbox (EPSG:4326)
                    ds_left, ds_bottom, ds_right, ds_top = src.bounds.left, src.bounds.bottom, src.bounds.right, src.bounds.top
                    left = max(lon_min, ds_left)
                    right = min(lon_max, ds_right)
                    bottom = max(lat_min, ds_bottom)
                    top = min(lat_max, ds_top)
                    if left >= right or bottom >= top:
                        continue
                    window = from_bounds(left, bottom, right, top, transform=src.transform)
                    arr = src.read(1, window=window)
                    nodata = src.nodata

                    finite = np.isfinite(arr)
                    if nodata is not None:
                        finite &= arr != nodata
                    if not np.any(finite):
                        continue

                    # Stats aggregation
                    vals = arr[finite]
                    cur_min = float(np.nanmin(vals))
                    cur_max = float(np.nanmax(vals))
                    cur_sum = float(np.nansum(vals))
                    cur_count = int(vals.size)
                    elev_min = cur_min if elev_min is None else min(elev_min, cur_min)
                    elev_max = cur_max if elev_max is None else max(elev_max, cur_max)
                    elev_sum += cur_sum
                    valid_count += cur_count

                    # Flood mask, constrained to boundary-connected regions.
                    win_bounds = rasterio.windows.bounds(window, src.transform)
                    water_level = _water_level_lonlat(level, win_bounds, arr.shape)
                    water_level = _insar_adjust_lonlat(level, water_level, src.name, win_bounds, arr.shape)
                    flooded = finite & (arr < water_level) & (np.asarray(water_level) > 0)
                    flooded = _keep_boundary_connected_flood(flooded)
                    flooded_count += int(np.sum(flooded))

                    # Population: iterate at WorldPop resolution (~1km)
                    # For each populated WorldPop pixel in this DEM window,
                    # check if the DEM says it's flooded at that location.
                    if np.any(flooded) and bbox_pop_rasters:
                        win_transform = src.window_transform(window)
                        for r in bbox_pop_rasters:
                            pl, pb, pr, pt = r["bounds"]
                            il = max(left, pl)
                            ir = min(right, pr)
                            ib = max(bottom, pb)
                            it = min(top, pt)
                            if il >= ir or ib >= it:
                                continue
                            try:
                                pop_win = from_bounds(il, ib, ir, it, transform=r["transform"])
                                pop_arr = r["ds"].read(1, window=pop_win)
                            except (ValueError, KeyError, TypeError):
                                continue
                            populated = np.isfinite(pop_arr) & (pop_arr > 0)
                            prows, pcols = np.where(populated)
                            if len(prows) == 0:
                                continue
                            # Global row/col for coordinate lookup
                            g_rows = prows + int(round(pop_win.row_off))
                            g_cols = pcols + int(round(pop_win.col_off))
                            # Geographic coordinates of pop pixel centers
                            pxs, pys = xy(r["transform"], g_rows.tolist(), g_cols.tolist())
                            # Convert to DEM window row/col
                            d_rows, d_cols = rowcol(win_transform, pxs, pys)
                            d_rows = np.array(d_rows)
                            d_cols = np.array(d_cols)
                            # Filter to valid DEM indices
                            valid_dem = (d_rows >= 0) & (d_rows < arr.shape[0]) & \
                                        (d_cols >= 0) & (d_cols < arr.shape[1])
                            if not np.any(valid_dem):
                                continue
                            # Check flood status at each pop pixel center
                            vr = d_rows[valid_dem].astype(int)
                            vc = d_cols[valid_dem].astype(int)
                            is_flood = flooded[vr, vc]
                            # Sum population of flooded pop pixels
                            pop_vals = pop_arr[prows[valid_dem], pcols[valid_dem]]
                            population_affected += float(pop_vals[is_flood].sum())

                    # Heuristic fallback when no WorldPop dataset (vectorized)
                    if not has_pop_data and np.any(flooded):
                        flooded_vals = arr[flooded]
                        pixel_area_km2 = 0.0009
                        densities = np.where(flooded_vals < 10.0, 500,
                                    np.where(flooded_vals < 50.0, 200, 50))
                        population_affected += float(np.sum(densities)) * pixel_area_km2

                    # Sample flooded pixels for visualization
                    if len(flooded_pixels) < sample_limit and np.any(flooded):
                        rows, cols = np.where(flooded)
                        remaining = sample_limit - len(flooded_pixels)
                        sample_n = min(remaining, rows.size)
                        if sample_n > 0:
                            idx = np.random.choice(rows.size, sample_n, replace=False)
                            rows_sample = rows[idx]
                            cols_sample = cols[idx]
                            for r, c in zip(rows_sample, cols_sample):
                                x, y = src.transform * (int(c + window.col_off), int(r + window.row_off))
                                flooded_pixels.append({
                                    "x": float(x),
                                    "y": float(y)
                                })
            except (ValueError, KeyError, TypeError):
                continue

        total_valid = valid_count
        elev_mean = (elev_sum / total_valid) if total_valid else None
        ratio = (flooded_count / total_valid) if total_valid else 0.0

        return {
            "bbox": {
                "lon_min": lon_min,
                "lat_min": lat_min,
                "lon_max": lon_max,
                "lat_max": lat_max
            },
            "slr": float(effective_slr),
            "scenario": scenario,
            "year": year,
            "percentile": pct,
            "land_motion_applied": (not _is_uniform_level(level)) and level[5] != "off",
            "tiles_used": tile_names,
            "crs": "EPSG:4326",
            "elevation_min": elev_min,
            "elevation_max": elev_max,
            "elevation_mean": elev_mean,
            "flooded_count": flooded_count,
            "total_valid": total_valid,
            "flood_ratio": ratio,
            "flooded_pixels": flooded_pixels,
            "estimated_population_affected": int(population_affected),
        }

    except Exception as e:
        logger.error("Analysis error: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="Analysis failed")






@lru_cache(maxsize=ANALYSIS_CACHE_SIZE)
def _compute_analysis_cached(dem_path: str, slr: float, sample_limit: int, include_points_int: int):
    # Cached analysis computation (include_points as int...
    include_points = bool(include_points_int)
    
    try:
        with rasterio.open(dem_path) as src:
            elev = src.read(1)
            nodata = src.nodata
            transform = src.transform
            crs = src.crs

            # Valid mask
            finite = np.isfinite(elev)
            if nodata is not None:
                finite &= elev != nodata
            valid = finite

            # Elevation stats
            if np.any(valid):
                elev_valid = elev[valid]
                elev_min = float(np.nanmin(elev_valid))
                elev_max = float(np.nanmax(elev_valid))
                elev_mean = float(np.nanmean(elev_valid))
            else:
                elev_min = elev_max = elev_mean = None

            flooded = np.logical_and(valid, elev < float(slr))
            flooded = _keep_boundary_connected_flood(flooded)
            flooded_count = int(np.sum(flooded))
            total_valid = int(np.sum(valid))
            ratio = (flooded_count / total_valid) if total_valid else 0.0

            # Sample flooded pixels if requested
            flooded_pixels = []
            if include_points and flooded_count > 0:
                rows, cols = np.where(flooded)
                sample_n = min(sample_limit, rows.size)
                if sample_n > 0:
                    idx = np.random.choice(rows.size, sample_n, replace=False)
                    rows = rows[idx]
                    cols = cols[idx]
                    for r, c in zip(rows, cols):
                        x, y = transform * (int(c), int(r))
                        flooded_pixels.append({
                            "row": int(r),
                            "col": int(c),
                            "x": float(x),
                            "y": float(y)
                        })

            return {
                "crs": str(crs) if crs else None,
                "elevation_min": elev_min,
                "elevation_max": elev_max,
                "elevation_mean": elev_mean,
                "flooded_count": flooded_count,
                "total_valid": total_valid,
                "flood_ratio": ratio,
                "flooded_pixels": flooded_pixels,
            }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Analysis error: {e}")


@app.get("/analyze")
def analyze(city: str, slr: float, sample_limit: int = 500, include_points: bool = True):
    """
    Analyze DEM for a given city and sea-level-rise (meters).
    Returns a lightweight JSON with indices of flooded pixels (sampled) and summary stats.
    
    Args:
        city: Name of the DEM file (without extension).
        slr: Sea level rise in meters.
        sample_limit: Maximum number of flooded pixels to sample (default 500).
        include_points: Whether to include flooded_pixels array (default True).
    """
    dem_file = None
    base_dir = os.path.realpath(DATA_DIR)
    for ext in (".tif", ".tiff"):
        candidate = os.path.realpath(os.path.join(base_dir, f"{city}{ext}"))
        if os.path.commonpath([base_dir, candidate]) != base_dir:
            continue
        if os.path.exists(candidate):
            dem_file = candidate
            break
    if not dem_file:
        raise HTTPException(status_code=404, detail=f"City '{city}' not found")

    output = _compute_analysis_cached(dem_file, float(slr), sample_limit, int(include_points))
    output["city"] = city
    output["slr"] = float(slr)
    return output


@app.get("/resolve_slr")
def resolve_slr_endpoint(lat: float, lon: float, scenario: str,
                         year: int, pct: int = 50, vlm: bool = True):
    """Resolve the water level for a location under a given scenario.

    ``slr_meters`` is the AR6 regional *novlm* projection plus, unless
    ``vlm=false`` or no GIA grid is loaded, land motion: the GIA sea-surface
    change since 2005 minus vertical land motion since the DEM epoch (2013),
    from GNSS stations on top of the GIA model where stations are near, the
    GIA model alone elsewhere. ``components`` gives each term,
    ``land_motion_source`` which source dominates here and
    ``land_motion_flags`` any caveats. ``includes_vlm`` describes the AR6
    product itself (False: AR6's own VLM term is not in it).
    """
    base_slr = projection.resolve_slr(lat, lon, scenario, year, pct)
    if base_slr is None:
        raise HTTPException(status_code=400,
                            detail=f"Invalid scenario '{scenario}' or percentile {pct}")

    applied = _land_motion_tag(vlm) != "off"
    components: Dict[str, Any] = {"ar6_novlm_m": round(base_slr, 4)}
    total = base_slr
    flags: List[str] = []
    source = None
    if applied:
        parts = land_motion.breakdown(lat, lon, year)
        flags = parts.pop("flags")
        source = parts["vlm_source"]
        components.update(parts)
        total = base_slr + parts["gia_sea_surface_m"] + parts["land_motion_m"]
    lm_info = land_motion.get_info()

    return {
        "slr_meters": round(total, 4),
        "projection_source": "regional" if projection.is_loaded() else "global_mean",
        "projection_product": projection.get_product_info()["product"],
        "includes_vlm": projection.get_product_info()["includes_vlm"],
        "land_motion_applied": applied,
        "land_motion_available": lm_info["loaded"],
        "land_motion_source": source,
        "land_motion_flags": flags,
        "components": components,
        "scenario": scenario,
        "year": year,
        "percentile": pct,
        "lat": lat,
        "lon": lon,
    }


@app.get("/projection_info")
def projection_info(lat: Optional[float] = None, lon: Optional[float] = None):
    # Return available scenario metadata, optionally wit...
    info = projection.get_available_info()
    info["land_motion"] = land_motion.get_info()

    if lat is not None and lon is not None:
        info["projection_at"] = projection.get_projection_at(lat, lon)

    return info
