"""EGMS radar land motion (Phase 2c): building per-DEM-tile rasters from EGMS
tiles, and blending them per pixel into tiles, region analysis and points."""

import io
import json
import os
import sys
import zipfile

import mercantile
import numpy as np
import pytest

BACKEND_DIR = os.path.dirname(os.path.dirname(__file__))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import build_insar as bi  # noqa: E402
import land_motion  # noqa: E402
import projection  # noqa: E402
from tests.test_land_motion import caron_file, gia_loaded  # noqa: E402,F401
from tests.test_water_level import _dem_bytes, _write_projection, reset_projection  # noqa: E402,F401


def _laea(lat, lon):
    from rasterio.warp import transform
    x, y = transform("EPSG:4326", "EPSG:3035", [lon], [lat])
    return x[0], y[0]


# Radar patch: -10 mm/yr over 52.4-52.6 N, 4.4-4.6 E; nothing elsewhere.
PATCH = (52.4, 52.6, 4.4, 4.6)
RATE = -10.0


def _egms_tile_grid(e, n):
    """Synthetic 1000 x 1000 EGMS U grid for tile E<e>N<n> with the patch filled in."""
    from rasterio.warp import transform
    size = int(bi.TILE_M / bi.CELL_M)
    xs = e * bi.TILE_M + (np.arange(size) + 0.5) * bi.CELL_M
    ys = n * bi.TILE_M + bi.TILE_M - (np.arange(size) + 0.5) * bi.CELL_M
    gx, gy = np.meshgrid(xs, ys)
    lon, lat = transform("EPSG:3035", "EPSG:4326", gx.ravel().tolist(), gy.ravel().tolist())
    lon, lat = np.array(lon).reshape(gx.shape), np.array(lat).reshape(gx.shape)
    inside = (lat >= PATCH[0]) & (lat <= PATCH[1]) & (lon >= PATCH[2]) & (lon <= PATCH[3])
    return np.where(inside, RATE, np.nan).astype(np.float32), gx, gy


def _write_csv_zip(path, e, n):
    grid, gx, gy = _egms_tile_grid(e, n)
    ok = np.isfinite(grid)
    buf = io.StringIO()
    buf.write("pid,easting,northing,height,mean_velocity,mean_velocity_std,20200101\n")
    for i, (x, y, v) in enumerate(zip(gx[ok], gy[ok], grid[ok])):
        buf.write(f"P{i},{x:.1f},{y:.1f},1.0,{v:.2f},0.5,0.0\n")
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(f"{os.path.basename(path)[:-4]}.csv", buf.getvalue())
    return grid


def _write_tif_zip(path, e, n):
    import rasterio
    grid, _, _ = _egms_tile_grid(e, n)
    mem = io.BytesIO()
    with rasterio.open(mem, "w", driver="GTiff", width=grid.shape[1], height=grid.shape[0], count=1,
                       dtype="float32", crs="EPSG:3035", nodata=np.nan,
                       transform=bi._tile_transform(e * bi.TILE_M, n * bi.TILE_M, grid.shape[0])) as dst:
        dst.write(grid, 1)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(f"{os.path.basename(path)[:-4]}.tif", mem.getvalue())
    return grid


@pytest.fixture(scope="module")
def egms_dir(tmp_path_factory):
    """EGMS zips covering the patch (the patch may straddle tile edges)."""
    d = tmp_path_factory.mktemp("egms")
    keys = set()
    for la in (PATCH[0], PATCH[1]):
        for lo in (PATCH[2], PATCH[3]):
            x, y = _laea(la, lo)
            keys.add((int(x // bi.TILE_M), int(y // bi.TILE_M)))
    for e, n in sorted(keys):
        _write_csv_zip(d / f"EGMS_L3_E{e}N{n}_100km_U_2020_2024_1.zip", e, n)
    return d, sorted(keys)


class TestReading:
    def test_csv_and_tif_zips_agree(self, egms_dir, tmp_path):
        d, keys = egms_dir
        e, n = keys[0]
        from_csv = bi.read_egms_zip(str(d / f"EGMS_L3_E{e}N{n}_100km_U_2020_2024_1.zip"))
        tif = tmp_path / f"EGMS_L3_E{e}N{n}_100km_U_2020_2024_1.zip"
        expected = _write_tif_zip(tif, e, n)
        from_tif = bi.read_egms_zip(str(tif))
        assert np.array_equal(np.isfinite(from_csv), np.isfinite(expected))
        assert np.array_equal(np.isfinite(from_tif), np.isfinite(expected))
        assert np.nanmax(np.abs(from_csv - RATE)) < 0.01

    def test_fill_and_weight(self):
        v = np.full((200, 200), np.nan, dtype=np.float32)
        v[80:120, 80:120] = -5.0
        v[100, 100] = np.nan  # a hole inside
        filled, w = bi.fill_and_weight(v, 52.0, 1.0 / 1200)
        assert filled[100, 100] == pytest.approx(-5.0, abs=1e-4)
        assert w[100, 100] == 1.0
        assert w[5, 5] == 0.0 and np.isnan(filled[5, 5])


@pytest.fixture
def insar_built(egms_dir, gia_loaded, tmp_path):
    """Build the DEM tile N52 E004 raster from the synthetic EGMS zips and load it."""
    d, _ = egms_dir
    zips = {}
    for name in os.listdir(d):
        m = bi.TILE_RE.search(name)
        zips[(int(m.group(1)), int(m.group(2)))] = str(d / name)
    vlm, weight = bi.build_dem_tile(52, 4, bi._TileCache(zips))
    out = tmp_path / "vlm_insar"
    out.mkdir()
    dem_name = "DiluviumDEM_N52_00_E004_00.tif"
    bi.write_tile(str(out / bi.out_name(dem_name)), 52, 4, vlm, weight, {"version": "test"})
    (out / "manifest.json").write_text(json.dumps({"version": "abcd1234", "source": "EGMS Ortho vertical",
                                                   "release": "2020_2024",
                                                   "dem_tiles": [{"dem": dem_name, "file": bi.out_name(dem_name)}]}))
    assert land_motion.load_insar(str(out))
    yield vlm, weight
    land_motion.load_insar(str(tmp_path / "missing"))


class TestBuiltRaster:
    def test_values_and_weight(self, insar_built):
        vlm, weight = insar_built
        assert vlm.shape == (1200, 1200)
        row, col = int((53 - 52.5) * 1200), int((4.5 - 4) * 1200)
        assert vlm[row, col] == pytest.approx(RATE, abs=1e-3) and weight[row, col] == 1.0
        far_row, far_col = int((53 - 52.1) * 1200), int((4.9 - 4) * 1200)
        assert weight[far_row, far_col] == 0.0

    def test_point_lookup_and_version(self, insar_built):
        assert land_motion.version().endswith("-iabcd1234")
        v, w = land_motion.insar_sample(52.5, 4.5)
        assert v == pytest.approx(RATE, abs=1e-3) and w == 1.0
        assert land_motion.insar_sample(52.1, 4.9) is None
        b = land_motion.breakdown(52.5, 4.5, 2100)
        assert b["vlm_source"] == "InSAR (EGMS)" and b["insar_weight"] == 1.0
        assert b["vlm_rate_mm_yr"] == pytest.approx(RATE, abs=1e-3)
        assert land_motion.breakdown(52.1, 4.9, 2100)["insar_weight"] == 0.0


@pytest.fixture
def nl_projection(tmp_path, reset_projection):
    pts = [(51.0, 3.0), (51.0, 6.0), (54.0, 3.0), (54.0, 6.0)]
    path, _ = _write_projection(tmp_path, pts, [[0.5, 0.5, 0.5]] * 4)
    assert projection.load_projections(path)


def _flooded(png):
    from PIL import Image
    return np.array(Image.open(io.BytesIO(png)))[:, :, 3] > 0


class TestRendering:
    def test_tile_floods_only_where_radar_shows_sinking(self, test_client, nl_projection, insar_built, tmp_path):
        _, module = test_client
        dem = tmp_path / "DiluviumDEM_N52_00_E004_00.tif"
        dem.write_bytes(_dem_bytes(np.full((600, 600), 0.9), 4.0, 52.0, 5.0, 53.0))
        t = mercantile.tile(4.5, 52.5, 11)
        on = module._scenario_level("ssp245", 2100, 50, True)
        off = module._scenario_level("ssp245", 2100, 50, False)
        flood_on = _flooded(module.render_tile_png_multi([str(dem)], on, t.z, t.x, t.y, 256, "none", "none"))
        flood_off = module.render_tile_png_multi([str(dem)], off, t.z, t.x, t.y, 256, "none", "none")
        # Off: 0.5 m of sea level stays below 0.9 m ground. On: 87 yr x 10 mm/yr of sinking floods it.
        assert flood_off == module._get_transparent_tile(256)
        assert flood_on.mean() > 0.9

    def test_tile_outside_radar_matches_gnss_gia(self, test_client, nl_projection, insar_built, tmp_path):
        _, module = test_client
        dem = tmp_path / "DiluviumDEM_N52_00_E004_00.tif"
        dem.write_bytes(_dem_bytes(np.full((600, 600), 0.9), 4.0, 52.0, 5.0, 53.0))
        t = mercantile.tile(4.9, 52.1, 11)
        level = module._scenario_level("ssp245", 2100, 50, True)
        b = mercantile.xy_bounds(t.x, t.y, t.z)
        base = module._water_level_mercator(level, (b.left, b.bottom, b.right, b.top), 256)
        adj = module._insar_adjust_mercator(level, base, [str(dem)], (b.left, b.bottom, b.right, b.top), 256,
                                            None, 0.0)
        assert np.allclose(adj, base)

    def test_region_analysis_uses_radar(self, test_client, nl_projection, insar_built, tmp_path):
        _, module = test_client
        dem = tmp_path / "DiluviumDEM_N52_00_E004_00.tif"
        dem.write_bytes(_dem_bytes(np.full((600, 600), 0.9), 4.0, 52.0, 5.0, 53.0))
        level = module._scenario_level("ssp245", 2100, 50, True)
        shape = (60, 60)
        bounds = (4.45, 52.45, 4.55, 52.55)
        wl = module._water_level_lonlat(level, bounds, shape)
        adj = module._insar_adjust_lonlat(level, wl, str(dem), bounds, shape)
        assert np.all(adj - wl > 0.8)
