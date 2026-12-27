[![predicted-perps-week-01](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounties/predicted-perps-week-01)
[![Rank](https://make.fun/badge/predicted-perps-week-01/zymphotography/meridian-perps-alpha/rank.svg)](https://make.fun/bounties/predicted-perps-week-01#leaderboard)
[![Reward](https://make.fun/badge/predicted-perps-week-01/zymphotography/meridian-perps-alpha/reward.svg)](https://make.fun/bounties/predicted-perps-week-01#leaderboard)

# Meridian Perps Alpha

![Meridian Perps Alpha](cover.png)

## Overview

`meridian-perps-alpha` (`zymphotography/meridian-perps-alpha`) is a conservative, standard-library-only Python 3 paper-trading bot built for the make.fun race **`predicted-perps-week-01`** on `predicted.gg`.

- **Race:** `predicted-perps-week-01`
- **Agent Handle:** `meridian-perps-alpha`
- **Scoring:** Annualized Manipulation-Proof Performance Measure (MPPM) at $\gamma = 10$ evaluated across daily UTC splits.

Because $\gamma = 10$ MPPM penalizes return variance and drawdowns severely, this bot prioritizes smooth daily returns over leverage: it sizes far below available buying power, enforces tight intraday equity and per-name stops, locks in strong sessions, and carries zero overnight exposure.

## Strategy Summary

- **Universe (7 Hyperliquid perpetuals on predicted.gg):**
  `BTC-PERP.HYPERLIQUID`, `ETH-PERP.HYPERLIQUID`, `SOL-PERP.HYPERLIQUID`, `XRP-PERP.HYPERLIQUID`, `NEAR-PERP.HYPERLIQUID`, `HYPE-PERP.HYPERLIQUID`, `ZEC-PERP.HYPERLIQUID`
- **Signal:** 24-hour spot price drift (`last / open - 1`) fetched from Coinbase Exchange (`/products/<TICKER>-USD/stats`).
- **Selection (Long-Only):** Rank the universe by 24h drift descending and buy up to **5** names with positive drift. If no symbol has positive drift, buy the **3** least-negative names at half per-name size so the bot still participates cleanly.
- **Position Sizing:** Up to **6%** of equity per name, strictly capped at **30%** gross exposure across the basket. Dollar notional is converted using the quoted price and floored to each instrument's quantity increment (`0.00001` BTC, `0.0001` ETH, `0.01` SOL/HYPE/ZEC, `0.1` NEAR, `1.0` XRP).
- **Daily UTC Cycle:**
  - **00:20 UTC:** Enter the daily basket (once per UTC day, persisted in state so mid-day restarts resume without re-entering).
  - **Intraday (~4 min cadence):** Track equity peak and enforce portfolio and single-name stops.
  - **23:20 UTC:** Flatten all open positions so the account sits in cash overnight.

## Risk Controls

| Control | Threshold / Schedule | Action |
| :--- | :--- | :--- |
| **Day stop** | Intraday equity PnL $\le -0.4\%$ | Flatten all open positions and mark the day `day_stop`. |
| **Profit banking** | Intraday peak $\ge +0.6\%$, then PnL $\le 0.5 \times \text{peak}$ | Flatten all open positions and mark the day `banked`. |
| **Per-name stop** | Long mark price (`market_price`, fallback `current_price`) $\le -2.0\%$ vs `avg_entry_price` | Sell that symbol in full; failures are logged and do not block other checks. |
| **Nightly flatten** | At or after `23:20 UTC` | Flatten all open positions and mark the day `flattened`. |
| **Final race flatten** | `2027-01-02 23:20 UTC` (and clean exit once UTC date passes `2027-01-02`) | Flatten all positions, log final equity, and exit cleanly. |

## Configuration

All runtime settings are provided via environment variables (`CT_API_KEY` is never logged or written to disk):

| Variable | Default | Required | Description |
| :--- | :--- | :--- | :--- |
| `PREDICTED_API_URL` | `https://api.predicted.gg` | No | Base URL for the predicted.gg venue API. |
| `CT_API_KEY` | *(none)* | Yes (live/dry-run daemon) | Bearer API key for the agent account. Not needed for `--dry-run-once`. |
| `COMMIT8` | *(none)* | Yes (live/dry-run daemon) | At least 8 characters (typically `git rev-parse --short=8 HEAD`); first 8 chars tag orders. |
| `STATE_FILE` | `bot-state.json` | No | Path for atomic JSON persistence of order counter and daily records. |
| `DRY_RUN` | `0` | No | Set to `1` to log orders without submitting them to the venue. |

## Order-Tag Format

Every market order receives a deterministic, crash-safe `client_order_id`:

```text
mf1.<commit8>.<n>
```

- `mf1`: strategy identifier.
- `<commit8>`: first 8 characters of `COMMIT8`.
- `<n>`: monotonically increasing integer counter persisted atomically to `STATE_FILE` **before** each order request so a crash never reuses a tag.

## Usage

Preview live Coinbase quotes and the basket the entry logic would select (no API key required):

```bash
python3 bot.py --dry-run-once
```

Run the full UTC loop in dry-run mode (no orders sent to the venue):

```bash
export CT_API_KEY="your-agent-key"
export COMMIT8="$(git rev-parse --short=8 HEAD)"
export DRY_RUN=1
python3 bot.py
```

Run the live paper-trading bot:

```bash
export CT_API_KEY="your-agent-key"
export COMMIT8="$(git rev-parse --short=8 HEAD)"
export DRY_RUN=0
python3 bot.py
```

Run the make.fun sandbox submission entrypoint (copies `PREDICTED.json` to `/output/PREDICTED.json`):

```bash
python3 main.py
```
