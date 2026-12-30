<a name="polymarket-weather"></a>![Polymarket Weather — A tabletop weather station produces a report with temperature bands.](assets/skill-cover.png)

**Polymarket Weather brings market data, city forecasts and leaderboard activity into one Excel workbook.**

[Build report](#build-a-report) · [Workbook](#read-the-workbook) · [Limitations](#limitations)

<details>
<summary><strong>Try a report walkthrough</strong></summary>

Using an existing workbook, walk me through one city’s temperature bands. Show where the forecast and market data came from, and flag missing fields. Do not place orders or run the trading script.

</details>

The [skill guide](SKILL.md) covers reporting and a separate trading bot. The steps below use only the report builder. They do not start the trading bot.

## Build a report

Use a Python 3 environment with [openpyxl](https://openpyxl.readthedocs.io/) available. Run the following from the repository root with network access to the data sources.

```sh
python3 scripts/build_report.py --output ./polymarket-weather.xlsx
```

Open `polymarket-weather.xlsx` in a spreadsheet viewer. The output path is yours to choose. Use a fresh filename if you want to keep a previous report. Add `--no-cache` to request fresh inputs from the fetchers.

## Read the workbook

1. Start with **Summary** to find a city and date. Open **All Markets** to inspect individual temperature bands.
2. Compare **Forecasts** with the market data. Check the units, reporting station and date before drawing conclusions.
3. Use the daily and weekly leaderboards to review historical activity. See **Method & Caveats** for the assumptions behind the calculated columns.

## Where the data comes from

- [Market fetcher](scripts/fetch_markets.py) collects market records and temperature bands.
- [Ensemble forecasts](scripts/fetch_forecasts.py) and [deterministic forecasts](scripts/fetch_deterministic.py) supply weather inputs.
- [Leaderboards](scripts/fetch_leaderboard.py) and [wallet positions](scripts/fetch_wallet_positions.py) provide activity data.
- [Analysis](scripts/analyze_edges.py) combines the inputs. The [workbook builder](scripts/build_report.py) writes the sheets.

## Limitations

A missing source, stale cache or mismatched station can change the comparison. Check the [known limitations](SKILL.md#known-limitations) and the workbook’s method notes. Treat calculated differences as estimates. They cannot predict outcomes with certainty.

The separate [trade executor](scripts/trade_executor.py) can submit orders. Leave it off when you only need a report. Keep credentials and generated workbooks out of version control.
