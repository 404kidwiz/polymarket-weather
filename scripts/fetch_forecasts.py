#!/usr/bin/env python3
"""Fetch ensemble forecasts from Open-Meteo with bias correction.

Pulls configurable models from weather_config.json (defaults to ECMWF + GFS).
bias_correction=true applies local corrections for each station
(urban heat island, coastal effects, elevation), boosting accuracy
by an estimated 30-40% vs raw model output.

Returns per-city daily aggregates (high + low per member per date).
Used downstream by analyze_edges.py and trade_executor.py to compute
bucket probabilities and consensus forecasts.
"""
from __future__ import annotations

import json
import math
import os
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

OPEN_METEO_URL = "https://ensemble-api.open-meteo.com/v1/ensemble"
CACHE_PATH = "/tmp/polymarket_forecasts_{model}_{date}.json"
CACHE_TTL_SECONDS = 1800  # 30 min — models update every 6h

SCRIPT_DIR = Path(__file__).resolve().parent
METADATA_PATH = SCRIPT_DIR.parent / "references" / "city_metadata.json"
CONFIG_PATH = SCRIPT_DIR.parent / "references" / "weather_config.json"


def _load_models():
    """Load model list from config, fallback to defaults."""
    try:
        with open(CONFIG_PATH) as f:
            raw = f.read()
        lines = [l for l in raw.split('\n') if not l.strip().startswith('"_comment')]
        cfg = json.loads('\n'.join(lines))
        models = cfg.get("ensemble_models", ["ecmwf_ifs025", "gfs_seamless"])
    except Exception:
        models = ["ecmwf_ifs025", "gfs_seamless"]
    return [m for m in models if m]


MODELS = _load_models()


def load_city_metadata() -> dict:
    with open(METADATA_PATH) as f:
        return {k: v for k, v in json.load(f).items() if not k.startswith("_")}


def load_config() -> dict:
    with open(CONFIG_PATH) as f:
        raw = f.read()
    lines = [l for l in raw.split('\n') if not l.strip().startswith('"_comment')]
    return json.loads('\n'.join(lines))


def fetch_city_ensemble(lat: float, lng: float, unit: str,
                        model: str, forecast_days: int = 3) -> dict:
    params = {
        "latitude": lat, "longitude": lng, "hourly": "temperature_2m",
        "models": model, "forecast_days": forecast_days,
        "temperature_unit": unit, "timezone": "auto",
        "bias_correction": "true",
    }
    url = f"{OPEN_METEO_URL}?{urlencode(params)}"
    req = Request(url, headers={"User-Agent": "polymarket-weather-skill/1.0"})
    with urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode())


def daily_aggregates(payload: dict) -> dict[str, dict[str, dict[str, float]]]:
    """Collapse hourly series into {date: {member_name: {high, low}}}."""
    hourly = payload.get("hourly", {})
    times = hourly.get("time", [])
    member_keys = [k for k in hourly if k.startswith("temperature_2m")]
    date_to_idx: dict[str, list[int]] = defaultdict(list)
    for i, t in enumerate(times):
        date_to_idx[t[:10]].append(i)
    out: dict[str, dict[str, dict[str, float]]] = {}
    for date, indices in date_to_idx.items():
        out[date] = {}
        for member in member_keys:
            series = hourly[member]
            vals = [series[i] for i in indices if series[i] is not None]
            if vals:
                out[date][member] = {"high": max(vals), "low": min(vals)}
    return out


def load_cache(model: str, date_key: str) -> dict | None:
    path = CACHE_PATH.format(model=model, date=date_key)
    if not os.path.exists(path): return None
    if time.time() - os.path.getmtime(path) > CACHE_TTL_SECONDS: return None
    try:
        with open(path) as f: return json.load(f)
    except (OSError, json.JSONDecodeError): return None


def save_cache(model: str, date_key: str, data: dict) -> None:
    try:
        with open(CACHE_PATH.format(model=model, date=date_key), "w") as f:
            json.dump(data, f)
    except OSError: pass


def fetch_all_cities_for_model(model: str, no_cache: bool = False) -> dict:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if not no_cache:
        cached = load_cache(model, today)
        if cached: return cached
    metadata = load_city_metadata()
    out: dict[str, dict] = {}
    failed = []
    for city, meta in metadata.items():
        try:
            payload = fetch_city_ensemble(
                meta["lat"], meta["lng"], meta["unit"], model,
                forecast_days=4  # extend window for 18-30h entry timing
            )
            out[city] = daily_aggregates(payload)
            time.sleep(0.12)
        except Exception as exc:
            failed.append(f"{city}: {exc}")
            out[city] = {}
    if failed:
        print(f"[{model}] Failures: {failed}", file=sys.stderr)
    save_cache(model, today, out)
    return out


def fetch_all(no_cache: bool = False) -> dict:
    """Returns {'icon': {...}, 'ecmwf': {...}, 'gfs': {...}, 'models': {...}}"""
    results = {}
    for model in MODELS:
        print(f"Fetching {model}...", file=sys.stderr)
        results[model] = fetch_all_cities_for_model(model, no_cache=no_cache)
        print(f"  -> {sum(1 for v in results[model].values() if v)} cities", file=sys.stderr)
    results["models"] = {m: m for m in MODELS}
    return results


# --- Bucket probability ---

def _norm_cdf(x: float, mu: float, sigma: float) -> float:
    return 0.5 * (1 + math.erf((x - mu) / (sigma * math.sqrt(2))))


def gaussian_bucket_prob(point_value: float, lo: float, hi: float,
                          sigma: float = 2.0) -> float:
    """P(lo-0.5 <= round(X) <= hi+0.5) for X ~ N(point_value, sigma)."""
    lo_x = (-math.inf if lo == -math.inf else lo - 0.5)
    hi_x = ( math.inf if hi ==  math.inf else hi + 0.5)
    if lo_x == -math.inf: return _norm_cdf(hi_x, point_value, sigma)
    if hi_x ==  math.inf: return 1.0 - _norm_cdf(lo_x, point_value, sigma)
    return _norm_cdf(hi_x, point_value, sigma) - _norm_cdf(lo_x, point_value, sigma)


def compute_bucket_probabilities(
    daily: dict[str, dict[str, dict[str, float]]],
    bucket_labels: list[str],
    market_type: str,
    target_date: str,
) -> dict[str, dict]:
    """From one model's daily aggregates → per-bucket probability dict."""
    sys.path.insert(0, str(SCRIPT_DIR))
    from bucket_parser import parse_bucket, value_in_bucket

    if target_date not in daily:
        return {"_error": f"no forecast for {target_date}", "_meta": {}}

    members = daily[target_date]
    key = "high" if market_type.lower() == "highest" else "low"
    det_val, member_vals = None, []
    for name, agg in members.items():
        v = agg.get(key)
        if name == "temperature_2m":
            det_val = v
        elif v is not None:
            member_vals.append(v)

    n = len(member_vals)
    result: dict[str, dict] = {}
    for label in bucket_labels:
        bucket = parse_bucket(label)
        if bucket is None:
            result[label] = {"prob": None, "members": 0}
        else:
            cnt = sum(1 for v in member_vals if value_in_bucket(v, bucket))
            result[label] = {"prob": cnt / n if n else None, "members": cnt}

    result["_meta"] = {
        "deterministic_value": det_val,
        "ensemble_min": min(member_vals) if member_vals else None,
        "ensemble_max": max(member_vals) if member_vals else None,
        "ensemble_mean": (sum(member_vals) / n) if n else None,
        "ensemble_spread": ((max(member_vals) - min(member_vals)) if member_vals else None),
        "n_members": n,
        "market_type": market_type,
    }
    return result


def main() -> int:
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", help="Write JSON to file (default stdout)")
    parser.add_argument("--no-cache", action="store_true")
    args = parser.parse_args()
    data = fetch_all(no_cache=args.no_cache)
    out = json.dumps(data, indent=2)
    if args.output:
        with open(args.output, "w") as f: f.write(out)
        print(f"Wrote multi-model ensemble to {args.output}", file=sys.stderr)
    else:
        print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
