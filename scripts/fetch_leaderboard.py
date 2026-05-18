#!/usr/bin/env python3
"""Fetch Polymarket weather leaderboard (top traders + biggest wins for today).

The leaderboard page is server-rendered, so we fetch the HTML and parse the
relevant blocks out. Outputs JSON: {top_traders: [...], biggest_wins: [...]}.

Each top_trader: {rank, handle, address, profit, volume}
Each biggest_win: {rank, trader, address, market, cost, payout}
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import time
from urllib.request import Request, urlopen

LEADERBOARD_BASE = "https://polymarket.com/leaderboard/weather"
CACHE_PATH = "/tmp/polymarket_leaderboard_{window}_{date}.html"
CACHE_TTL_SECONDS = 900  # 15 minutes

WINDOWS = ("today", "weekly", "monthly", "all")

# Money parser: handles "+$2,054", "$1,719", "$33,916", "—"
MONEY_RE = re.compile(r"\$([\d,]+(?:\.\d+)?)")


def parse_money(token: str) -> float | None:
    """Parse '$1,234' / '+$1,234' / '—' into a float (USD)."""
    token = token.strip()
    if not token or token in ("—", "-", "–"):
        return None
    sign = -1 if token.startswith("-") else 1
    m = MONEY_RE.search(token)
    if not m:
        return None
    try:
        return sign * float(m.group(1).replace(",", ""))
    except ValueError:
        return None


def fetch_html(window: str = "today", force: bool = False) -> str:
    from datetime import datetime, timezone
    if window not in WINDOWS:
        raise ValueError(f"Invalid window {window!r}, must be one of {WINDOWS}")
    date_key = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    path = CACHE_PATH.format(window=window, date=date_key)

    if not force and os.path.exists(path):
        if time.time() - os.path.getmtime(path) < CACHE_TTL_SECONDS:
            with open(path) as f:
                return f.read()

    url = f"{LEADERBOARD_BASE}/{window}/profit"
    req = Request(url, headers={
        "User-Agent": "Mozilla/5.0 (polymarket-weather-skill/1.0)",
        "Accept": "text/html",
    })
    with urlopen(req, timeout=30) as resp:
        body = resp.read().decode("utf-8", errors="replace")
    try:
        with open(path, "w") as f:
            f.write(body)
    except OSError:
        pass
    return body


# --- HTML helpers ---

TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")


def strip_tags(s: str) -> str:
    return WS_RE.sub(" ", html.unescape(TAG_RE.sub(" ", s))).strip()


# Profile link pattern: /profile/0x<40 hex>
PROFILE_LINK_RE = re.compile(
    r'<a[^>]+href="/profile/(0x[0-9a-fA-F]+)"[^>]*>(.*?)</a>',
    re.DOTALL,
)


def parse_top_traders(page_html: str) -> list[dict]:
    """Parse the ordered-list of top traders.

    Structure in source: <ol> with <li> entries. Each <li> contains a profile
    link (handle) and two money tokens (profit, volume).
    """
    # Top traders block is the first <ol> on the leaderboard page.
    ol_match = re.search(r"<ol[^>]*>(.*?)</ol>", page_html, re.DOTALL)
    if not ol_match:
        return []

    ol_body = ol_match.group(1)
    li_blocks = re.findall(r"<li[^>]*>(.*?)</li>", ol_body, re.DOTALL)
    traders: list[dict] = []
    for idx, li in enumerate(li_blocks, start=1):
        link_match = PROFILE_LINK_RE.search(li)
        if not link_match:
            continue
        address = link_match.group(1)
        handle = strip_tags(link_match.group(2)) or address

        # After the handle link, the remaining text holds the money tokens.
        text = strip_tags(li)
        # Drop the handle from the text so we don't pick it up by accident
        if handle != address and handle in text:
            text = text.replace(handle, " ", 1)
        moneys = MONEY_RE.findall(text)
        profit = parse_money("$" + moneys[0]) if moneys else None
        volume = parse_money("$" + moneys[1]) if len(moneys) > 1 else None

        traders.append({
            "rank": idx,
            "handle": handle if handle != address else None,
            "address": address,
            "profit": profit,
            "volume": volume,
        })
    return traders


def parse_biggest_wins(page_html: str) -> list[dict]:
    """Parse the 'Biggest wins today' section.

    Each row is a numbered entry containing a profile link (trader),
    an event link (market title), and two dollar amounts (cost, payout).
    """
    # Anchor on the section heading
    section_match = re.search(
        r"Biggest wins today(.*?)(?:</main>|</footer>|Polymarket operates globally)",
        page_html,
        re.DOTALL,
    )
    if not section_match:
        return []
    section = section_match.group(1)

    # Each entry begins with a digit-prefixed profile anchor. Split on profile
    # anchors and process pairs.
    profile_iter = list(PROFILE_LINK_RE.finditer(section))
    event_link_re = re.compile(
        r'<a[^>]+href="(/event/[^"]+)"[^>]*>(.*?)</a>', re.DOTALL
    )

    wins: list[dict] = []
    for i, pm in enumerate(profile_iter):
        start = pm.start()
        end = profile_iter[i + 1].start() if i + 1 < len(profile_iter) else len(section)
        chunk = section[start:end]

        trader_addr = pm.group(1)
        trader_handle = strip_tags(pm.group(2)) or trader_addr

        ev = event_link_re.search(chunk)
        if not ev:
            continue
        market_slug = ev.group(1)
        market_title = strip_tags(ev.group(2))

        # Money tokens are after the event link
        tail = chunk[ev.end():]
        tail_text = strip_tags(tail)
        moneys = MONEY_RE.findall(tail_text)
        cost = parse_money("$" + moneys[0]) if moneys else None
        payout = parse_money("$" + moneys[1]) if len(moneys) > 1 else None

        wins.append({
            "rank": len(wins) + 1,
            "trader": trader_handle if trader_handle != trader_addr else None,
            "address": trader_addr,
            "market": market_title,
            "market_url": "https://polymarket.com" + market_slug,
            "cost": cost,
            "payout": payout,
            "net": (payout - cost) if (cost is not None and payout is not None) else None,
        })
    return wins


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", help="Path to write JSON (default: stdout)")
    parser.add_argument("--window", default="today", choices=WINDOWS,
                        help="Leaderboard period (default: today)")
    parser.add_argument("--no-cache", action="store_true")
    args = parser.parse_args()

    page_html = fetch_html(window=args.window, force=args.no_cache)
    data = {
        "window": args.window,
        "top_traders": parse_top_traders(page_html),
        "biggest_wins": parse_biggest_wins(page_html),
    }

    out = json.dumps(data, indent=2)
    if args.output:
        with open(args.output, "w") as f:
            f.write(out)
        print(
            f"[{args.window}] Wrote {len(data['top_traders'])} traders, "
            f"{len(data['biggest_wins'])} wins to {args.output}",
            file=sys.stderr,
        )
    else:
        print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
