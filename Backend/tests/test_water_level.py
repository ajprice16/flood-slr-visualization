"""Phase 1: per-pixel water level.

The water level is a smooth surface instead of one value per tile. These tests
check that (1) single-point values are unchanged from the original scalar
algorithm, (2) the surface is continuous across tile edges, (3) the 3x3 'full'
connectivity mode sees the same surface as a single tile, and (4) rendering and
region analysis flood only where the local water level exceeds the ground.
"""

import io
import json
import os
import sys
from collections import defaultdict

import mercantile
import numpy as np
import pytest

BACKEND_DIR = os.path.dirname(os.path.dirname(__file__))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import projection


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _reference_resolve(data, lat, lon, scenario, year, pct):
    """The pre-Phase-1 scalar algorithm, kept verbatim as a reference."""
    from scipy.spatial import cKDTree
    pts = np.array(data["grid_points"])
    tree = cKDTree(np.radians(pts))
    years = data["years"]
    k = min(4, len(pts))
    dists, idxs = tree.query(np.radians([lat, lon]), k=k)
    dists, idxs = np.atleast_1d(dists), np.atleast_1d(idxs)
    max_d = np.radians(5.0)
    if dists[0] > max_d:
        return projection._resolve_global_mean(scenario, year, pct)
    vals = data["values"][scenario][str(pct)]
    tw = wv = 0.0
    for d, i in zip(dists, idxs):
        if d > max_d:
            continue
        w = 1.0 / max(float(d), 1e-10)
        wv += w * projection._interpolate_years(vals[int(i)], years, year)
        tw += w
    return wv / tw if tw else projection._resolve_global_mean(scenario, year, pct)


def _write_projection(tmp_path, points, values_by_point, years=(2020, 2100, 2150)):
    """values_by_point: per point, a list of values over ``years`` (same for all scenarios/pcts)."""
    data = {
        "source": {"product": "test", "includes_vlm": False, "md5": "0123456789abcdef"},
        "grid_points": [list(p) for p in points],
        "scenarios": projection.SCENARIOS,
        "years": list(years),
        "percentiles": [5, 50, 95],
        "values": {s: {p: [list(v) for v in values_by_point] for p in ("5", "50", "95")}
                   for s in projection.SCENARIOS},
    }
    path = tmp_path / "proj.json"
    path.write_text(json.dumps(data))
    return str(path), data


@pytest.fixture
def reset_projection():
    yield
    projection._projection_data = None
    projection._kdtree = None
    projection._source_meta = None
    projection._dropped_on_load = 0
    projection._values_np = {}
    projection._years_np = None
    projection._year_slice.cache_clear()
    projection.resolve_slr.cache_clear()


@pytest.fixture
def east_west_gradient(tmp_path, reset_projection):
    """Two locations either side of Tokyo Bay: 1.0 m to the west, 0.02 m to the east.
    (Not exactly 0: a location that is 0.0 everywhere is dropped as a fill artefact.)"""
    path, data = _write_projection(tmp_path, [(35.5, 138.0), (35.5, 141.0)],
                                   [[1.0, 1.0, 1.0], [0.02, 0.02, 0.02]])
    assert projection.load_projections(path)
    return data


# ---------------------------------------------------------------------------
# projection.sea_level_at
# ---------------------------------------------------------------------------

class TestSeaLevelAt:
    def test_matches_original_scalar_algorithm(self, tmp_path, reset_projection):
        rng = np.random.default_rng(0)
        pts = np.column_stack([rng.uniform(20, 50, 60), rng.uniform(-100, -60, 60)])
        vals = rng.uniform(-0.2, 1.5, (60, 3)).round(4)
        path, data = _write_projection(tmp_path, pts, vals)
        assert projection.load_projections(path)
        q_lat = rng.uniform(18, 52, 200)
        q_lon = rng.uniform(-105, -55, 200)
        got = projection.sea_level_at(q_lat, q_lon, "ssp245", 2075, 50)
        for la, lo, g in zip(q_lat, q_lon, got):
            assert g == pytest.approx(_reference_resolve(data, la, lo, "ssp245", 2075, 50), abs=1e-12)
            assert projection.resolve_slr(float(la), float(lo), "ssp245", 2075, 50) == pytest.approx(g, abs=1e-12)

    def test_far_points_use_global_mean(self, east_west_gradient):
        out = projection.sea_level_at(np.array([-40.0]), np.array([0.0]), "ssp245", 2100, 50)
        assert out[0] == pytest.approx(projection._resolve_global_mean("ssp245", 2100, 50))

    def test_preserves_shape(self, east_west_gradient):
        lat2d, lon2d = np.meshgrid(np.linspace(35, 36, 5), np.linspace(139, 140, 7), indexing="ij")
        assert projection.sea_level_at(lat2d, lon2d, "ssp245", 2100, 50).shape == (5, 7)

    def test_invalid_scenario_or_percentile(self, east_west_gradient):
        assert projection.sea_level_at(np.array([35.5]), np.array([139.5]), "rcp85", 2100, 50) is None
        assert projection.sea_level_at(np.array([35.5]), np.array([139.5]), "ssp245", 2100, 33) is None

    def test_without_regional_data_is_global_mean(self, reset_projection):
        out = projection.sea_level_at(np.zeros((2, 3)), np.zeros((2, 3)), "ssp585", 2100, 95)
        assert np.allclose(out, projection._resolve_global_mean("ssp585", 2100, 95))

    def test_data_version_changes_with_data(self, east_west_gradient):
        assert projection.data_version() == "01234567-2"


# ---------------------------------------------------------------------------
# main: surface construction
# ---------------------------------------------------------------------------

@pytest.fixture
def app_module(test_client):
    _, module = test_client
    return module


def _level(year=2100):
    return ("scenario", "ssp245", year, 50, projection.data_version(), "off")


class TestWaterLevelSurface:
    def test_upsample_reproduces_linear_field(self, app_module):
        ys, xs = np.meshgrid(np.arange(17.0), np.arange(17.0), indexing="ij")
        lattice = 2.0 * xs - 0.5 * ys
        out = app_module._upsample_bilinear(lattice, 256, 256)
        centres = (np.arange(256) + 0.5) / 256 * 16
        expected = 2.0 * centres[None, :] - 0.5 * centres[:, None]
        assert np.allclose(out, expected)

    def test_uniform_level_is_scalar(self, app_module):
        assert app_module._water_level_mercator(1.25, (0, 0, 1, 1), 256) == 1.25

    def test_no_seam_between_neighbouring_tiles(self, app_module, east_west_gradient):
        t = mercantile.tile(139.5, 35.5, 8)
        a = mercantile.xy_bounds(t.x, t.y, t.z)
        b = mercantile.xy_bounds(t.x + 1, t.y, t.z)
        sa = app_module._water_level_mercator(_level(), (a.left, a.bottom, a.right, a.top), 256)
        sb = app_module._water_level_mercator(_level(), (b.left, b.bottom, b.right, b.top), 256)
        seam_step = np.abs(sb[:, 0] - sa[:, -1]).max()
        inner_step = np.abs(np.diff(sa, axis=1)).max()
        assert inner_step > 0  # the field really varies here
        assert seam_step <= inner_step * 1.05

    def test_full_mode_centre_matches_single_tile(self, app_module, east_west_gradient):
        t = mercantile.tile(139.5, 35.5, 8)
        wm = mercantile.xy_bounds(t.x, t.y, t.z)
        w, h = wm.right - wm.left, wm.top - wm.bottom
        single = app_module._water_level_mercator(_level(), (wm.left, wm.bottom, wm.right, wm.top), 256)
        full = app_module._water_level_mercator(
            _level(), (wm.left - w, wm.bottom - h, wm.right + w, wm.top + h), 768)
        assert np.allclose(full[256:512, 256:512], single, atol=1e-6)

    def test_surface_agrees_with_point_values(self, app_module, east_west_gradient):
        t = mercantile.tile(139.5, 35.5, 8)
        wm = mercantile.xy_bounds(t.x, t.y, t.z)
        s = app_module._water_level_mercator(_level(), (wm.left, wm.bottom, wm.right, wm.top), 256)
        # Pixel (128, 128)'s centre, converted back to lon/lat
        px = wm.left + (128 + 0.5) / 256 * (wm.right - wm.left)
        py = wm.top - (128 + 0.5) / 256 * (wm.top - wm.bottom)
        lon, lat = app_module._mercator_to_lonlat(np.array(px), np.array(py))
        assert s[128, 128] == pytest.approx(projection.resolve_slr(float(lat), float(lon), "ssp245", 2100, 50), abs=2e-3)

    def test_cache_keys_distinguish_levels(self, app_module, east_west_gradient):
        assert app_module._level_cache_key(1.0) == "u1.000"
        assert app_module._level_cache_key(_level(2100)) != app_module._level_cache_key(_level(2050))


# ---------------------------------------------------------------------------
# main: rendering and analysis use the per-pixel level
# ---------------------------------------------------------------------------

def _dem_bytes(arr, west, south, east, north):
    import rasterio
    from rasterio.transform import from_bounds
    buf = io.BytesIO()
    with rasterio.open(buf, "w", driver="GTiff", height=arr.shape[0], width=arr.shape[1], count=1,
                       dtype="float32", crs="EPSG:4326",
                       transform=from_bounds(west, south, east, north, arr.shape[1], arr.shape[0])) as dst:
        dst.write(arr.astype(np.float32), 1)
    return buf.getvalue()


def _flood_columns(png_bytes):
    from PIL import Image
    alpha = np.array(Image.open(io.BytesIO(png_bytes)))[:, :, 3]
    return (alpha > 0).any(axis=0)


class TestPerPixelFlooding:
    def test_tile_floods_only_where_level_exceeds_ground(self, app_module, east_west_gradient, tmp_path):
        t = mercantile.tile(139.5, 35.5, 8)
        bnd = mercantile.bounds(t.x, t.y, t.z)
        dem = tmp_path / "DiluviumDEM_N35_00_E139_00.tif"
        dem.write_bytes(_dem_bytes(np.full((200, 200), 0.5), bnd.west, bnd.south, bnd.east, bnd.north))
        png = app_module.render_tile_png_multi([str(dem)], _level(), t.z, t.x, t.y, 256, "none", "none")
        cols = _flood_columns(png)
        assert cols[:20].all(), "western edge (level > 0.5 m) should flood"
        assert not cols[-20:].any(), "eastern edge (level < 0.5 m) should stay dry"

        # The old behaviour (one value for the whole tile) floods all or nothing
        centre = projection.resolve_slr((bnd.south + bnd.north) / 2, (bnd.west + bnd.east) / 2, "ssp245", 2100, 50)
        uniform = _flood_columns(app_module.render_tile_png_multi([str(dem)], round(centre, 3), t.z, t.x, t.y, 256, "none", "none"))
        assert uniform.all() or not uniform.any()

    def test_tile_endpoint_passes_scenario_level_to_renderer(self, test_client, east_west_gradient, tmp_path):
        from unittest.mock import patch
        c, module = test_client
        t = mercantile.tile(139.5, 35.5, 8)
        bnd = mercantile.bounds(t.x, t.y, t.z)
        dem = tmp_path / "DiluviumDEM_N35_00_E139_00.tif"
        dem.write_bytes(_dem_bytes(np.full((50, 50), 0.5), bnd.west, bnd.south, bnd.east, bnd.north))
        module.TILE_INDEX = {"DiluviumDEM_N35_00_E139_00": {
            "bounds": (bnd.west, bnd.south, bnd.east, bnd.north), "lat_min": bnd.south, "lat_max": bnd.north,
            "lon_min": bnd.west, "lon_max": bnd.east, "path": str(dem)}}
        module.TILE_GRID = defaultdict(list)
        for la in range(int(np.floor(bnd.south)), int(np.ceil(bnd.north))):
            for lo in range(int(np.floor(bnd.west)), int(np.ceil(bnd.east))):
                module.TILE_GRID[(la, lo)].append("DiluviumDEM_N35_00_E139_00")
        with patch.object(module, "render_tile_png_multi_cached", return_value=module._get_transparent_tile()) as m:
            resp = c.get(f"/tiles/{t.z}/{t.x}/{t.y}?scenario=ssp245&year=2100&pct=50")
        assert resp.status_code == 200
        level = m.call_args.args[1]
        assert level == ("scenario", "ssp245", 2100, 50, projection.data_version(), "off")
        assert float(resp.headers["X-Effective-SLR"]) == pytest.approx(
            projection.resolve_slr((bnd.south + bnd.north) / 2, (bnd.west + bnd.east) / 2, "ssp245", 2100, 50), abs=1e-3)

    def test_analyze_region_uses_per_pixel_level(self, test_client, east_west_gradient, tmp_path):
        c, module = test_client
        dem = tmp_path / "DiluviumDEM_N35_00_E139_00.tif"
        # Ground at 0.5 m, with a 1-pixel channel along the western edge so flooding
        # connects to the boundary; the level falls from ~0.6 m (west) to ~0.4 m (east).
        dem.write_bytes(_dem_bytes(np.full((100, 100), 0.5), 139.0, 35.0, 140.0, 36.0))
        module.TILE_INDEX = {"DiluviumDEM_N35_00_E139_00": {
            "bounds": (139.0, 35.0, 140.0, 36.0), "lat_min": 35.0, "lat_max": 36.0,
            "lon_min": 139.0, "lon_max": 140.0, "path": str(dem)}}
        module.TILE_GRID = defaultdict(list)
        module.TILE_GRID[(35, 139)].append("DiluviumDEM_N35_00_E139_00")
        body = c.get("/analyze_region?lon_min=139&lat_min=35&lon_max=140&lat_max=36"
                     "&scenario=ssp245&year=2100&pct=50").json()
        assert 0 < body["flooded_count"] < body["total_valid"]
        assert body["slr"] == pytest.approx(projection.resolve_slr(35.5, 139.5, "ssp245", 2100, 50), abs=1e-9)
