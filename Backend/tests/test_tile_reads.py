"""Zoomed-out tiles read DEMs at output resolution; 'full' mode reads exactly its
3x3 neighbourhood; nothing is rendered below MIN_FLOOD_ZOOM."""

import io
import os
import sys
from unittest.mock import patch

import mercantile
import numpy as np
import pytest

BACKEND_DIR = os.path.dirname(os.path.dirname(__file__))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)


@pytest.fixture
def app_module(test_client):
    _, module = test_client
    return module


def _dem(path, arr, west, south, east, north):
    import rasterio
    from rasterio.transform import from_bounds
    with rasterio.open(path, "w", driver="GTiff", height=arr.shape[0], width=arr.shape[1], count=1,
                       dtype="float32", crs="EPSG:4326",
                       transform=from_bounds(west, south, east, north, arr.shape[1], arr.shape[0])) as dst:
        dst.write(arr.astype(np.float32), 1)
    return str(path)


def _mask(png):
    from PIL import Image
    return np.array(Image.open(io.BytesIO(png)))[:, :, 3] > 0


def test_below_min_zoom_is_transparent_without_reading(app_module):
    t = mercantile.tile(139.5, 35.5, app_module.MIN_FLOOD_ZOOM - 1)
    with patch.object(app_module.rasterio, "open") as opened:
        png = app_module.render_tile_png_multi(["/nonexistent.tif"], 2.0, t.z, t.x, t.y, 256, "boundary", "none")
    assert png == app_module._get_transparent_tile()
    opened.assert_not_called()


def test_tile_endpoint_below_min_zoom_looks_up_no_dems(test_client):
    c, module = test_client
    t = mercantile.tile(139.5, 35.5, module.MIN_FLOOD_ZOOM - 1)
    with patch.object(module, "find_tiles_in_bbox") as finder:
        resp = c.get(f"/tiles/{t.z}/{t.x}/{t.y}?slr=1.0")
    assert resp.status_code == 200
    finder.assert_not_called()


def test_zoomed_out_read_matches_full_resolution(app_module, tmp_path):
    # Two adjacent 1-degree DEMs at fine resolution: low ground (0.2 m) in the west
    # half of the region, high ground (20 m) in the east, so the flood edge is a
    # straight line at lon 140.0.
    paths = []
    for west in (139.0, 140.0):
        arr = np.full((1200, 1200), 0.2 if west == 139.0 else 20.0)
        paths.append(_dem(tmp_path / f"DiluviumDEM_N35_00_E{int(west)}_00.tif", arr, west, 35.0, west + 1, 36.0))
    t = mercantile.tile(140.0, 35.5, 7)
    fast = _mask(app_module.render_tile_png_multi(paths, 1.0, t.z, t.x, t.y, 256, "none", "none"))
    with patch.object(app_module, "DEM_OVERSAMPLE", 1e9):  # forces native-resolution reads
        slow = _mask(app_module.render_tile_png_multi(paths, 1.0, t.z, t.x, t.y, 256, "none", "none"))
    assert slow.any() and (~slow).any()
    assert (fast ^ slow).mean() < 0.01


def test_zoomed_out_read_requests_reduced_resolution(app_module, tmp_path):
    paths = [_dem(tmp_path / f"d{i}.tif", np.full((1200, 1200), 0.2), 139.0 + i, 35.0, 140.0 + i, 36.0) for i in range(2)]
    t = mercantile.tile(140.0, 35.5, 7)
    real_merge = app_module.merge
    with patch.object(app_module, "merge", side_effect=real_merge) as merged:
        app_module.render_tile_png_multi(paths, 1.0, t.z, t.x, t.y, 256, "none", "none")
    res = merged.call_args.kwargs.get("res")
    assert res is not None and res > 1.0 / 1200 * 1.5


def test_full_mode_reads_exactly_the_3x3_neighbourhood(app_module):
    t = mercantile.tile(139.5, 35.5, 7)
    _, (west, south, east, north) = app_module._render_bounds(t.x, t.y, t.z, "full")
    nw = mercantile.bounds(t.x - 1, t.y - 1, t.z)
    se = mercantile.bounds(t.x + 1, t.y + 1, t.z)
    assert west == pytest.approx(nw.west, abs=1e-9)
    assert north == pytest.approx(nw.north, abs=1e-9)
    assert east == pytest.approx(se.east, abs=1e-9)
    assert south == pytest.approx(se.south, abs=1e-9)
    _, single = app_module._render_bounds(t.x, t.y, t.z, "boundary")
    b = mercantile.bounds(t.x, t.y, t.z)
    assert single == pytest.approx((b.west, b.south, b.east, b.north), abs=1e-9)
