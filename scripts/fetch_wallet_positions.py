#!/usr/bin/env python3
"""Fetch current open positions for top weather-leaderboard wallets, filter to
Polymarket weather markets, and aggregate per bucket.

Workflow:
  1. Load the union of wallet addresses from today's + weekly leaderboards
     (weekly = proven multi-day winners, today = freshest activity).
  2. For each wallet, GET data-api.polymarket.com/positions?user=ADDR
  3. Filter positions to (a) conditionIds that are in our markets data
     (b) outcome == "Yes" (only LONG positions matter for "this bucket will win")
  4. Aggregate per (city, market_type, resolution_date, bucket): total size,
     wallet count, avg avgPrice (size-weighted), total cashPnl so far.

Inputs:
  --markets PATH         JSON output from fetch_markets.py (with condition_id)
  --leaderboards PATH... one or more leaderboard JSONs (today + weekly typical)
Output: JSON list of bucket-level smart-money signals.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request, urlopen

DATA_API = "https://data-api.polymarket.com/positions"
CACHE_PATH = "/tmp/polymarket_positions_{addr}_{date}.json"
CACHE_TTL_SECONDS = 600  # 10 min


def fetch_positions(address: str, no_cache: bool = False) -> list[dict]:
    date_key = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    cache = CACHE_PATH.format(addr=address.lower(), date=date_key)
    if not no_cache and os.path.exists(cache):
        if time.time() - os.path.getmtime(cache) < CACHE_TTL_SECONDS:
            try:
                with open(cache) as f:
                    return json.load(f)
            except (OSError, json.JSONDecodeError):
                pass

    url = f"{DATA_API}?user={address}&limit=500"
    req = Request(url, headers={"User-Agent": "polymarket-weather-skill/1.0"})
    try:
        with urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode())
    except Exception as exc:
        print(f"  positions fetch failed for {address}: {exc}", file=sys.stderr)
        return []

    if not isinstance(data, list):
        data = []
    try:
        with open(cache, "w") as f:
            json.dump(data, f)
    except OSError:
        pass
    return data


def build_condition_map(markets: list[dict]) -> dict[str, dict]:
    """conditionId -> market record (so we can join positions back to a bucket)."""
    return {r["condition_id"]: r for r in markets if r.get("condition_id")}


def aggregate_smart_money(
    markets: list[dict],
    leaderboards: list[dict],
    no_cache: bool = False,
) -> dict:
    """Return:
       { '<city>|<type>|<date>|<bucket>': {
            wallets: [{handle, address, size, avg_price, pnl}],
            total_size, n_wallets, weighted_avg_price, total_pnl
       } }
       plus a list of all unique wallets queried.
    """
    cond_map = build_condition_map(markets)
    wallets_seen: dict[str, dict] = {}  # addr -> {handle, source_windows}
    for lb in leaderboards:
        window = lb.get("window", "unknown")
        for t in lb.get("top_traders", []):
            addr = t.get("address", "").lower()
            if not addr:
                continue
            existing = wallets_seen.setdefault(
                addr,
                {"address": addr, "handle": t.get("handle"), "source_windows": []},
            )
            if window not in existing["source_windows"]:
                existing["source_windows"].append(window)
            if t.get("handle") and not existing.get("handle"):
                existing["handle"] = t.get("handle")

    print(f"Tracking {len(wallets_seen)} unique wallets", file=sys.stderr)

    # bucket_key -> list of {wallet_meta, size, avg_price, cash_pnl}
    per_bucket: dict[str, list[dict]] = defaultdict(list)
    wallets_with_weather: set[str] = set()

    for addr, meta in wallets_seen.items():
        positions = fetch_positions(addr, no_cache=no_cache)
        relevant = 0
        for pos in positions:
            cid = pos.get("conditionId")
            if cid not in cond_map:
                continue
            # Only Yes-side longs - "I'm betting this bucket WILL win"
            outcome = (pos.get("outcome") or "").lower()
            if outcome != "yes":
                continue
            size = float(pos.get("size") or 0)
            if size <= 0:
                continue
            relevant += 1
            market = cond_map[cid]
            key = "|".join([
                market["city"], market["market_type"],
                market["resolution_date"], market["bucket"],
            ])
            per_bucket[key].append({
                "wallet": meta,
                "size": size,
                "avg_price": float(pos.get("avgPrice") or 0),
                "cur_price": float(pos.get("curPrice") or 0),
                "cash_pnl": float(pos.get("cashPnl") or 0),
            })
        if relevant:
            wallets_with_weather.add(addr)
        time.sleep(0.1)  # be polite

    aggregated: dict[str, dict] = {}
    for key, entries in per_bucket.items():
        total_size = sum(e["size"] for e in entries)
        weighted_avg = (
            sum(e["size"] * e["avg_price"] for e in entries) / total_size
            if total_size else 0
        )
        total_pnl = sum(e["cash_pnl"] for e in entries)
        aggregated[key] = {
            "total_size": total_size,
            "n_wallets": len(entries),
            "weighted_avg_price": weighted_avg,
            "total_cash_pnl": total_pnl,
            "entries": [
                {
                    "handle": e["wallet"].get("handle") or e["wallet"]["address"][:10] + "...",
                    "address": e["wallet"]["address"],
                    "size": e["size"],
                    "avg_price": e["avg_price"],
                    "cash_pnl": e["cash_pnl"],
                    "source_windows": e["wallet"]["source_windows"],
                }
                for e in sorted(entries, key=lambda x: -x["size"])
            ],
        }

    return {
        "wallets_tracked": len(wallets_seen),
        "wallets_with_open_weather_positions": len(wallets_with_weather),
        "buckets": aggregated,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--markets", required=True)
    parser.add_argument("--leaderboards", nargs="+", required=True)
    parser.add_argument("--output", help="Path to write JSON (default: stdout)")
    parser.add_argument("--no-cache", action="store_true")
    args = parser.parse_args()

    markets = json.load(open(args.markets))
    leaderboards = [json.load(open(p)) for p in args.leaderboards]

    data = aggregate_smart_money(markets, leaderboards, no_cache=args.no_cache)
    out = json.dumps(data, indent=2)
    if args.output:
        with open(args.output, "w") as f:
            f.write(out)
        print(
            f"Wrote smart-money aggregation: {len(data['buckets'])} buckets with positions "
            f"({data['wallets_with_open_weather_positions']}/{data['wallets_tracked']} wallets active)",
            file=sys.stderr,
        )
    else:
        print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
