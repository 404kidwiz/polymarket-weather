#!/usr/bin/env python3
"""Fetch deterministic point forecasts from NOAA NWS and Weather Underground.

Neither source gives ensemble probabilities — they each give a single
forecast value (temperature high/low). This is the 'expert opinion' layer.
When the WU forecast, NWS forecast, and ensemble all agree, confidence is
high. When they disagree, that spread is surfaced in the report.

Output JSON: { city: { 'YYYY-MM-DD': { sources: {nws:{...}, wu:{...}},
                                        consensus_high, consensus_low,
                                        source_spread_high, source_spread_low } } }
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

SCRIPT_DIR = Path(__file__).resolve().parent
METADATA_PATH = SCRIPT_DIR.parent / "references" / "city_metadata.json"
CONFIG_PATH = SCRIPT_DIR.parent / "references" / "weather_config.json"
NWS_POINTS_CACHE = "/tmp/nws_points_{city}.json"
NWS_FORECAST_CACHE = "/tmp/nws_forecast_{city}_{date}.json"
WU_CACHE = "/tmp/wu_forecast_{city}_{date}.json"
CACHE_TTL = 1800  # 30 min


def load_config() -> dict:
    with open(CONFIG_PATH) as f:
        raw = f.read()
    # Strip comment keys (not real JSON but we parse charitably)
    lines = [l for l in raw.split('\n') if not l.strip().startswith('"_comment')]
    return json.loads('\n'.join(lines))


def load_metadata() -> dict:
    with open(METADATA_PATH) as f:
        return {k: v for k, v in json.load(f).items() if not k.startswith('_')}


def get_json(url: str, headers: dict | None = None) -> dict | None:
    req = Request(url, headers={
        'User-Agent': 'polymarket-weather-skill/1.0 (contact: skill)',
        **(headers or {})
    })
    try:
        with urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode())
    except (HTTPError, URLError, json.JSONDecodeError) as e:
        print(f"  Request failed {url[:80]}: {e}", file=sys.stderr)
        return None


def load_cache(path: str) -> dict | None:
    if not os.path.exists(path):
        return None
    if time.time() - os.path.getmtime(path) > CACHE_TTL:
        return None
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def save_cache(path: str, data: dict) -> None:
    try:
        with open(path, 'w') as f:
            json.dump(data, f)
    except OSError:
        pass


# --- NOAA NWS ---

def nws_get_grid(city: str, lat: float, lng: float) -> dict | None:
    cache = NWS_POINTS_CACHE.format(city=city.replace(' ', '_'))
    cached = load_cache(cache)
    if cached:
        return cached
    data = get_json(f"https://api.weather.gov/points/{lat},{lng}")
    if data and 'properties' in data:
        props = data['properties']
        result = {
            'forecastHourly': props.get('forecastHourly'),
            'forecast': props.get('forecast'),
            'cwa': props.get('cwa'),
        }
        save_cache(cache, result)
        return result
    return None


def nws_daily_highs_lows(city: str, lat: float, lng: float) -> dict[str, dict[str, float]]:
    """Returns {date: {high: float, low: float}} for next 7 days."""
    today = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    cache = NWS_FORECAST_CACHE.format(city=city.replace(' ', '_'), date=today)
    cached = load_cache(cache)
    if cached:
        return cached

    grid = nws_get_grid(city, lat, lng)
    if not grid or not grid.get('forecastHourly'):
        return {}

    data = get_json(grid['forecastHourly'])
    if not data or 'properties' not in data:
        return {}

    periods = data['properties']['periods']
    by_date: dict[str, list[float]] = {}
    for p in periods:
        date = p['startTime'][:10]
        temp = p['temperature']
        if temp is not None:
            by_date.setdefault(date, []).append(float(temp))
        # NWS hourly is always in the local timezone; unit is in temperatureUnit

    result = {
        d: {'high': max(vals), 'low': min(vals), 'unit': 'fahrenheit'}
        for d, vals in by_date.items()
        if vals
    }
    save_cache(cache, result)
    return result


# --- Weather Underground (The Weather Company v3 API) ---

def wu_daily_highs_lows(
    city: str, lat: float, lng: float, unit: str, api_key: str
) -> dict[str, dict[str, float]]:
    """Returns {date: {high, low}} for up to 5 days. Unit: 'fahrenheit' or 'celsius'."""
    today = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    cache = WU_CACHE.format(city=city.replace(' ', '_'), date=today)
    cached = load_cache(cache)
    if cached:
        return cached

    wu_unit = 'e' if unit == 'fahrenheit' else 'm'
    url = (
        f"https://api.weather.com/v3/wx/forecast/daily/5day"
        f"?geocode={lat},{lng}&format=json&units={wu_unit}"
        f"&language=en-US&apiKey={api_key}"
    )
    data = get_json(url)
    if not data or 'calendarDayTemperatureMax' not in data:
        return {}

    highs = data.get('calendarDayTemperatureMax', [])
    lows = data.get('calendarDayTemperatureMin', [])

    # WU returns day 0 = today, day 1 = tomorrow, etc.
    # Build dates
    from datetime import date, timedelta
    base = date.fromisoformat(today)
    result: dict[str, dict[str, float]] = {}
    for i, (h, lo) in enumerate(zip(highs, lows)):
        if h is None and lo is None:
            continue
        d = str(base + timedelta(days=i))
        result[d] = {
            'high': float(h) if h is not None else None,
            'low': float(lo) if lo is not None else None,
            'unit': unit,
        }

    save_cache(cache, result)
    return result


# --- Combined fetch ---

def fetch_deterministic_all(no_cache: bool = False) -> dict:
    if no_cache:
        # Wipe caches
        import glob
        for p in glob.glob('/tmp/nws_forecast_*.json') + glob.glob('/tmp/wu_forecast_*.json'):
            os.unlink(p)

    config = load_config()
    metadata = load_metadata()
    wu_key = (config.get('wunderground_api_key') or '').strip()
    us_cities = set(k for k, v in config.get('us_city_states', {}).items() if v)

    out: dict[str, dict] = {}
    for city, meta in metadata.items():
        lat, lng, unit = meta['lat'], meta['lng'], meta['unit']
        city_data: dict[str, dict] = {}

        # NOAA NWS (US only)
        nws: dict[str, dict] = {}
        if city in us_cities:
            try:
                nws = nws_daily_highs_lows(city, lat, lng)
            except Exception as e:
                print(f"  NWS failed for {city}: {e}", file=sys.stderr)
            time.sleep(0.2)

        # WU (global if key provided)
        wu: dict[str, dict] = {}
        if wu_key:
            try:
                wu = wu_daily_highs_lows(city, lat, lng, unit, wu_key)
            except Exception as e:
                print(f"  WU failed for {city}: {e}", file=sys.stderr)
            time.sleep(0.15)

        # Merge by date
        all_dates = set(nws.keys()) | set(wu.keys())
        for d in all_dates:
            sources: dict[str, dict] = {}
            if d in nws:
                sources['nws'] = nws[d]
            if d in wu:
                sources['wu'] = wu[d]

            # Consensus high / low: average available sources
            highs = [s['high'] for s in sources.values() if s.get('high') is not None]
            lows  = [s['low']  for s in sources.values() if s.get('low')  is not None]
            city_data[d] = {
                'sources': sources,
                'consensus_high': round(sum(highs) / len(highs), 1) if highs else None,
                'consensus_low':  round(sum(lows)  / len(lows),  1) if lows  else None,
                'source_spread_high': round(max(highs) - min(highs), 1) if len(highs) > 1 else 0.0,
                'source_spread_low':  round(max(lows)  - min(lows),  1) if len(lows)  > 1 else 0.0,
                'n_sources': len(sources),
            }
        out[city] = city_data

    return out


def main() -> int:
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', help='Path to write JSON (default stdout)')
    parser.add_argument('--no-cache', action='store_true')
    args = parser.parse_args()

    data = fetch_deterministic_all(no_cache=args.no_cache)

    out = json.dumps(data, indent=2)
    if args.output:
        with open(args.output, 'w') as f:
            f.write(out)
        cities_with_data = sum(1 for v in data.values() if v)
        print(f"Deterministic forecasts for {cities_with_data} cities written to {args.output}", file=sys.stderr)
    else:
        print(out)
    return 0


if __name__ == '__main__':
    sys.exit(main())
