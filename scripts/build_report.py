#!/usr/bin/env python3
"""Build the daily Polymarket Weather Intelligence Report (.xlsx).

Orchestrates all data fetchers, runs edge analysis, and produces an 8-sheet workbook.

Sheets:
  1. 🎯 Top Picks        — actionable edges only (not near-resolved, edge > 3%, sorted by tier + edge)
  2. 📊 Summary          — one row per event; crowd vs combined model consensus
  3. 📈 All Markets       — every bucket with per-source probabilities + edge
  4. 🌤  Forecasts         — deterministic + ensemble summary per city
  5. 💰 Smart Money       — tracked top-wallet open positions in weather markets
  6. 🏆 Top Winners Today — daily weather leaderboard
  7. 🏆 Top Winners Week  — weekly weather leaderboard
  8. 🥇 Biggest Wins      — largest individual weather wins today
  9. 📖 Method & Caveats  — explanatory prose

Usage: python scripts/build_report.py [--output PATH] [--no-cache]
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from openpyxl import Workbook
from openpyxl.formatting.rule import ColorScaleRule, CellIsRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

SCRIPT_DIR = Path(__file__).resolve().parent

# ─── Palette ────────────────────────────────────────────────────────────────
HDR = PatternFill("solid", start_color="1F497D")   # dark blue header
ZEBRA = PatternFill("solid", start_color="F2F2F2") # alt row
HIGH_TIER = PatternFill("solid", start_color="C6EFCE")   # green — HIGH confidence
MED_TIER  = PatternFill("solid", start_color="FFEB9C")   # yellow — MEDIUM
LOW_TIER  = PatternFill("solid", start_color="FFFFFF")   # white  — LOW
GOLD   = PatternFill("solid", start_color="FFD700")
SILVER = PatternFill("solid", start_color="C0C0C0")
BRONZE = PatternFill("solid", start_color="CD7F32")
THIN = Border(
    left=Side(style="thin", color="D9D9D9"),
    right=Side(style="thin", color="D9D9D9"),
    top=Side(style="thin", color="D9D9D9"),
    bottom=Side(style="thin", color="D9D9D9"),
)
FONT = "Arial"
MONEY_FMT = '"$"#,##0;("$"#,##0);"-"'
PCT_FMT   = "0.0%"
EDGE_FMT  = '+0.0%;-0.0%;"-"'


# ─── Helpers ────────────────────────────────────────────────────────────────

def _run(script: str, *extra_args: str) -> dict | list:
    cmd = [sys.executable, str(SCRIPT_DIR / script), *extra_args]
    result = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return json.loads(result.stdout)


def _hdr(ws, n: int, height: int = 24) -> None:
    for c in range(1, n + 1):
        cell = ws.cell(row=1, column=c)
        cell.font = Font(name=FONT, bold=True, color="FFFFFF", size=10)
        cell.fill = HDR
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = THIN
    ws.row_dimensions[1].height = height
    ws.freeze_panes = "A2"


def _zebra(ws, start: int, end: int, n: int) -> None:
    for r in range(start, end + 1):
        if (r - start) % 2 == 1:
            for c in range(1, n + 1):
                ws.cell(row=r, column=c).fill = ZEBRA


def _autofit(ws, n: int, mn: int = 11, mx: int = 38) -> None:
    for col in range(1, n + 1):
        letter = get_column_letter(col)
        longest = max(
            (len(str(cell.value)) for cell in ws[letter] if cell.value is not None),
            default=0,
        )
        ws.column_dimensions[letter].width = max(mn, min(mx, longest + 2))


def _body_font(ws, start: int, end: int, n: int) -> None:
    for r in range(start, end + 1):
        for c in range(1, n + 1):
            ws.cell(row=r, column=c).font = Font(name=FONT, size=10)


def _tier_fill(tier: str) -> PatternFill:
    return {"HIGH": HIGH_TIER, "MEDIUM": MED_TIER}.get(tier, LOW_TIER)


# ─── Sheet 1: Top Picks ─────────────────────────────────────────────────────

TIER_ORDER = {"HIGH": 0, "MEDIUM": 1, "LOW": 2, "—": 3, "RESOLVED": 4}

def build_top_picks(wb: Workbook, analysis: dict) -> None:
    ws = wb.create_sheet("🎯 Top Picks")
    headers = [
        "City", "Type", "Resolves", "Bucket",
        "Market %", "Combined Model %", "Edge",
        "WU %", "NWS %", "ECMWF %", "GFS %", "ICON %",
        "Source Agreement", "Smart Money Wallets", "SM Size ($)", "Tier",
    ]
    ws.append(headers)
    _hdr(ws, len(headers))

    picks = [
        b for b in analysis["buckets"]
        if not b.get("near_resolved")
        and b.get("edge") is not None
        and b["edge"] > 0.03
    ]
    picks.sort(key=lambda x: (TIER_ORDER.get(x["confidence_tier"], 9), -x["edge"]))

    for p in picks:
        ws.append([
            p["city"], p["market_type"], p["resolution_date"], p["bucket"],
            p["crowd_price"],
            p["combined_model_prob"],
            p["edge"],
            p["wu_prob"],
            p["nws_prob"],
            p.get("ecmwf_ensemble_prob"),
            p.get("gfs_ensemble_prob"),
            p.get("icon_prob"),
            p["source_agreement"],
            p["smart_money_wallets"],
            p["smart_money_size"] or None,
            p["confidence_tier"],
        ])

    last = len(picks) + 1
    for r in range(2, last + 1):
        for col in (5, 6, 7, 8, 9, 10, 11, 12):
            ws.cell(row=r, column=col).number_format = PCT_FMT
        ws.cell(row=r, column=7).number_format = EDGE_FMT
        ws.cell(row=r, column=15).number_format = MONEY_FMT
        # Tier fill
        tier = ws.cell(row=r, column=15).value
        for c in range(1, len(headers) + 1):
            ws.cell(row=r, column=c).fill = _tier_fill(tier or "")

    _body_font(ws, 2, last, len(headers))
    _autofit(ws, len(headers))


# ─── Sheet 2: Summary ───────────────────────────────────────────────────────

def build_summary(wb: Workbook, analysis: dict) -> None:
    ws = wb.create_sheet("📊 Summary")
    headers = [
        "City", "Type", "Resolves", "Near Resolved?",
        "Crowd Consensus Bucket", "Crowd %",
        "Model Consensus Bucket", "Combined Model %",
        "Edge (Model−Crowd)", "Sources Used",
        "Det Consensus", "ICON Mean", "ECMWF Mean", "GFS Mean",
        "ECMWF Spread", "24h Volume ($)",
    ]
    ws.append(headers)
    _hdr(ws, len(headers))

    events = sorted(
        analysis["events"],
        key=lambda e: (e.get("near_resolved", False), -(e.get("crowd_consensus_price") or 0)),
    )
    for e in events:
        edge = None
        mp = e.get("model_consensus_prob")
        cp = e.get("crowd_consensus_price")
        if mp is not None and cp is not None:
            edge = mp - cp
        ws.append([
            e["city"], e["market_type"], e["resolution_date"],
            "✓" if e.get("near_resolved") else "",
            e.get("crowd_consensus_bucket"),    cp,
            e.get("model_consensus_bucket"),    mp,
            edge,
            ", ".join(e.get("sources_available", [])),
            e.get("det_consensus"),
            e.get("icon_det"),
            e.get("ecmwf_ensemble_mean"),
            e.get("gfs_ensemble_mean"),
            e.get("ecmwf_ensemble_spread"),
            None,  # placeholder for 24h vol (not in event meta)
        ])

    last = len(events) + 1
    for r in range(2, last + 1):
        ws.cell(row=r, column=6).number_format = PCT_FMT
        ws.cell(row=r, column=8).number_format = PCT_FMT
        ws.cell(row=r, column=9).number_format = EDGE_FMT

    _zebra(ws, 2, last, len(headers))
    if last >= 2:
        ws.conditional_formatting.add(
            f"F2:F{last}",
            ColorScaleRule(start_type="num", start_value=0, start_color="F8696B",
                           mid_type="num", mid_value=0.5, mid_color="FFEB84",
                           end_type="num", end_value=1, end_color="63BE7B"),
        )
    _body_font(ws, 2, last, len(headers))
    _autofit(ws, len(headers))


# ─── Sheet 3: All Markets ───────────────────────────────────────────────────

def build_all_markets(wb: Workbook, analysis: dict) -> None:
    ws = wb.create_sheet("📈 All Markets")
    headers = [
        "City", "Type", "Resolves", "Bucket",
        "Market %", "Combined %", "Edge",
        "WU %", "NWS %", "ECMWF %", "GFS %", "ICON %",
        "Agreement", "SM Wallets", "SM Size", "Tier",
    ]
    ws.append(headers)
    _hdr(ws, len(headers))

    rows = sorted(
        analysis["buckets"],
        key=lambda b: (b["city"], b["market_type"], b["resolution_date"], -(b.get("crowd_price") or 0)),
    )
    for b in rows:
        ws.append([
            b["city"], b["market_type"], b["resolution_date"], b["bucket"],
            b["crowd_price"], b.get("combined_model_prob"), b.get("edge"),
            b.get("wu_prob"), b.get("nws_prob"),
            b.get("ecmwf_ensemble_prob"), b.get("gfs_ensemble_prob"),
            b.get("icon_prob"),
            b.get("source_agreement"), b.get("smart_money_wallets", 0),
            b.get("smart_money_size") or None,
            b.get("confidence_tier"),
        ])

    last = len(rows) + 1
    for r in range(2, last + 1):
        for col in (5, 6, 7, 8, 9, 10, 11, 12):
            ws.cell(row=r, column=col).number_format = PCT_FMT
        ws.cell(row=r, column=7).number_format = EDGE_FMT
        ws.cell(row=r, column=15).number_format = MONEY_FMT

    _zebra(ws, 2, last, len(headers))
    _body_font(ws, 2, last, len(headers))
    _autofit(ws, len(headers))


# ─── Sheet 4: Forecasts ─────────────────────────────────────────────────────

def build_forecasts(wb: Workbook, analysis: dict, deterministic: dict) -> None:
    ws = wb.create_sheet("🌤 Forecasts")
    headers = [
        "City", "Type", "Resolves",
        "WU Forecast", "NWS Forecast",
        "Det Consensus", "Det Source Spread",
        "ICON Mean", "ICON Spread",
        "ECMWF Mean", "ECMWF Spread", "ECMWF Members",
        "GFS Mean", "GFS Spread", "GFS Members",
        "Model Consensus", "Model Spread", "Confidence",
        "Sources Active",
    ]
    ws.append(headers)
    _hdr(ws, len(headers))

    for e in sorted(analysis["events"], key=lambda x: (x["city"], x["market_type"])):
        ws.append([
            e["city"], e["market_type"], e["resolution_date"],
            e.get("wu_value"), e.get("nws_value"),
            e.get("det_consensus"), e.get("det_source_spread"),
            e.get("icon_mean"), e.get("icon_spread"),
            e.get("ecmwf_mean"), e.get("ecmwf_spread"), e.get("ecmwf_n"),
            e.get("gfs_mean"), e.get("gfs_spread"),
            None,   # gfs_n not in event meta — ok
            e.get("model_consensus_temp"),
            e.get("model_spread"),
            e.get("model_confidence"),
            ", ".join(e.get("sources_available", [])),
        ])

    last = len(analysis["events"]) + 1
    _zebra(ws, 2, last, len(headers))
    _body_font(ws, 2, last, len(headers))
    _autofit(ws, len(headers))


# ─── Sheet 5: Smart Money ───────────────────────────────────────────────────

def build_smart_money(wb: Workbook, smart_money: dict) -> None:
    ws = wb.create_sheet("💰 Smart Money")
    headers = [
        "City", "Type", "Resolves", "Bucket",
        "Wallets Long", "Total Size (shares)", "Weighted Avg Buy Price",
        "Unrealised P&L ($)", "Top Wallet",
    ]
    ws.append(headers)
    _hdr(ws, len(headers))

    buckets = smart_money.get("buckets", {})
    rows = []
    for key, val in buckets.items():
        parts = key.split("|")
        if len(parts) != 4:
            continue
        city, mtype, date, bucket = parts
        top_entry = val.get("entries", [{}])[0]
        rows.append((city, mtype, date, bucket, val, top_entry))

    rows.sort(key=lambda x: -x[4].get("total_size", 0))
    for city, mtype, date, bucket, val, top in rows:
        ws.append([
            city, mtype, date, bucket,
            val.get("n_wallets", 0),
            val.get("total_size"),
            val.get("weighted_avg_price"),
            val.get("total_cash_pnl"),
            top.get("handle") or (top.get("address", "")[:12] + "..."),
        ])

    last = len(rows) + 1
    for r in range(2, last + 1):
        ws.cell(row=r, column=7).number_format = '"$"0.000'
        ws.cell(row=r, column=8).number_format = MONEY_FMT

    _zebra(ws, 2, last, len(headers))
    _body_font(ws, 2, last, len(headers))
    _autofit(ws, len(headers))


# ─── Leaderboard sheet (shared logic) ───────────────────────────────────────

def build_leaderboard(wb: Workbook, name: str, traders: list[dict]) -> None:
    ws = wb.create_sheet(name)
    headers = ["Rank", "Trader", "Address", "Profit ($)", "Volume ($)"]
    ws.append(headers)
    _hdr(ws, len(headers))

    for t in traders:
        handle = t.get("handle") or (t["address"][:10] + "...")
        ws.append([t["rank"], handle, t["address"], t.get("profit"), t.get("volume")])

    last = len(traders) + 1
    for r in range(2, last + 1):
        ws.cell(row=r, column=4).number_format = MONEY_FMT
        ws.cell(row=r, column=5).number_format = MONEY_FMT
        ws.cell(row=r, column=1).alignment = Alignment(horizontal="center")

    if len(traders) >= 1: ws.cell(row=2, column=1).fill = GOLD
    if len(traders) >= 2: ws.cell(row=3, column=1).fill = SILVER
    if len(traders) >= 3: ws.cell(row=4, column=1).fill = BRONZE

    _zebra(ws, 5, last, len(headers))
    _body_font(ws, 2, last, len(headers))
    _autofit(ws, len(headers))


# ─── Sheet 8: Biggest Wins ──────────────────────────────────────────────────

def build_biggest_wins(wb: Workbook, wins: list[dict]) -> None:
    ws = wb.create_sheet("🥇 Biggest Wins Today")
    headers = ["Rank", "Trader", "Market", "Cost ($)", "Payout ($)", "Net ($)"]
    ws.append(headers)
    _hdr(ws, len(headers))

    for w in wins:
        handle = w.get("trader") or (w["address"][:10] + "...")
        ws.append([w["rank"], handle, w["market"], w.get("cost"), w.get("payout"), w.get("net")])

    last = len(wins) + 1
    for r in range(2, last + 1):
        for c in (4, 5, 6): ws.cell(row=r, column=c).number_format = MONEY_FMT

    _zebra(ws, 2, last, len(headers))
    _body_font(ws, 2, last, len(headers))
    _autofit(ws, len(headers))


# ─── Sheet 9: Method ────────────────────────────────────────────────────────

def build_method(wb: Workbook, date: str, config: dict) -> None:
    ws = wb.create_sheet("📖 Method & Caveats")
    ws["A1"] = f"Polymarket Weather Intelligence Report — {date}"
    ws["A1"].font = Font(name=FONT, bold=True, size=14, color="1F497D")

    wu_key = (config.get("wunderground_api_key") or "").strip()
    wu_status = "✅ ACTIVE (add to weather_config.json)" if wu_key else \
                "⚠️  NOT CONFIGURED — add free key at wunderground.com/member/api-keys"
    weights = config.get("weights", {})

    blocks = [
        ("Data Sources", (
            f"Weather Underground (WU): {wu_status}\n"
            "NOAA NWS hourly: ✅ ACTIVE — US cities only, HRRR/NAM-blended, free\n"
            "ICON-D2 ensemble: ✅ ACTIVE — 2.2km, 6h steps, excellent short-range (Open-Meteo)\n"
            "ECMWF IFS 0.25° ensemble: ✅ ACTIVE — 51-member global ensemble (Open-Meteo)\n"
            "GFS seamless ensemble: ✅ ACTIVE — 31-member ensemble (Open-Meteo)\n\n"
            "Source weights (from weather_config.json):\n"
            + "\n".join(f"  {k}: {v:.0%}" for k, v in weights.items())
        )),
        ("Three-Model Consensus (v3)", (
            "The bot runs ICON-D2, ECMWF IFS, and GFS in parallel. "
            "If any two models agree within 1°C, the average of those two is used. "
            "If all three agree within 3°C, the mean is used. "
            "If spread exceeds 3°C, the market is skipped entirely.\n\n"
            "bias_correction=true is enabled on all Open-Meteo calls, applying "
            "local corrections for urban heat island, coastal effects, and elevation."
        )),
        ("Station accuracy", (
            "Resolution coordinates are set to the actual airport/station used by each "
            "Polymarket market (see references/city_metadata.json). This is critical — "
            "using city-center coordinates for Tokyo vs RJTT Haneda, for instance, "
            "produces different forecasts. If Polymarket changes a resolution station, "
            "update city_metadata.json to match."
        )),
        ("Why Wunderground?", (
            "Community consensus among successful Polymarket weather traders is that WU "
            "provides the most accurate single-point temperature forecast, because it blends "
            "the NWS model output with corrections from the Personal Weather Station (PWS) "
            "network — including stations near the exact airports Polymarket resolves against. "
            "A free API key is available at wunderground.com/member/api-keys."
        )),
        ("How probabilities are calculated", (
            "Ensemble (ECMWF/GFS): each of the 51/31 members votes on whether the daily "
            "high or low will fall in each temperature bucket. The fraction of members = "
            "the ensemble probability.\n\n"
            "Point forecasts (WU/NWS): the single forecast value is converted to a "
            "per-bucket probability using a Gaussian distribution centered on the forecast "
            "with σ≈2°F (1°C), reflecting typical single-value forecast uncertainty.\n\n"
            "Combined probability = weighted average of active sources. Weights renormalize "
            "automatically when a source is unavailable (e.g., NWS for non-US cities)."
        )),
        ("How to read the Top Picks sheet", (
            "HIGH tier: |edge| ≥ 10%, at least 2 sources in STRONG/MODERATE agreement, "
            "and at least 2 smart-money wallets long the same bucket. These are the rarest "
            "and most compelling signals.\n\n"
            "MEDIUM tier: |edge| ≥ 10% OR (|edge| ≥ 5% with agreement and smart money). "
            "Worth investigating — cross-check against the Forecasts tab.\n\n"
            "LOW tier: |edge| ≥ 3%, no additional filters. Background noise level.\n\n"
            "RESOLVED: the market's top bucket is already at >85% — the day is mostly done "
            "for that city. These are filtered OUT of the Top Picks sheet."
        )),
        ("Source Agreement column", (
            "STRONG: all available sources agree within 8 percentage points.\n"
            "MODERATE: agree within 18 pp.\n"
            "SPLIT: sources disagree by >18 pp — treat with caution. Often indicates "
            "a fast-changing weather pattern where different models have diverged.\n"
            "SINGLE: only one source is available (no agreement check possible)."
        )),
        ("Station accuracy", (
            "Resolution coordinates are set to the actual airport/station used by each "
            "Polymarket market (see references/city_metadata.json). This is critical — "
            "using city-center coordinates for Tokyo vs RJTT Haneda, for instance, "
            "produces different forecasts. If Polymarket changes a resolution station, "
            "update city_metadata.json to match."
        )),
        ("What this report doesn't do", (
            "No trade recommendations — that requires comparing your probability estimate "
            "to the current order book depth, then applying Kelly or fractional-Kelly sizing. "
            "This report surfaces the signal; execution is yours."
        )),
        ("Caching", (
            "Ensembles cache 30 min. NWS/WU deterministic: 30 min. Leaderboard: 15 min. "
            "Wallet positions: 10 min. To force a fresh pull: python build_report.py --no-cache."
        )),
    ]

    row = 3
    for heading, body in blocks:
        ws.cell(row=row, column=1, value=heading).font = Font(name=FONT, bold=True, size=11)
        row += 1
        cell = ws.cell(row=row, column=1, value=body)
        cell.font = Font(name=FONT, size=10)
        cell.alignment = Alignment(wrap_text=True, vertical="top")
        line_count = body.count('\n') + 1
        ws.row_dimensions[row].height = max(40, line_count * 14)
        row += 2

    ws.column_dimensions["A"].width = 100


# ─── Main ────────────────────────────────────────────────────────────────────

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    today_str = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    default_out = f"/mnt/user-data/outputs/polymarket_weather_{today_str}.xlsx"
    parser.add_argument("--output", default=default_out)
    parser.add_argument("--no-cache", action="store_true")
    args = parser.parse_args()

    extra = ["--no-cache"] if args.no_cache else []

    print("📡 Fetching markets...", file=sys.stderr)
    markets = _run("fetch_markets.py", *extra)
    print(f"   {len(markets)} bucket records", file=sys.stderr)

    print("🌐 Fetching ECMWF + GFS ensembles...", file=sys.stderr)
    forecasts = _run("fetch_forecasts.py", *extra)

    print("🌤  Fetching NWS + WU deterministic forecasts...", file=sys.stderr)
    deterministic = _run("fetch_deterministic.py", *extra)
    det_cities = sum(1 for v in deterministic.values() if v)
    print(f"   {det_cities} cities with deterministic data", file=sys.stderr)

    print("🏆 Fetching leaderboards...", file=sys.stderr)
    lb_today  = _run("fetch_leaderboard.py", "--window", "today",  *extra)
    lb_weekly = _run("fetch_leaderboard.py", "--window", "weekly", *extra)

    # Write tmp leaderboard files for wallet position fetcher
    import tempfile, os
    fd1, lb_today_path  = tempfile.mkstemp(suffix=".json")
    fd2, lb_weekly_path = tempfile.mkstemp(suffix=".json")
    try:
        with os.fdopen(fd1, "w") as f: json.dump(lb_today,  f)
        with os.fdopen(fd2, "w") as f: json.dump(lb_weekly, f)

        print("💰 Fetching smart-money wallet positions...", file=sys.stderr)
        import tempfile as _tmp
        fd_m, markets_path = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd_m, "w") as f: json.dump(markets, f)

        sm_result = subprocess.run(
            [sys.executable, str(SCRIPT_DIR / "fetch_wallet_positions.py"),
             "--markets", markets_path,
             "--leaderboards", lb_today_path, lb_weekly_path,
             *extra],
            capture_output=True, text=True, check=True,
        )
        smart_money = json.loads(sm_result.stdout)
        print(f"   {smart_money['wallets_with_open_weather_positions']} wallets active in weather", file=sys.stderr)
    finally:
        for p in (lb_today_path, lb_weekly_path, markets_path):
            try: os.unlink(p)
            except OSError: pass

    print("🧮 Running edge analysis...", file=sys.stderr)
    import tempfile as _tmp2
    fd_f, fc_path = tempfile.mkstemp(suffix=".json")
    fd_d, dt_path = tempfile.mkstemp(suffix=".json")
    fd_s, sm_path = tempfile.mkstemp(suffix=".json")
    fd_mk, mk_path = tempfile.mkstemp(suffix=".json")
    try:
        with os.fdopen(fd_f, "w") as f:  json.dump(forecasts,     f)
        with os.fdopen(fd_d, "w") as f:  json.dump(deterministic,  f)
        with os.fdopen(fd_s, "w") as f:  json.dump(smart_money,    f)
        with os.fdopen(fd_mk, "w") as f: json.dump(markets,        f)
        analysis_result = subprocess.run(
            [sys.executable, str(SCRIPT_DIR / "analyze_edges.py"),
             "--markets", mk_path, "--forecasts", fc_path,
             "--deterministic", dt_path, "--smart-money", sm_path],
            capture_output=True, text=True, check=True,
        )
        analysis = json.loads(analysis_result.stdout)
    finally:
        for p in (fc_path, dt_path, sm_path, mk_path):
            try: os.unlink(p)
            except OSError: pass

    # Load config for method sheet
    from fetch_deterministic import load_config
    config = load_config()

    print("📊 Building workbook...", file=sys.stderr)
    wb = Workbook()
    wb.remove(wb.active)

    build_top_picks(wb, analysis)
    build_summary(wb, analysis)
    build_all_markets(wb, analysis)
    build_forecasts(wb, analysis, deterministic)
    build_smart_money(wb, smart_money)
    build_leaderboard(wb, "🏆 Top Winners Today",  lb_today["top_traders"])
    build_leaderboard(wb, "🏆 Top Winners Week",   lb_weekly["top_traders"])
    build_biggest_wins(wb, lb_today["biggest_wins"])
    build_method(wb, today_str, config)

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out_path)
    print(f"✅ Saved: {out_path}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
