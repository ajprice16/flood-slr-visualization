"""Tests for the pinned AR6 novlm product: converter packing, provenance, and
load-time cleanup of fill-value rows (Phase 0 of the land-motion migration)."""

import json
import os
import sys

import numpy as np
import pytest

BACKEND_DIR = os.path.dirname(os.path.dirname(__file__))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import download_ipcc_ar6 as dl
import projection


QUANTILES = [0.01, 0.05, 0.17, 0.5, 0.83, 0.95, 0.99]
YEARS = [2020, 2050, 2100]


def _scenario(lats, lons, base, fill_row=None, nan_row=None):
    """Synthetic read_nc() output: value = base * (quantile + 0.5) * year_index+1."""
    n = len(lats)
    slc = np.zeros((n, len(YEARS), len(QUANTILES)))
    for i in range(n):
        for y in range(len(YEARS)):
            for q, qv in enumerate(QUANTILES):
                slc[i, y, q] = base * (qv + 0.5) * (y + 1) * (i + 1) * 0.01
    if fill_row is not None:
        slc[fill_row] = 9.96921e36  # netCDF default float fill
    if nan_row is not None:
        slc[nan_row, 1, 3] = np.nan
    return {"lats": np.array(lats, float), "lons": np.array(lons, float), "years": YEARS,
            "quantiles": QUANTILES, "slc_m": slc}


class TestPackProjections:
    def test_drops_fill_and_nan_locations(self):
        lats, lons = [10.0, 20.0, 30.0, 40.0], [1.0, 2.0, 3.0, 4.0]
        per = {s: _scenario(lats, lons, base=k + 1) for k, s in enumerate(dl.SCENARIOS)}
        per["ssp245"] = _scenario(lats, lons, base=2, fill_row=1)
        per["ssp585"] = _scenario(lats, lons, base=4, nan_row=3)
        out = dl.pack_projections(per, dl.source_metadata("abc"))
        assert out["grid_points"] == [[10.0, 1.0], [30.0, 3.0]]
        assert out["dropped_locations"] == 2
        for s in dl.SCENARIOS:
            for k in ("5", "50", "95"):
                assert len(out["values"][s][k]) == 2
        json.dumps(out, allow_nan=False)  # must be strict JSON

    def test_picks_nearest_quantiles(self):
        per = {s: _scenario([0.0], [0.0], base=1) for s in dl.SCENARIOS}
        out = dl.pack_projections(per, {})
        v5, v50, v95 = (out["values"]["ssp126"][k][0][2] for k in ("5", "50", "95"))
        assert v5 < v50 < v95
        assert v50 == pytest.approx(round(1 * (0.5 + 0.5) * 3 * 1 * 0.01, 4))

    def test_mismatched_locations_raise(self):
        per = {s: _scenario([0.0, 1.0], [0.0, 1.0], base=1) for s in dl.SCENARIOS}
        per["ssp370"] = _scenario([0.0, 2.0], [0.0, 1.0], base=1)
        with pytest.raises(ValueError):
            dl.pack_projections(per, {})

    def test_source_metadata_marks_novlm(self):
        meta = dl.source_metadata(dl.EXPECTED_MD5)
        assert meta["product"] == "ar6-regional_novlm-confidence"
        assert meta["includes_vlm"] is False
        assert meta["baseline"] == "1995-2014"
        assert meta["md5"] == dl.EXPECTED_MD5


class TestReadNc:
    def test_reads_target_quantiles_in_metres_with_fill_as_nan(self, tmp_path):
        netCDF4 = pytest.importorskip("netCDF4")
        path = str(tmp_path / "t.nc")
        with netCDF4.Dataset(path, "w") as ds:
            # AR6 layout: (quantiles, years, locations), int16 millimetres with a fill value
            ds.createDimension("quantiles", len(QUANTILES))
            ds.createDimension("years", len(YEARS))
            ds.createDimension("locations", 3)
            ds.createVariable("quantiles", "f8", ("quantiles",))[:] = QUANTILES
            ds.createVariable("years", "i4", ("years",))[:] = YEARS
            ds.createVariable("lat", "f4", ("locations",))[:] = [10.0, 20.0, 30.0]
            ds.createVariable("lon", "f4", ("locations",))[:] = [1.0, 2.0, 3.0]
            v = ds.createVariable("sea_level_change", "i2", ("quantiles", "years", "locations"), fill_value=-32768)
            v.units = "mm"
            data = np.zeros((len(QUANTILES), len(YEARS), 3), dtype="i2")
            for q in range(len(QUANTILES)):
                data[q] = 100 * (q + 1)
            v[:] = data
            v[:, :, 2] = np.ma.masked  # location 3 is all fill
        d = dl.read_nc(path)
        assert d["slc_m"].shape == (3, len(YEARS), 3)
        assert d["quantiles"] == [0.05, 0.5, 0.95]
        # quantile 0.05 is index 1 -> 200 mm, 0.5 -> index 3 -> 400 mm, 0.95 -> index 5 -> 600 mm
        assert d["slc_m"][0, 0].tolist() == pytest.approx([0.2, 0.4, 0.6])
        assert np.isnan(d["slc_m"][2]).all()
        out = dl.pack_projections({"ssp245": d}, {})
        assert out["dropped_locations"] == 1


class TestFindZipEntry:
    def test_found(self):
        rec = {"files": [{"key": dl.ZIP_NAME, "checksum": f"md5:{dl.EXPECTED_MD5}"}]}
        assert dl.find_zip_entry(rec)["key"] == dl.ZIP_NAME

    def test_missing_does_not_fall_back(self):
        rec = {"files": [{"key": "ar6-regional-confidence.zip", "checksum": "md5:x"}]}
        with pytest.raises(dl.DownloadError):
            dl.find_zip_entry(rec)

    def test_checksum_change_is_refused(self):
        rec = {"files": [{"key": dl.ZIP_NAME, "checksum": "md5:0000"}]}
        with pytest.raises(dl.DownloadError):
            dl.find_zip_entry(rec)


def _reset_projection():
    projection._projection_data = None
    projection._kdtree = None
    projection._source_meta = None
    projection._dropped_on_load = 0
    projection.resolve_slr.cache_clear()


def _legacy_file(tmp_path, with_source):
    """A small regional file shaped like the production one, with one fill (all-zero) row."""
    years = [2020, 2100]
    pts = [[25.0, -80.0], [25.5, -80.5], [26.0, -80.0]]
    vals = {}
    for k, s in enumerate(projection.SCENARIOS):
        vals[s] = {}
        for j, p in enumerate(("5", "50", "95")):
            good = [0.05, 0.4 + 0.1 * k + 0.05 * j]
            vals[s][p] = [good, [0.0, 0.0], good]  # middle row is a fill artefact
    data = {"grid_points": pts, "scenarios": projection.SCENARIOS, "years": years,
            "percentiles": [5, 50, 95], "values": vals}
    if with_source:
        data["source"] = {"product": "ar6-regional_novlm-confidence", "includes_vlm": False, "md5": "abc"}
    path = tmp_path / "proj.json"
    path.write_text(json.dumps(data))
    return str(path)


class TestProjectionProvenance:
    def setup_method(self):
        _reset_projection()

    def teardown_method(self):
        _reset_projection()

    def test_fallback_reports_embedded_global_mean(self):
        info = projection.get_product_info()
        assert info == {"product": "ar6-global-mean-embedded", "includes_vlm": False}

    def test_drops_all_zero_rows_on_load(self, tmp_path):
        assert projection.load_projections(_legacy_file(tmp_path, with_source=True))
        info = projection.get_available_info()
        assert info["grid_point_count"] == 2
        assert info["dropped_locations"] == 1
        # Both remaining neighbours hold 0.55 for ssp245/p50/2100; before the fix the
        # dropped all-zero row sat closest to this point and pulled IDW toward 0.
        v = projection.resolve_slr(25.5, -80.5, "ssp245", 2100, 50)
        assert v == pytest.approx(0.55, abs=1e-6)

    def test_product_from_source_block(self, tmp_path):
        projection.load_projections(_legacy_file(tmp_path, with_source=True))
        assert projection.get_product_info() == {"product": "ar6-regional_novlm-confidence", "includes_vlm": False}
        assert projection.get_available_info()["source"]["md5"] == "abc"

    def test_legacy_file_without_source_is_unknown(self, tmp_path):
        projection.load_projections(_legacy_file(tmp_path, with_source=False))
        assert projection.get_product_info() == {"product": "unknown", "includes_vlm": None}


class TestApiProvenance:
    def test_resolve_slr_reports_product(self, test_client):
        _reset_projection()
        c, _ = test_client
        body = c.get("/resolve_slr?lat=25.0&lon=-80.0&scenario=ssp245&year=2100&pct=50").json()
        assert body["projection_product"] == "ar6-global-mean-embedded"
        assert body["includes_vlm"] is False

    def test_projection_info_reports_product(self, test_client):
        _reset_projection()
        c, _ = test_client
        body = c.get("/projection_info").json()
        assert "product" in body and "includes_vlm" in body
