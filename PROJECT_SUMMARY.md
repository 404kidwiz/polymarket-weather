# PROJECT_SUMMARY.md

## Project
Polymarket Weather Trading Bot & Daily Intelligence Report

## Status
active — post-fix alignment with v3 blog strategy

## Last Updated
2026-05-18

## Done

### Critical Bug Fix — Dead Forecast Pipeline
- `scripts/analyze_edges.py` hardcoded short model names (`"ecmwf"`, `"gfs"`, `"icon"`) but forecast data was keyed by config names (`"ecmwf_ifs025"`, `"gfs_seamless"`, `"icon_d2"`). Every forecast lookup silently returned empty — the entire edge analysis and trading bot were running blind with zero model input.
- Fixed by introducing `_MODEL_TO_SOURCE` mapping dict and building all lookups dynamically from config.

### Missing Third Ensemble Model (ICON-D2)
- Blog post strategy uses 3 models: ICON-D2 + ECMWF IFS + GFS. Config only listed 2 (ECMWF + GFS).
- Added `"icon_d2"` to `ensemble_models` in `references/weather_config.json`.

### Weight Rebalancing
- Updated source weights to include ICON-D2 (old weights only covered 2 ensemble models):
  - `wunderground`: 0.30
  - `noaa_nws`: 0.20
  - `ecmwf_ensemble`: 0.20
  - `gfs_ensemble`: 0.15
  - `icon`: 0.15

### Report Sheet Updates
- `scripts/build_report.py` headers, column references, and event metadata keys updated to use dynamic naming for all 3 ensemble models (ICON, ECMWF, GFS).

## Files Changed
| File | Change |
|------|--------|
| `references/weather_config.json` | Added `icon_d2` model, updated weights |
| `scripts/analyze_edges.py` | Dynamic model→source mapping, loop-based probability assembly |
| `scripts/build_report.py` | Updated headers/columns for 3-model output |

## How to Run
```bash
# Report generation (full pipeline)
python scripts/build_report.py --no-cache

# Paper trade scan (no real money)
python scripts/trade_executor.py --mode paper --once

# Continuous monitoring (every 10 min)
python scripts/trade_executor.py --mode paper --interval 600
```

## Dependencies
```
pip install requests websockets web3 scipy numpy schedule python-dotenv py-clob-client openpyxl
```

## Strategy Summary (v3)
- **Entry timing:** 18–30 hours before resolution (markets lag model updates)
- **Three-bin coverage:** center bin ±1 neighbor → raises win rate 18% → 30%
- **Price filter:** sum of 3 bin YES prices ≤ $0.95, each bin ∈ [$0.01, $0.45]
- **Model spread filter:** skip if models diverge > 3°C; require ≥2 within 1°C
- **Station accuracy:** hard-coded airport-level lat/lng in `city_metadata.json`
- **Bias correction:** `bias_correction=true` on all Open-Meteo calls

## Future Implementations
- **Paid ensembles** (Visual Crossing, Tomorrow.io, ECMWF ADS) — estimated +5–10% ROI at $1000+ bankrolls
- **Hong Kong fix** — manual +1°C bias is seasonal; needs per-month calibration or model swap during spring warming
- **Entry window tuning** — test shifting to 24–36h before resolution for better price lag exploitation
- **"Lottery scanner"** — ultra-cheap 0.1¢ bins for long-tail profit
- **Live trading** — wire up Polymarket CLOB API credentials in `config_trading.json` for real order placement
- **Fahrenheit bin-gap snapping** — forecasts can land in unlisted holes between bins; needs nearest-bin-midpoint snap logic in executor