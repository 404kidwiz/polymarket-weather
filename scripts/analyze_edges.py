#!/usr/bin/env python3
"""Multi-source edge analyzer for Polymarket weather markets.

Combines FIVE forecast sources into a single weighted model probability per bucket,
then computes edge against the Polymarket crowd price.

Sources and defaults (editable in weather_config.json):
  1. Weather Underground point forecast  (weight 0.30) — most community-trusted
  2. NOAA NWS hourly point forecast      (weight 0.20) — US cities only, HRRR-based
  3. ICON-D2 ensemble                    (weight 0.15) — 6h steps, excellent short-range
  4. ECMWF IFS 0.25° ensemble (51 mbrs)  (weight 0.20) — best global calibration
  5. GFS seamless ensemble (31 members)  (weight 0.15) — US complement

Weights are renormalized to 1.0 when a source is unavailable for a city.

Point forecasts (WU, NWS) are converted to bucket probabilities via a Gaussian
distribution: N(point_value, sigma) where sigma≈2°F/1°C captures the typical
±2° uncertainty in a deterministic single-value forecast.

Output: JSON with 'buckets' (full per-bucket signals) and 'events' (per-event meta).
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from bucket_parser import parse_bucket, value_in_bucket
from fetch_forecasts import compute_bucket_probabilities, gaussian_bucket_prob, MODELS

# Map config model names → analysis source keys (matching weight keys in weather_config.json)
_MODEL_TO_SOURCE = {
    "ecmwf_ifs025": "ecmwf_ensemble",
    "gfs_seamless":  "gfs_ensemble",
    "icon_d2":       "icon",
}


def load_config() -> dict:
    config_path = SCRIPT_DIR.parent / "references" / "weather_config.json"
    with open(config_path) as f:
        raw = f.read()
    lines = [l for l in raw.split('\n') if not l.strip().startswith('"_comment')]
    return json.loads('\n'.join(lines))


def _city_unit(city_name: str, metadata: dict) -> str:
    meta = metadata.get(city_name, {})
    return meta.get("unit", "celsius")


def _det_bucket_probs(
    point_value: float, bucket_labels: list[str], unit: str
) -> dict[str, float]:
    """Convert a point forecast to per-bucket probabilities via Gaussian."""
    sigma = 2.0 if unit == "fahrenheit" else 1.2
    result: dict[str, float] = {}
    total = 0.0
    for label in bucket_labels:
        bucket = parse_bucket(label)
        if bucket is None:
            result[label] = 0.0
            continue
        lo, hi = bucket
        p = gaussian_bucket_prob(point_value, lo, hi, sigma=sigma)
        result[label] = p
        total += p
    if total > 0:
        result = {k: v / total for k, v in result.items()}
    return result


def _confidence_tier(combined_edge, n_wallets, source_agreement):
    if combined_edge is None:
        return "—"
    a = abs(combined_edge)
    agrees = source_agreement in ("STRONG", "MODERATE")
    if a >= 0.10 and agrees and n_wallets >= 2:
        return "HIGH"
    if a >= 0.10 and (agrees or n_wallets >= 2):
        return "MEDIUM"
    if a >= 0.05:
        return "LOW"
    return "—"


def _source_agreement(probs_by_source, bucket):
    """Given {source: prob_for_this_bucket}, classify how much sources agree."""
    vals = [v for v in probs_by_source.values() if v is not None]
    if len(vals) < 2:
        return "SINGLE"
    spread = max(vals) - min(vals)
    if spread <= 0.08:
        return "STRONG"
    if spread <= 0.18:
        return "MODERATE"
    return "SPLIT"


def _compute_consensus(forecasts, city, date, market_type, metadata):
    """Three-model consensus with spread check (from blog post Fix 2).

    Only trades when models agree:
      - Any two within 1 deg C -> high confidence
      - All three within 3 deg C -> acceptable
      - Spread > 3 deg C -> skip (returns spread=large, consensus=None)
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
            model_temps[model_name] = members[det_key].get(key)

    if len(model_temps) < 2:
        return {
            "consensus": None,
            "spread": None,
            "model_temps": model_temps,
            "confidence": "INSUFFICIENT_DATA",
        }

    vals = list(model_temps.values())
    spread = max(vals) - min(vals)

    vals_sorted = sorted(vals)
    close_pair = any(
        abs(vals_sorted[i] - vals_sorted[j]) <= 1.0
        for i in range(len(vals_sorted))
        for j in range(i + 1, len(vals_sorted))
    )

    if spread > 3.0:
        confidence = "LOW_SPREAD"
        consensus = sorted(vals)[len(vals) // 2]
    elif close_pair:
        confidence = "HIGH"
        best_pair = min(
            [(i, j, abs(vals_sorted[i] - vals_sorted[j]))
             for i in range(len(vals_sorted))
             for j in range(i + 1, len(vals_sorted))],
            key=lambda x: x[2],
        )
        consensus = round((vals_sorted[best_pair[0]] + vals_sorted[best_pair[1]]) / 2, 1)
    else:
        confidence = "MEDIUM"
        consensus = round(sum(vals) / len(vals), 1)

    return {
        "consensus": consensus,
        "spread": round(spread, 1),
        "model_temps": {k: round(v, 1) for k, v in model_temps.items()},
        "confidence": confidence,
    }


def _snapped_bucket(consensus, bucket_labels, unit):
    """Snap consensus temp to the nearest actual listed bin.

    Handles Fahrenheit bin gaps (e.g. 56-57F then 58-59F)
    where a forecast could land in an unlisted hole.
    """
    from bucket_parser import parse_bucket as pb
    best_label = None
    best_dist = float("inf")
    for label in bucket_labels:
        b = pb(label)
        if b is None:
            continue
        lo, hi = b
        mid = (lo + hi) / 2
        dist = abs(consensus - mid)
        if dist < best_dist:
            best_dist = dist
            best_label = label
    return best_label


def analyze(
    markets,
    forecasts,
    deterministic,
    smart_money,
):
    config = load_config()
    raw_weights = config.get("weights", {
        "wunderground": 0.30,
        "noaa_nws": 0.20,
        "ecmwf_ensemble": 0.20,
        "gfs_ensemble": 0.15,
        "icon": 0.15,
    })

    # Build reverse map: source_key -> config model name
    _SOURCE_TO_MODEL = {v: k for k, v in _MODEL_TO_SOURCE.items()}

    # Fetch forecast data per model dynamically
    model_forecasts: dict[str, dict] = {}
    model_metas: dict[str, dict] = {}
    for model_cfg_name, source_key in _MODEL_TO_SOURCE.items():
        model_forecasts[source_key] = forecasts.get(model_cfg_name, {})
        model_metas[source_key] = {}

    metadata_path = SCRIPT_DIR.parent / "references" / "city_metadata.json"
    with open(metadata_path) as f:
        metadata = {k: v for k, v in json.load(f).items() if not k.startswith("_")}

    by_event = defaultdict(list)
    for r in markets:
        by_event[(r["city"], r["market_type"], r["resolution_date"])].append(r)

    NEAR_RESOLVED_THRESHOLD = 0.85
    enriched = []
    event_meta = []

    for (city, mtype, date), buckets in by_event.items():
        bucket_labels = [b["bucket"] for b in buckets]
        unit = _city_unit(city, metadata)
        key = "high" if mtype.lower() == "highest" else "low"

        # --- Ensemble bucket probabilities (dynamic models) ---
        probs_by_source: dict[str, dict] = {}
        meta_by_source: dict[str, dict] = {}
        for source_key, model_data in model_forecasts.items():
            probs = compute_bucket_probabilities(
                model_data.get(city, {}), bucket_labels, mtype, date
            )
            probs_by_source[source_key] = probs
            meta_by_source[source_key] = probs.get("_meta", {})

        # Deterministic (NWS + WU consensus)
        det_city = deterministic.get(city, {}).get(date, {})
        det_value = det_city.get(f"consensus_{key}")
        det_sources = det_city.get("sources", {})
        wu_value = det_sources.get("wu", {}).get(key)
        nws_value = det_sources.get("nws", {}).get(key)

        wu_bucket_probs = _det_bucket_probs(wu_value, bucket_labels, unit) if wu_value is not None else {}
        nws_bucket_probs = _det_bucket_probs(nws_value, bucket_labels, unit) if nws_value is not None else {}

        # --- Source availability -> normalized weights ---
        avail = {
            "wunderground":   wu_value is not None,
            "noaa_nws":       nws_value is not None,
        }
        for source_key in model_forecasts:
            avail[source_key] = meta_by_source[source_key].get("n_members", 0) > 0

        active_weights = {k: raw_weights.get(k, 0.0) for k, ok in avail.items() if ok}
        total_w = sum(active_weights.values()) or 1.0
        norm_w = {k: v / total_w for k, v in active_weights.items()}

        crowd_top = max(buckets, key=lambda b: b["yes_price"])
        near_resolved = crowd_top["yes_price"] >= NEAR_RESOLVED_THRESHOLD

        # --- Three-model consensus ---
        # Build forecasts dict with config model names for _compute_consensus
        forecasts_for_consensus = {}
        for model_cfg_name, source_key in _MODEL_TO_SOURCE.items():
            if model_cfg_name in MODELS:
                forecasts_for_consensus[model_cfg_name] = forecasts.get(model_cfg_name, {})
        consensus_info = _compute_consensus(forecasts_for_consensus, city, date, mtype, metadata)

        # Model consensus: bucket with highest combined prob
        model_top_bucket, model_top_prob = None, 0.0

        for b in buckets:
            label = b["bucket"]

            source_probs = {
                "wunderground":   wu_bucket_probs.get(label),
                "noaa_nws":       nws_bucket_probs.get(label),
            }
            for source_key in model_forecasts:
                source_probs[source_key] = probs_by_source[source_key].get(label, {}).get("prob")

            combined = sum(
                norm_w.get(src, 0) * (p or 0)
                for src, p in source_probs.items()
                if src in norm_w
            ) if norm_w else None

            if combined is not None and combined > model_top_prob:
                model_top_prob = combined
                model_top_bucket = label

        # Build event meta with dynamic model data
        event_meta_entry = {
            "city": city, "market_type": mtype, "resolution_date": date,
            "nws_value": nws_value,
            "wu_value": wu_value,
            "det_consensus": det_value,
            "det_source_spread": det_city.get("source_spread_high" if key == "high" else "source_spread_low"),
            "sources_available": [k for k, ok in avail.items() if ok],
            "weights_used": norm_w,
            "crowd_consensus_bucket": crowd_top["bucket"],
            "crowd_consensus_price": crowd_top["yes_price"],
            "model_consensus_bucket": model_top_bucket,
            "model_consensus_prob": model_top_prob if model_top_bucket else None,
            "consensus_matches": (model_top_bucket == crowd_top["bucket"]),
            "near_resolved": near_resolved,
            # --- Trading-specific consensus ---
            "model_consensus_temp": consensus_info.get("consensus"),
            "model_spread": consensus_info.get("spread"),
            "model_confidence": consensus_info.get("confidence"),
            "model_temps": consensus_info.get("model_temps", {}),
        }
        # Add per-model meta
        for source_key, meta in meta_by_source.items():
            event_meta_entry[f"{source_key}_det"] = meta.get("deterministic_value")
            event_meta_entry[f"{source_key}_mean"] = meta.get("ensemble_mean")
            event_meta_entry[f"{source_key}_spread"] = meta.get("ensemble_spread")
            event_meta_entry[f"{source_key}_n"] = meta.get("n_members")
        event_meta.append(event_meta_entry)

        for b in buckets:
            label = b["bucket"]
            source_probs = {
                "wunderground":   wu_bucket_probs.get(label),
                "noaa_nws":       nws_bucket_probs.get(label),
            }
            for source_key in model_forecasts:
                source_probs[source_key] = probs_by_source[source_key].get(label, {}).get("prob")

            combined = (
                sum(norm_w.get(src, 0) * (p or 0) for src, p in source_probs.items() if src in norm_w)
                if norm_w else None
            )
            edge = ((combined - b["yes_price"]) if combined is not None else None)
            sa = _source_agreement(source_probs, label)

            sm_key = f"{city}|{mtype}|{date}|{label}"
            sm = sm_buckets.get(sm_key, {})
            n_wallets = sm.get("n_wallets", 0)
            tier = "RESOLVED" if near_resolved else _confidence_tier(edge, n_wallets, sa)

            enriched_entry = {
                "city": city, "market_type": mtype,
                "resolution_date": date, "bucket": label,
                "crowd_price":      b["yes_price"],
                "combined_model_prob": combined,
                "edge":             edge,
                "wu_prob":          source_probs["wunderground"],
                "nws_prob":         source_probs["noaa_nws"],
                "source_agreement": sa,
                "smart_money_size":    sm.get("total_size", 0.0),
                "smart_money_wallets": n_wallets,
                "smart_money_avg_px":  sm.get("weighted_avg_price") if n_wallets else None,
                "smart_money_pnl":     sm.get("total_cash_pnl") if n_wallets else None,
                "ensemble_spread":     meta_by_source.get("ecmwf_ensemble", {}).get("ensemble_spread"),
                "sources_available":   [k for k, ok in avail.items() if ok],
                "volume_24h":          b.get("volume_24h", 0.0),
                "near_resolved":       near_resolved,
                "confidence_tier":     tier,
            }
            # Add per-model probs
            for source_key in model_forecasts:
                enriched_entry[f"{source_key}_prob"] = source_probs.get(source_key)
            enriched.append(enriched_entry)

    return {"buckets": enriched, "events": event_meta}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--markets",      required=True)
    parser.add_argument("--forecasts",    required=True)
    parser.add_argument("--deterministic", required=True)
    parser.add_argument("--smart-money",  required=True)
    parser.add_argument("--output")
    args = parser.parse_args()

    markets      = json.load(open(args.markets))
    forecasts    = json.load(open(args.forecasts))
    deterministic = json.load(open(args.deterministic))
    sm           = json.load(open(args.smart_money))

    result = analyze(markets, forecasts, deterministic, sm)

    out = json.dumps(result, indent=2)
    if args.output:
        with open(args.output, "w") as f: f.write(out)
        tiers = defaultdict(int)
        for b in result["buckets"]: tiers[b["confidence_tier"]] += 1
        print(f"Analyzed {len(result['buckets'])} buckets. Tiers: {dict(tiers)}", file=sys.stderr)
    else:
        print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())