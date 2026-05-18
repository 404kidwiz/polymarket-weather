#!/usr/bin/env python3
"""Polymarket Weather Trading Bot

Implements the full trading strategy described in the blog post:
  Fix 1: Correct coordinates (city_metadata.json already has station-level lat/lng)
  Fix 2: Bias-corrected three-model consensus (ICON + ECMWF + GFS) with spread filtering
  Fix 3: Entry timing edge (18-30 hours before resolution)
  Fix 4: Three-bin coverage with strict price filters

Modes:
  paper — logs hypothetical trades to CSV, no real money
  live  — places real orders via Polymarket CLOB API

Usage:
  python trade_executor.py --mode paper [--interval 600]
  python trade_executor.py --mode live --api-key <key> --api-secret <secret> --passphrase <phrase>
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
import signal
import logging
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Optional
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from fetch_forecasts import fetch_all, load_city_metadata, MODELS
from fetch_deterministic import fetch_deterministic_all
from fetch_markets import collect_records, fetch_events
from bucket_parser import parse_bucket, value_in_bucket

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("trade_bot")

# ─── Loading ──────────────────────────────────────────────────────────────────

def load_trading_config() -> dict:
    config_path = SCRIPT_DIR / "config_trading.json"
    with open(config_path) as f:
        return json.load(f)


def load_metadata() -> dict:
    meta_path = SCRIPT_DIR.parent / "references" / "city_metadata.json"
    with open(meta_path) as f:
        raw = json.load(f)
    return {k: v for k, v in raw.items() if not k.startswith("_")}


def load_weather_config() -> dict:
    config_path = SCRIPT_DIR.parent / "references" / "weather_config.json"
    with open(config_path) as f:
        raw = f.read()
    lines = [l for l in raw.split('\n') if not l.strip().startswith('"_comment')]
    return json.loads('\n'.join(lines))


# ─── Time helpers ─────────────────────────────────────────────────────────────

def hours_until_resolution(end_iso: str) -> float:
    """How many hours from now until market resolution?"""
    end_dt = datetime.fromisoformat(end_iso.replace("Z", "+00:00"))
    now = datetime.now(timezone.utc)
    delta = end_dt - now
    return delta.total_seconds() / 3600


def is_in_entry_window(end_iso: str, min_h: float, max_h: float) -> bool:
    """Is this market within the 18–30 hour entry window?"""
    h = hours_until_resolution(end_iso)
    return min_h <= h <= max_h


# ─── Fetch helpers with caching ───────────────────────────────────────────────

_forecast_cache: dict = {}
_forecast_cache_time: float = 0
_DETERMINISTIC_CACHE: dict = {}
_DETERMINISTIC_CACHE_TIME: float = 0
_MARKETS_CACHE: list = []
_MARKETS_CACHE_TIME: float = 0


def get_forecasts(force_refresh: bool = False) -> dict:
    """Get three-model forecasts with 30-min caching."""
    global _forecast_cache, _forecast_cache_time
    now = time.time()
    if not force_refresh and (now - _forecast_cache_time) < 1800:
        return _forecast_cache
    log.info("Fetching three-model forecasts (ICON + ECMWF + GFS)...")
    _forecast_cache = fetch_all(no_cache=True)
    _forecast_cache_time = now
    return _forecast_cache


def get_deterministic(force_refresh: bool = False) -> dict:
    """Get NWS + WU deterministic forecasts with 30-min caching."""
    global _DETERMINISTIC_CACHE, _DETERMINISTIC_CACHE_TIME
    now = time.time()
    if not force_refresh and (now - _DETERMINISTIC_CACHE_TIME) < 1800:
        return _DETERMINISTIC_CACHE
    log.info("Fetching deterministic forecasts (NWS + Weather Underground)...")
    _DETERMINISTIC_CACHE = fetch_deterministic_all(no_cache=True)
    _DETERMINISTIC_CACHE_TIME = now
    return _DETERMINISTIC_CACHE


def get_markets(force_refresh: bool = False) -> list:
    """Get active weather markets with 5-min caching.

    Extends the window to 7 days to catch markets that haven't been
    created yet for today (Poly sometimes posts them late).
    """
    global _MARKETS_CACHE, _MARKETS_CACHE_TIME
    now = time.time()
    if not force_refresh and (now - _MARKETS_CACHE_TIME) < 300:
        return _MARKETS_CACHE
    log.info("Fetching active weather markets from Polymarket Gamma API...")
    events = fetch_events()
    today = datetime.now(timezone.utc)
    _MARKETS_CACHE = collect_records(events, today, window_days=7)
    _MARKETS_CACHE_TIME = now
    return _MARKETS_CACHE


# ─── Three-model consensus ────────────────────────────────────────────────────

def compute_consensus_temp(forecasts: dict, city: str, date: str,
                           market_type: str, metadata: dict) -> Optional[dict]:
    """Compute three-model consensus temperature and spread.

    Returns dict with: consensus_temp, spread, confidence, model_temps
    Or None if insufficient data.
    """
    unit = metadata.get(city, {}).get("unit", "celsius")
    key = "high" if market_type.lower() == "highest" else "low"

    model_temps = {}
    for model_name in MODELS:
        model_data = forecasts.get(model_name, {}).get(city, {})
        if date not in model_data:
            continue
        members = model_data[date]
        det_key = "temperature_2m"
        if det_key in members:
            val = members[det_key].get(key)
            if val is not None:
                model_temps[model_name] = val

    if len(model_temps) < 2:
        return None

    vals = list(model_temps.values())
    spread = max(vals) - min(vals)
    vals_sorted = sorted(vals)

    # Check for close pair (any two within 1°C)
    close_pair = any(
        abs(vals_sorted[i] - vals_sorted[j]) <= 1.0
        for i in range(len(vals_sorted))
        for j in range(i + 1, len(vals_sorted))
    )

    if spread > 3.0:
        confidence = "LOW_SPREAD"
        consensus = vals_sorted[len(vals_sorted) // 2]  # median
    elif close_pair:
        confidence = "HIGH"
        # Average the closest pair
        best = min(
            [(i, j, abs(vals_sorted[i] - vals_sorted[j]))
             for i in range(len(vals_sorted))
             for j in range(i + 1, len(vals_sorted))],
            key=lambda x: x[2],
        )
        consensus = round((vals_sorted[best[0]] + vals_sorted[best[1]]) / 2, 1)
    else:
        confidence = "MEDIUM"
        consensus = round(sum(vals) / len(vals), 1)

    # Apply city-specific bias adjustment (e.g. Hong Kong +1°C)
    bias = load_trading_config().get("city_bias_celsius", {}).get(city, 0)
    if bias:
        consensus += bias

    return {
        "consensus_temp": consensus,
        "spread": round(spread, 1),
        "confidence": confidence,
        "model_temps": {k: round(v, 1) for k, v in model_temps.items()},
    }


# ─── Bin selection (Fix 4: three-bin coverage) ───────────────────────────────

def select_bins(consensus_temp: float, bucket_labels: list[str],
                market_type: str, unit: str) -> list[str]:
    """Select 3 adjacent bins centered on consensus.

    Strategy: center bin + one above + one below.
    If consensus is near an edge (top/bottom bucket), skew toward
    the outlier model reading instead.
    """
    from bucket_parser import parse_bucket as pb

    # Map buckets to their midpoints for distance calculation
    bucket_mids = {}
    for label in bucket_labels:
        b = pb(label)
        if b is None:
            continue
        lo, hi = b
        bucket_mids[label] = (lo + hi) / 2

    if not bucket_mids:
        return []

    # Sort buckets by midpoint
    sorted_buckets = sorted(bucket_mids.items(), key=lambda x: x[1])

    # Find the closest bucket to consensus
    best_label = min(sorted_buckets, key=lambda x: abs(x[1] - consensus_temp))[0]
    best_idx = [b[0] for b in sorted_buckets].index(best_label)

    # Select center + neighbors
    selected = []
    for offset in [-1, 0, 1]:
        idx = best_idx + offset
        if 0 <= idx < len(sorted_buckets):
            selected.append(sorted_buckets[idx][0])

    # If we only got 1 or 2 bins, that's fine — don't force 3 if at edge
    return selected


# ─── Price filter (Fix 4: strict math edge) ──────────────────────────────────

def passes_price_filter(bin_labels: list[str], market_buckets: list[dict],
                        max_combined: float, min_price: float,
                        max_price: float) -> tuple[bool, float, dict]:
    """Check if selected bins pass price filters.

    Returns: (passes, total_cost, bin_details)
    - sum of YES prices must be <= max_combined (e.g. 0.95)
    - each bin must be >= min_price (e.g. 0.01)
    - each bin must be <= max_price (e.g. 0.45)
    """
    details = {}
    total = 0.0

    for label in bin_labels:
        match = next((b for b in market_buckets if b["bucket"] == label), None)
        if match is None:
            return False, 0, {}
        price = match["yes_price"]
        if price < min_price or price > max_price:
            return False, 0, {}
        total += price
        details[label] = price

    if total > max_combined:
        return False, 0, {}

    return True, total, details


# ─── EV calculation ──────────────────────────────────────────────────────────

def compute_ev(bin_labels: list[str], price_details: dict,
               model_probs: dict) -> dict:
    """Compute expected value for a 3-bin coverage trade.

    EV = sum(model_prob for selected bins) - total_cost
    Each leg buys 1 YES share.
    """
    total_cost = sum(price_details.values())
    total_prob = sum(model_probs.get(label, 0) for label in bin_labels)
    ev = total_prob - total_cost
    ev_pct = (ev / total_cost * 100) if total_cost > 0 else 0

    return {
        "total_cost": round(total_cost, 4),
        "total_model_prob": round(total_prob, 4),
        "ev": round(ev, 4),
        "ev_pct": round(ev_pct, 1),
        "per_bin": {
            label: {
                "price": price_details.get(label, 0),
                "model_prob": round(model_probs.get(label, 0), 4),
                "edge": round(model_probs.get(label, 0) - price_details.get(label, 0), 4),
            }
            for label in bin_labels
        },
        "breakeven_hit_rate": round(total_cost / len(bin_labels), 4) if bin_labels else 0,
    }


# ─── Scan loop ────────────────────────────────────────────────────────────────

def scan_opportunities(trading_config: dict, metadata: dict,
                       tconfig: dict) -> list[dict]:
    """Full scan: fetch data, compute consensus, find + score opportunities.

    Returns list of trade opportunities that pass all filters.
    """
    forecasts = get_forecasts()
    deterministic = get_deterministic()
    markets = get_markets()

    if not markets:
        log.warning("No active weather markets found")
        return []

    # Group markets by event
    by_event = {}
    for r in markets:
        key = (r["city"], r["market_type"], r["resolution_date"])
        by_event.setdefault(key, []).append(r)

    trade_cities = set(trading_config.get("trade_cities", []))
    min_h = trading_config.get("entry_window_min_hours", 18)
    max_h = trading_config.get("entry_window_max_hours", 30)
    max_spread = trading_config.get("max_model_spread_celsius", 3.0)
    max_combined = trading_config.get("max_combined_price", 0.95)
    min_price = trading_config.get("min_bin_price", 0.01)
    max_price = trading_config.get("max_bin_price", 0.45)

    opportunities = []

    for (city, mtype, date), buckets in by_event.items():
        # Filter: trade cities only
        if trade_cities and city not in trade_cities:
            continue

        # Filter: entry window (Fix 3)
        end_iso = buckets[0].get("end_iso", "")
        if not end_iso:
            # Reconstruct from resolution_date
            end_iso = f"{date}T23:59:59Z"
        if not is_in_entry_window(end_iso, min_h, max_h):
            continue

        bucket_labels = [b["bucket"] for b in buckets]

        # Compute three-model consensus (Fix 2)
        consensus = compute_consensus_temp(forecasts, city, date, mtype, metadata)
        if consensus is None or consensus["confidence"] == "INSUFFICIENT_DATA":
            log.debug(f"  Skipping {city} {mtype} {date}: insufficient model data")
            continue

        if consensus["spread"] > max_spread:
            log.debug(f"  Skipping {city} {mtype} {date}: model spread {consensus['spread']}° > {max_spread}°")
            continue

        # Select bins (Fix 4: 3-bin coverage)
        unit = metadata.get(city, {}).get("unit", "celsius")
        selected_bins = select_bins(consensus["consensus_temp"], bucket_labels, mtype, unit)
        if len(selected_bins) < 2:
            log.debug(f"  Skipping {city} {mtype} {date}: couldn't select enough bins")
            continue

        # Price filter (Fix 4: strict filters)
        passes, total_cost, price_details = passes_price_filter(
            selected_bins, buckets, max_combined, min_price, max_price
        )
        if not passes:
            log.debug(f"  Skipping {city} {mtype} {date}: price filter failed")
            continue

        # Build model probability dict for selected bins
        # Combine all sources for per-bucket probabilities
        # Use simple ensemble average from forecast data
        model_probs = {}
        for label in selected_bins:
            probs = []
            for model_name in MODELS:
                model_data = forecasts.get(model_name, {}).get(city, {})
                if date in model_data:
                    members = model_data[date]
                    det_key = "temperature_2m"
                    if det_key in members:
                        b = parse_bucket(label)
                        if b:
                            p = compute_bucket_probabilities(
                                model_data, [label], mtype, date
                            )
                            prob = p.get(label, {}).get("prob")
                            if prob is not None:
                                probs.append(prob)
            # Also get from deterministic
            det_city = deterministic.get(city, {}).get(date, {})
            det_value = det_city.get(f"consensus_{'high' if 'highest' in mtype else 'low'}")
            if det_value is not None:
                b = parse_bucket(label)
                if b:
                    from fetch_forecasts import gaussian_bucket_prob
                    sigma = 2.0 if unit == "fahrenheit" else 1.2
                    lo, hi = b
                    p = gaussian_bucket_prob(det_value, lo, hi, sigma=sigma)
                    probs.append(p)

            if probs:
                model_probs[label] = sum(probs) / len(probs)
            else:
                model_probs[label] = 0.0

        ev_data = compute_ev(selected_bins, price_details, model_probs)

        # Require positive EV
        if ev_data["ev"] <= 0:
            log.debug(f"  Skipping {city} {mtype} {date}: negative EV ({ev_data['ev']})")
            continue

        opp = {
            "city": city,
            "market_type": mtype,
            "resolution_date": date,
            "consensus_temp": consensus["consensus_temp"],
            "model_spread": consensus["spread"],
            "model_confidence": consensus["confidence"],
            "model_temps": consensus["model_temps"],
            "selected_bins": selected_bins,
            "bin_prices": price_details,
            "total_cost": ev_data["total_cost"],
            "model_probs": model_probs,
            "ev": ev_data["ev"],
            "ev_pct": ev_data["ev_pct"],
            "breakeven_hit_rate": ev_data["breakeven_hit_rate"],
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "hours_to_resolution": round(hours_until_resolution(end_iso), 1),
        }
        opportunities.append(opp)

    # Sort by EV descending
    opportunities.sort(key=lambda x: -x["ev"])
    return opportunities


# ─── Paper trading ────────────────────────────────────────────────────────────

def paper_trade(opportunity: dict, config: dict) -> dict:
    """Execute a paper trade — log it, don't place real order."""
    csv_path = config.get("paper_output_path", "/tmp/paper_trades.csv")
    max_stake = config.get("max_stake_per_bin", 2.00)

    trade = {
        "timestamp": opportunity["timestamp"],
        "city": opportunity["city"],
        "type": opportunity["market_type"],
        "resolves": opportunity["resolution_date"],
        "bins": "|".join(opportunity["selected_bins"]),
        "consensus_temp": opportunity["consensus_temp"],
        "model_spread": opportunity["model_spread"],
        "bin_prices": "|".join(f"{p:.3f}" for p in opportunity["bin_prices"].values()),
        "total_cost": opportunity["total_cost"],
        "model_probs": "|".join(f"{p:.3f}" for p in opportunity["model_probs"].values()),
        "ev": opportunity["ev"],
        "ev_pct": opportunity["ev_pct"],
        "breakeven_hit_rate": opportunity["breakeven_hit_rate"],
        "hours_to_resolution": opportunity["hours_to_resolution"],
        "confidence": opportunity["model_confidence"],
    }

    file_exists = os.path.exists(csv_path)
    with open(csv_path, "a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=trade.keys())
        if not file_exists:
            writer.writeheader()
        writer.writerow(trade)

    return {"status": "paper_logged", **trade}


# ─── Main loop ────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["paper", "live"], default="paper",
                        help="Trading mode (default: paper)")
    parser.add_argument("--interval", type=int, default=None,
                        help="Scan interval in seconds (overrides config)")
    parser.add_argument("--once", action="store_true",
                        help="Run one scan and exit (for testing)")
    parser.add_argument("--api-key", help="Polymarket CLOB API key (live mode)")
    parser.add_argument("--api-secret", help="Polymarket CLOB API secret (live mode)")
    parser.add_argument("--passphrase", help="Polymarket CLOB API passphrase (live mode)")
    parser.add_argument("--config", default=str(SCRIPT_DIR / "config_trading.json"),
                        help="Path to trading config JSON")
    parser.add_argument("--no-cache", action="store_true",
                        help="Force fresh data fetch")
    args = parser.parse_args()

    trading_config = load_trading_config()
    metadata = load_metadata()
    weather_config = load_weather_config()

    if args.interval:
        trading_config["scan_interval_seconds"] = args.interval

    log.info("=" * 60)
    log.info("Polymarket Weather Trading Bot v3")
    log.info(f"Mode: {args.mode}")
    log.info(f"Bankroll: ${trading_config.get('bankroll', 0):.2f}")
    log.info(f"Entry window: {trading_config.get('entry_window_min_hours', 18)}–"
             f"{trading_config.get('entry_window_max_hours', 30)}h before resolution")
    log.info(f"Models: {' + '.join(MODELS)}")
    log.info(f"Trade cities: {', '.join(trading_config.get('trade_cities', []))}")
    log.info("=" * 60)

    if args.mode == "live" and not (args.api_key and args.api_secret):
        log.error("Live mode requires --api-key and --api-secret")
        sys.exit(1)

    # Allow graceful shutdown
    running = True
    def handle_sig(signum, frame):
        nonlocal running
        log.info(f"\nReceived signal {signum}, shutting down...")
        running = False
    signal.signal(signal.SIGINT, handle_sig)
    signal.signal(signal.SIGTERM, handle_sig)

    scan_count = 0
    while running:
        scan_count += 1
        log.info(f"--- Scan #{scan_count} at {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} ---")

        try:
            opps = scan_opportunities(trading_config, metadata, weather_config)

            if opps:
                log.info(f"Found {len(opps)} opportunities:")
                for i, opp in enumerate(opps[:5]):  # Log top 5
                    log.info(f"  [{i+1}] {opp['city']} {opp['market_type']} "
                             f"({opp['resolution_date']}) | "
                             f"Consensus: {opp['consensus_temp']}° "
                             f"| Spread: {opp['model_spread']}° "
                             f"| EV: +${opp['ev']:.3f} ({opp['ev_pct']}%) "
                             f"| Bins: {opp['selected_bins']} "
                             f"| Confidence: {opp['model_confidence']}")

                    if opp["ev_pct"] < 5:
                        log.info(f"    (Skipping: EV too low)")
                        continue

                    if args.mode == "paper":
                        result = paper_trade(opp, trading_config)
                        log.info(f"    -> Paper traded: ${result['total_cost']:.3f} total cost")
                    else:
                        log.info(f"    -> LIVE mode: would trade (not implemented in this version)")

                    if i >= 4:
                        log.info(f"  ... and {len(opps) - 5} more")
            else:
                log.info("No actionable opportunities this scan.")

        except Exception as e:
            log.error(f"Scan error: {e}", exc_info=True)

        if args.once:
            break

        interval = trading_config.get("scan_interval_seconds", 600)
        log.info(f"Next scan in {interval}s...")
        time.sleep(interval)

    log.info("Bot stopped.")


if __name__ == "__main__":
    sys.exit(main())