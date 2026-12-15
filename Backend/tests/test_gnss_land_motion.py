"""GNSS land motion (Phase 2b): the station builder and the kernel-weighted
residuals that land_motion.py adds on top of the GIA model."""

import json
import os
import sys

import numpy as np
import pytest

BACKEND_DIR = os.path.dirname(os.path.dirname(__file__))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import download_gnss as dg  # noqa: E402
import land_motion  # noqa: E402
from tests.test_land_motion import _vlm, caron_file, gia_loaded, uniform_projection  # noqa: E402,F401
from tests.test_water_level import reset_projection  # noqa: E402,F401


def _midas_line(sid, lat, lon, vu_mm, su_mm=0.5, start=2010.0, end=2024.0, out_u=0.01):
    cols = [sid, "MIDAS5", f"{start}", f"{end}", f"{end - start}", "5000", "4900", "3000",
            "0.0", "0.0", f"{vu_mm / 1000:.6f}", "0.0005", "0.0005", f"{su_mm / 1000:.6f}",
            "0", "0", "0", "0.01", "0.01", f"{out_u}", "0.001", "0.001", "0.002", "0",
            f"{lat}", f"{lon}", "10.0"]
    return " ".join(cols)


QUAKES = ("time,latitude,longitude,depth,mag\n"
          "1990-07-16T07:26:34.000Z,15.679,121.172,25,7.7\n"
          "2011-03-11T05:46:24.120Z,38.297,142.373,29,9.1\n"
          "2019-07-06T03:19:53.040Z,35.770,-117.599,8,7.1\n")


class TestBuilder:
    def test_parse_midas_columns(self):
        st = dg.parse_midas(_midas_line("ABCD", 35.5, 220.0, -3.2, su_mm=0.7))
        assert st["id"][0] == "ABCD"
        assert st["vu"][0] == pytest.approx(-3.2)
        assert st["su"][0] == pytest.approx(0.7)
        assert st["lon"][0] == pytest.approx(-140.0)  # 0-360 longitudes wrap to -180..180
        assert st["years"][0] == pytest.approx(14.0)

    def test_quake_rule(self):
        q = dg.parse_quakes(QUAKES)
        assert q["time"][1] == pytest.approx(2011.19, abs=0.01)
        st = dg.parse_midas("\n".join([
            _midas_line("SEND", 38.3, 141.0, 1.0),                         # ~120 km from Tohoku, in record
            _midas_line("LATE", 38.3, 141.0, 1.0, start=2018.0),           # starts within 10 yr after
            _midas_line("OLDS", 38.3, 141.0, 1.0, start=1996.0, end=2005.0),  # pre-quake record: still in the zone
            _midas_line("FARR", 25.0, 121.5, 1.0),                         # Taiwan, ~2,500 km away
            _midas_line("RIDG", 34.05, -118.25, 1.0),                      # LA, near the M7.1 below threshold
            _midas_line("LUZN", 15.7, 121.2, 1.0, start=2015.0),           # starts 25 yr after the M7.7
            _midas_line("LUZO", 15.7, 121.2, 1.0, start=2005.0),           # starts 15 yr after it
        ]))
        hit = dg.quake_affected(st, q, min_mag=7.5, factor=1.0)
        assert hit[0] and hit[1] and hit[2]
        quarter = dg.quake_affected(st, q, min_mag=7.5, factor=0.25)
        assert not quarter[5] and quarter[6]  # Luzon: only the 1990 M7.7 is within reach
        assert hit[3]  # NGL's full r0 for an M9.1 is ~5,750 km
        assert not dg.quake_affected(st, q, min_mag=7.5, factor=0.25)[3]
        assert not hit[4]
        assert dg.quake_affected(st, q, min_mag=7.0, factor=1.0)[4]

    def test_neighbour_outlier_filter(self):
        lat = np.array([50.0, 50.1, 50.0, 50.1, 50.05, 50.05])
        lon = np.array([5.0, 5.0, 5.1, 5.1, 5.05, 5.06])
        res = np.array([1.0, 1.2, 0.8, 1.1, 1.0, 9.0])
        out = dg.neighbour_outliers(lat, lon, res, np.full(6, 0.5))
        assert out.tolist() == [False, False, False, False, False, True]

    def test_build_counts(self):
        lines = [_midas_line(f"S{i:03d}", 50.0 + 0.01 * i, 5.0, 1.0) for i in range(5)]
        lines.append(_midas_line("SHRT", 50.0, 5.2, 1.0, start=2022.0, end=2024.0))   # too short
        lines.append(_midas_line("NOIS", 50.0, 5.3, 1.0, su_mm=3.0))                  # too uncertain
        lines.append(_midas_line("JAPN", 38.3, 141.0, 5.0))                           # quake zone
        layers, counts = dg.build("\n".join(lines), QUAKES, lambda la, lo: np.zeros(len(la)))
        assert counts == {"stations": 8, "after_quality_filter": 6, "earthquake_dropped": 1,
                          "outliers_dropped": 0, "kept": 5}
        assert layers["stations"]["residual"] == [1.0] * 5
        assert layers["earthquake_stations"]["lat"] == [38.3]


def _write_gnss(tmp_path, stations, quake_stations=(), length=30.0, prior=1.5, floor=0.5):
    doc = {
        "source": {"dataset": "test", "md5": "abc", "gia_version": land_motion.gia_version(),
                   "counts": {"kept": len(stations)}},
        "kernel": {"length_km": length, "prior_sd_mm_yr": prior, "sigma_floor_mm_yr": floor},
        "stations": {"id": [f"S{i}" for i in range(len(stations))],
                     "lat": [s[0] for s in stations], "lon": [s[1] for s in stations],
                     "residual": [s[2] for s in stations], "sigma": [s[3] for s in stations],
                     "rate": [0.0] * len(stations)},
        "earthquake_stations": {"lat": [q[0] for q in quake_stations], "lon": [q[1] for q in quake_stations]},
    }
    path = tmp_path / "vlm_gnss.json"
    path.write_text(json.dumps(doc))
    return str(path)


@pytest.fixture
def gnss_loaded(gia_loaded, tmp_path):
    path = _write_gnss(tmp_path, [(60.0, 10.0, 5.0, 0.5), (58.3, -134.4, 12.0, 0.5)],
                       quake_stations=[(38.3, 141.0)])
    assert land_motion.load_gnss(path)
    yield
    land_motion._unload_gnss()


class TestKernel:
    def test_at_and_away_from_a_station(self, gnss_loaded):
        r = land_motion.rates(np.array([60.0, 62.0]), np.array([10.0, 10.0]))
        w, prior_w = 1.0 / (0.5 ** 2 + 0.5 ** 2), 1.0 / 1.5 ** 2
        assert r["vlm"][0] - _vlm(30, 10) == pytest.approx(5.0 * w / (w + prior_w), abs=1e-6)
        assert r["gnss_weight"][0] == pytest.approx(w / (w + prior_w))
        # 222 km away: beyond 3 kernel lengths, so pure GIA
        assert r["vlm"][1] == pytest.approx(_vlm(28, 10), abs=1e-6)
        assert r["gnss_weight"][1] == 0.0
        assert r["nearest_station_km"][1] == pytest.approx(222.4, abs=1.0)

    def test_sd_shrinks_near_stations(self, gnss_loaded):
        r = land_motion.rates(np.array([60.0, 62.0]), np.array([10.0, 10.0]))
        gia = land_motion.gia_rates(np.array([62.0]), np.array([10.0]))
        assert r["vlm_sd"][0] < 1.0
        assert r["vlm_sd"][1] == pytest.approx(np.hypot(1.5, gia["vlm_sd"][0]))

    def test_version_and_reset(self, gnss_loaded, caron_file, tmp_path):
        assert land_motion.version().startswith(land_motion.gia_version() + "-g")
        assert land_motion.get_info()["gnss"]["stations"] == 2
        land_motion.load_gia(str(tmp_path / "missing.json"))  # reloading GIA drops the GNSS layer
        assert not land_motion.gnss_loaded() and land_motion.version() == "none"

    def test_needs_gia(self, tmp_path):
        land_motion.load_gia(str(tmp_path / "missing.json"))
        assert not land_motion.load_gnss(_write_gnss(tmp_path, [(60.0, 10.0, 5.0, 0.5)]))

    def test_rejects_bad_file(self, gia_loaded, tmp_path):
        bad = tmp_path / "bad.json"
        bad.write_text(json.dumps({"stations": {"lat": [1.0], "lon": [], "residual": [], "sigma": []},
                                   "kernel": {"length_km": 30, "prior_sd_mm_yr": 1.5, "sigma_floor_mm_yr": 0.5}}))
        assert not land_motion.load_gnss(str(bad))
        assert land_motion.version() == land_motion.gia_version()


class TestBreakdownAndFlags:
    def test_source_and_flags(self, gnss_loaded):
        b = land_motion.breakdown(60.0, 10.0, 2100)
        assert b["vlm_source"] == "GNSS + GIA" and b["nearest_station_km"] == pytest.approx(0.0, abs=0.1)
        far = land_motion.breakdown(62.0, 10.0, 2100)
        assert far["vlm_source"] == "GIA model"
        # SE Alaska station: GNSS-driven uplift near melting ice
        assert "near_ice_loss" in land_motion.breakdown(58.3, -134.4, 2100)["flags"]
        # Next to a station dropped for an earthquake, with no kept station nearby
        assert "earthquake_zone" in land_motion.breakdown(38.35, 141.0, 2100)["flags"]
        assert "earthquake_zone" not in far["flags"]

    def test_large_land_motion_flag(self, gnss_loaded):
        assert land_motion.flags_at(0.0, 0.0, 0.6, 0.0) == ["large_land_motion"]
        assert land_motion.flags_at(0.0, 0.0, -0.4, 0.0) == []

    def test_resolve_slr_reports_source_and_flags(self, test_client, uniform_projection, gnss_loaded):
        c, _ = test_client
        r = c.get("/resolve_slr?lat=60&lon=10&scenario=ssp245&year=2100").json()
        assert r["land_motion_source"] == "GNSS + GIA"
        assert r["land_motion_flags"] == []
        assert r["components"]["gnss_weight"] > 0.8
        off = c.get("/resolve_slr?lat=60&lon=10&scenario=ssp245&year=2100&vlm=false").json()
        assert off["land_motion_source"] is None and off["land_motion_flags"] == []
