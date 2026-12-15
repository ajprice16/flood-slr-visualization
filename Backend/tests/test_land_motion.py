"""GIA land motion: grid conversion, interpolation, the water-level formula, and
how the term reaches the tile, region and point endpoints."""

import json
import os
import sys
from unittest.mock import patch

import numpy as np
import pytest

BACKEND_DIR = os.path.dirname(os.path.dirname(__file__))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import download_gia  # noqa: E402
import land_motion  # noqa: E402
import projection  # noqa: E402
from tests.test_water_level import _write_projection, reset_projection  # noqa: E402,F401


def _vlm(colat, lon):
    return 0.01 * colat + 0.001 * lon - 1.0


def _geoid(colat, lon):
    return -0.002 * colat + 0.0005 * lon


def _write_caron(path, n_lat=180, n_lon=360):
    """A synthetic file in Caron's layout: colatitude varies fastest, then longitude."""
    rows = []
    for lon in range(n_lon):
        for colat in range(n_lat):
            rows.append(f"{colat:.7e} {lon:.7e} {_vlm(colat, lon):.7e} 0.5 {_geoid(colat, lon):.7e} 0.1 0 0")
    path.write_text("% header line\n% columns\n" + "\n".join(rows) + "\n")
    return str(path)


@pytest.fixture(scope="module")
def caron_file(tmp_path_factory):
    return _write_caron(tmp_path_factory.mktemp("gia") / download_gia.FILE_NAME)


@pytest.fixture
def gia_loaded(caron_file, tmp_path):
    out = tmp_path / "gia.json"
    out.write_text(json.dumps(download_gia.pack_grid(download_gia.parse_caron(caron_file), -0.3, "abc")))
    assert land_motion.load_gia(str(out))
    yield
    land_motion.load_gia(str(tmp_path / "missing.json"))


class TestConversion:
    def test_orientation(self, caron_file):
        g = download_gia.parse_caron(caron_file)
        assert g["vlm"].shape == (180, 360)
        assert g["vlm"][0, 0] == pytest.approx(_vlm(0, 0))         # 90N, 0E
        assert g["vlm"][120, 200] == pytest.approx(_vlm(120, 200))  # 30S, 200E
        assert g["geoid"][45, 10] == pytest.approx(_geoid(45, 10))

    def test_ssh_is_geoid_plus_constant(self, caron_file):
        packed = download_gia.pack_grid(download_gia.parse_caron(caron_file), -0.3, "abc")
        assert packed["ssh"][45][10] == pytest.approx(_geoid(45, 10) - 0.3, abs=1e-4)
        assert packed["ssh_sd"][45][10] == pytest.approx(0.1)
        assert packed["source"]["ssh_constant_mm_yr"] == -0.3

    def test_rejects_wrong_row_count(self, tmp_path):
        bad = _write_caron(tmp_path / "bad", n_lat=10, n_lon=10)
        with pytest.raises(download_gia.DownloadError):
            download_gia.parse_caron(bad)


class TestInterpolation:
    def test_exact_at_nodes(self, gia_loaded):
        r = land_motion.rates(np.array([60.0, -30.0]), np.array([10.0, 200.0]))
        assert r["vlm"] == pytest.approx([_vlm(30, 10), _vlm(120, 200)], abs=1e-4)
        assert r["ssh"] == pytest.approx([_geoid(30, 10) - 0.3, _geoid(120, 200) - 0.3], abs=1e-4)

    def test_negative_longitudes_and_midpoints(self, gia_loaded):
        r = land_motion.rates(np.array([59.5]), np.array([-150.5]))  # lon 209.5E, colat 30.5
        assert r["vlm"][0] == pytest.approx(_vlm(30.5, 209.5), abs=1e-4)

    def test_wraps_across_the_antimeridian_of_the_grid(self, gia_loaded):
        # lon 359.5E lies between columns 359 and 0, which are not linear in the
        # synthetic field, so the value must be their average.
        r = land_motion.rates(np.array([60.0]), np.array([-0.5]))
        assert r["vlm"][0] == pytest.approx((_vlm(30, 359) + _vlm(30, 0)) / 2, abs=1e-4)

    def test_clamps_south_of_last_row(self, gia_loaded):
        r = land_motion.rates(np.array([-89.7]), np.array([5.0]))
        assert r["vlm"][0] == pytest.approx(_vlm(179, 5), abs=1e-4)


class TestFormula:
    def test_terms(self, gia_loaded):
        lat, lon = 60.0, 10.0
        vlm, ssh = _vlm(30, 10), _geoid(30, 10) - 0.3
        for year in (2005, 2013, 2100):
            expected = (ssh * (year - 2005) - vlm * (year - 2013)) / 1000.0
            got = land_motion.water_level_term(np.array([lat]), np.array([lon]), year)[0]
            assert got == pytest.approx(expected, abs=1e-6)
        b = land_motion.breakdown(lat, lon, 2100)
        assert b["gia_sea_surface_m"] == pytest.approx(ssh * 95 / 1000, abs=1e-4)
        assert b["land_motion_m"] == pytest.approx(-vlm * 87 / 1000, abs=1e-4)
        assert b["vlm_rate_mm_yr"] == pytest.approx(vlm, abs=1e-3)

    def test_unloaded_and_bad_files(self, tmp_path):
        assert not land_motion.load_gia(str(tmp_path / "missing.json"))
        assert land_motion.version() == "none"
        assert land_motion.water_level_term(np.array([0.0]), np.array([0.0]), 2100) is None
        bad = tmp_path / "bad.json"
        bad.write_text(json.dumps({"n_lat": 2, "n_lon": 2, "vlm": [[1, 2]], "vlm_sd": [], "ssh": [], "ssh_sd": [],
                                   "lat_start": 90, "lat_step": -1, "lon_start": 0, "lon_step": 180}))
        assert not land_motion.load_gia(str(bad))
        assert not land_motion.is_loaded()


@pytest.fixture
def uniform_projection(tmp_path, reset_projection):
    path, _ = _write_projection(tmp_path, [(59.0, 9.0), (61.0, 11.0), (59.0, 11.0), (61.0, 9.0)],
                                [[0.5, 0.5, 0.5]] * 4)
    assert projection.load_projections(path)


class TestEndpoints:
    def test_resolve_slr_adds_and_reports_terms(self, test_client, uniform_projection, gia_loaded):
        c, _ = test_client
        on = c.get("/resolve_slr?lat=60&lon=10&scenario=ssp245&year=2100").json()
        off = c.get("/resolve_slr?lat=60&lon=10&scenario=ssp245&year=2100&vlm=false").json()
        term = land_motion.water_level_term(np.array([60.0]), np.array([10.0]), 2100)[0]
        assert off["slr_meters"] == pytest.approx(0.5, abs=1e-4)
        assert off["land_motion_applied"] is False and off["land_motion_available"] is True
        assert on["slr_meters"] == pytest.approx(0.5 + term, abs=1e-3)
        assert on["land_motion_applied"] is True
        comp = on["components"]
        assert comp["ar6_novlm_m"] + comp["gia_sea_surface_m"] + comp["land_motion_m"] == pytest.approx(
            on["slr_meters"], abs=1e-3)

    def test_resolve_slr_without_grid(self, test_client, uniform_projection):
        c, _ = test_client
        r = c.get("/resolve_slr?lat=60&lon=10&scenario=ssp245&year=2100").json()
        assert r["land_motion_applied"] is False and r["land_motion_available"] is False
        assert r["slr_meters"] == pytest.approx(0.5, abs=1e-4)

    def test_tile_level_tag_and_header(self, test_client, uniform_projection, gia_loaded):
        import mercantile
        c, module = test_client
        t = mercantile.tile(10.0, 60.0, 9)
        b = mercantile.bounds(t.x, t.y, t.z)
        clat, clon = (b.south + b.north) / 2, (b.west + b.east) / 2
        with patch.object(module, "render_tile_png_multi_cached",
                          return_value=module._get_transparent_tile()) as m:
            r_on = c.get(f"/tiles/{t.z}/{t.x}/{t.y}?scenario=ssp245&year=2100")
            r_off = c.get(f"/tiles/{t.z}/{t.x}/{t.y}?scenario=ssp245&year=2100&vlm=false")
        level_on, level_off = m.call_args_list[0].args[1], m.call_args_list[1].args[1]
        assert level_on[5] == land_motion.version() != "none"
        assert level_off[5] == "off"
        assert module._level_cache_key(level_on) != module._level_cache_key(level_off)
        term = land_motion.water_level_term(np.array([clat]), np.array([clon]), 2100)[0]
        assert float(r_on.headers["X-Effective-SLR"]) == pytest.approx(0.5 + term, abs=2e-3)
        assert float(r_off.headers["X-Effective-SLR"]) == pytest.approx(0.5, abs=1e-3)

    def test_lattice_adds_term_per_node(self, test_client, uniform_projection, gia_loaded):
        _, module = test_client
        lats = np.array([[60.2, 60.2], [59.4, 59.4]])
        lons = np.array([[9.3, 10.7], [9.3, 10.7]])
        on = module._scenario_lattice(module._scenario_level("ssp245", 2100, 50, True), lons, lats)
        off = module._scenario_lattice(module._scenario_level("ssp245", 2100, 50, False), lons, lats)
        assert on - off == pytest.approx(land_motion.water_level_term(lats, lons, 2100), abs=1e-9)
        assert np.ptp(on - off) > 0  # the term varies across the lattice
