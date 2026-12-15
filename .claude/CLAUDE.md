# CLAUDE.md — Project Context for Claude Code

## Project

**Flood & Sea Level Rise Visualization** — containerized geospatial web app for exploring coastal
inundation under IPCC AR6 scenarios. React + Vite frontend, FastAPI backend, Nginx gateway,
orchestrated with Docker Compose.

GitHub: https://github.com/ajprice16/flood-slr-visualization

---

## Documentation

- **Project README**: `README.md` at the repo root. Hero image lives at `docs/images/`.
- **Wiki**: hosted exclusively on GitHub at
  <https://github.com/ajprice16/flood-slr-visualization/wiki>, backed by the separate
  `flood-slr-visualization.wiki.git` repository. There is **no** in-repo `wiki/` directory —
  edit pages by cloning the wiki repo, committing, and pushing.

```bash
git clone https://github.com/ajprice16/flood-slr-visualization.wiki.git
# edit pages, then:
git add -A && git commit -m "..." && git push
```

---

## Commands

**Local dev (without Docker):**
```bash
cd Frontend && npm run dev               # Vite dev server on :5173
cd Backend && uvicorn main:app --reload  # FastAPI on :8000
```

**Tests:**
```bash
cd Backend && python -m pytest tests/
cd Frontend && npm test                  # vitest
```

---

## Key Architecture Facts

- Backend: `Backend/main.py` — FastAPI, LRU tile cache, Redis L2 cache (optional), spatial tile index
- Backend: `Backend/projection.py` — IPCC AR6 SLR resolver; kd-tree interpolation over regional grid; embedded global-mean fallback so app works without full dataset download
- Backend: `Backend/water_mask.py` — optional raster-backed permanent-water mask; activated via `WATER_MASK_RASTER` env var
- Frontend: `Frontend/src/App.jsx` (controls) + `MapView.jsx` (map) + `StoryMap.jsx` (story panel) + `LandingPage.jsx` (disclaimer gate)
- Frontend: `Frontend/src/urlState.js` — permalink/QR code state encoding; all view params serialised to query string (`?s=ssp245&y=2100&p=50&c=boundary&w=none&lat=…`; `lm=0` when land motion is off)
- Frontend: `Frontend/src/api.js` — API client; `Frontend/src/PopulationChart.jsx` — population trend chart
- DEM tiles: `Backend/dem/` — DiluviumDEM GeoTIFFs, named `DiluviumDEM_N34_00_E118_00.tif`
- Population: `Backend/wp_2020/` — WorldPop 2020 ~1 km rasters
- Projections: `Backend/data/ipcc_ar6_slr.json` (optional, falls back to embedded global mean). This is the AR6 `ar6-regional_novlm-confidence` product (pinned by md5 in `download_ipcc_ar6.py`; the JSON's `source` block records it). It EXCLUDES AR6's background VLM term, which bundled long-term land motion (incl. GIA) with the GIA sea-surface trend; do not switch to the `total` product or add AR6's VLM to it.
- Land motion: `Backend/land_motion.py` adds it per lattice node: water level = AR6 novlm + SSH_gia × (t − 2005) − VLM × (t − 2013), uplift positive (2005 = AR6 baseline centre, 2013 = DEM epoch). VLM = Caron et al. 2018 GIA (`Backend/data/gia_caron2018.json` from `download_gia.py`; optional, without it no land motion is added) + GNSS residuals (`Backend/data/vlm_gnss.json` from `download_gnss.py`, run after download_gia.py and refreshed quarterly; optional): NGL MIDAS IGS20 station up-rates minus GIA, quality-filtered, stations near large quakes dropped (those places fall back to GIA), spread with a Gaussian kernel + zero-mean prior so it fades to GIA away from stations. SSH_gia = geoid rate + a pinned uniform constant (`scripts/derive_gia_ocean_constant.py`); GNSS never changes the sea-surface term. `vlm` query param (default true) on /tiles, /analyze_region, /resolve_slr; the level tuple's last element is "off" or `land_motion.version()` (GIA hash, plus `-g<GNSS file hash>`), and is part of the Redis key. /resolve_slr reports `land_motion_source` ("GNSS + GIA" or "GIA model") and `land_motion_flags` (`large_land_motion` > 0.5 m, `near_ice_loss`, `earthquake_zone`).
- Zoomed-out tiles: no flood tiles below `MIN_FLOOD_ZOOM` (5); DEMs are read at `DEM_OVERSAMPLE` (2) samples per output pixel.
- Gateway: `Gateway/` — Nginx reverse proxy (dev); `deploy/Caddyfile` — Caddy with auto-TLS (production)

**IPCC scenarios:** `ssp126` / `ssp245` / `ssp370` / `ssp585`; percentiles: `5` / `50` / `95`

**Key env vars (non-obvious):** `WATER_MASK_RASTER` (path to permanent-water raster), `UVICORN_WORKERS` (default 10), `GDAL_CACHEMAX` (MB, default 2048)

## Deployment Modes

| Mode | Command | Description |
|------|---------|-------------|
| Dev | `docker compose up -d` (or Vite + uvicorn) | Local HTTP |
| IP-only | `./deploy/manage.sh ip-up` | Public IP, no TLS |
| Public HTTPS | `./deploy/manage.sh public-up` | Caddy + auto-TLS |

## Connectivity Modes (tile rendering)

| Mode | Behaviour |
|------|-----------|
| `boundary` | Keep only flood pixels connected to tile edge (default) |
| `none` | Show all below-threshold pixels regardless of connectivity |
| `full` | 3×3 tile mosaic — flood propagates across tile seams before crop |

## Water Mask Modes

| Mode | Behaviour |
|------|-----------|
| `none` | No permanent-water masking (default) |
| `raster` | Suppress flood overlay on pixels already classified as open water; requires `WATER_MASK_RASTER` env var |
