#!/usr/bin/env python3
"""Fetch Polymarket weather temperature markets via the public Gamma API.

Outputs a JSON list of normalized records to stdout (or --output).
Each record: {city, market_type, resolution_date, bucket, yes_price,
              volume_24h, total_event_volume, event_id, event_slug}
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.request import Request, urlopen

GAMMA_URL = "https://gamma-api.polymarket.com/events"
CACHE_PATH = "/tmp/polymarket_markets_{date}.json"
CACHE_TTL_SECONDS = 300  # 5 minutes

TITLE_RE = re.compile(
    r"^(?P<type>Highest|Lowest)\s+temperature\s+in\s+(?P<city>.+?)\s+on\s+"
    r"(?P<month>[A-Za-z]+)\s+(?P<day>\d{1,2})\??$",
    re.IGNORECASE,
)

# Broader fallback patterns for variant title formats
FALLBACK_RE = re.compile(
    r"(?P<type>Highest|Lowest|Hottest|Coldest)?\s*"
    r"(?:temperature\s+in\s+|temp\s+in\s+)?"
    r"(?P<city>[A-Z][a-zA-Z\s]+?)\s+"
    r"(?:on\s+|for\s+)?"
    r"(?P<month>[A-Za-z]+)\s+(?P<day>\d{1,2})\??$",
    re.IGNORECASE,
)


def fetch_events(limit: int = 500) -> list[dict]:
    """Fetch active, non-closed weather-tagged events from Gamma."""
    params = f"?tag_slug=weather&active=true&closed=false&limit={limit}"
    req = Request(GAMMA_URL + params, headers={"User-Agent": "polymarket-weather-skill/1.0"})
    with urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode())


def parse_event_title(title: str) -> dict | None:
    stripped = title.strip()
    for pat in (TITLE_RE, FALLBACK_RE):
        m = pat.match(stripped)
        if m:
            t = m.group("type")
            if t and t.lower() in ("hottest", "coldest"):
                t = t.title()
            return {
                "market_type": t or "Unknown",
                "city": m.group("city").strip(),
                "month": m.group("month"),
                "day": int(m.group("day")),
            }


def normalize_record(event: dict, market: dict, parsed_title: dict, end_date: str) -> dict | None:
    """Turn one (event, market-bucket) pair into a flat record."""
    try:
        prices = json.loads(market.get("outcomePrices", "[]"))
        outcomes = json.loads(market.get("outcomes", "[]"))
    except (json.JSONDecodeError, TypeError):
        return None

    yes_price = None
    for outcome, price in zip(outcomes, prices):
        if outcome == "Yes":
            try:
                yes_price = float(price)
            except (TypeError, ValueError):
                yes_price = None
            break
    if yes_price is None:
        return None

    return {
        "city": parsed_title["city"],
        "market_type": parsed_title["market_type"],
        "resolution_date": end_date[:10],  # YYYY-MM-DD
        "bucket": market.get("groupItemTitle") or market.get("question") or "?",
        "yes_price": yes_price,
        "volume_24h": float(market.get("volume24hr") or 0),
        "total_event_volume": float(event.get("volume24hr") or 0),
        "event_id": event.get("id"),
        "event_slug": event.get("slug"),
        "condition_id": market.get("conditionId"),
    }


def collect_records(events: list[dict], today_utc: datetime, window_days: int = 2) -> list[dict]:
    """Filter to daily-temperature events resolving in the next `window_days`,
    and flatten into per-bucket records."""
    cutoff_start = today_utc.replace(hour=0, minute=0, second=0, microsecond=0)
    cutoff_end = cutoff_start + timedelta(days=window_days + 1)
    records: list[dict] = []

    for event in events:
        title = event.get("title", "")
        parsed = parse_event_title(title)
        if not parsed:
            continue

        end_iso = event.get("endDate") or ""
        try:
            end_dt = datetime.fromisoformat(end_iso.replace("Z", "+00:00"))
        except ValueError:
            continue
        if not (cutoff_start <= end_dt < cutoff_end):
            continue

        for market in event.get("markets", []):
            rec = normalize_record(event, market, parsed, end_iso)
            if rec:
                records.append(rec)

    return records


def load_cache(date_key: str) -> list[dict] | None:
    path = CACHE_PATH.format(date=date_key)
    if not os.path.exists(path):
        return None
    if time.time() - os.path.getmtime(path) > CACHE_TTL_SECONDS:
        return None
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def save_cache(date_key: str, records: list[dict]) -> None:
    path = CACHE_PATH.format(date=date_key)
    try:
        with open(path, "w") as f:
            json.dump(records, f)
    except OSError:
        pass


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", help="Path to write JSON (default: stdout)")
    parser.add_argument("--window-days", type=int, default=2,
                        help="How many days of future markets to include (default 2)")
    parser.add_argument("--no-cache", action="store_true")
    args = parser.parse_args()

    today = datetime.now(timezone.utc)
    date_key = today.strftime("%Y-%m-%d")

    records = None if args.no_cache else load_cache(date_key)
    if records is None:
        events = fetch_events()
        records = collect_records(events, today, args.window_days)
        save_cache(date_key, records)

    out = json.dumps(records, indent=2)
    if args.output:
        with open(args.output, "w") as f:
            f.write(out)
        print(f"Wrote {len(records)} records to {args.output}", file=sys.stderr)
    else:
        print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
