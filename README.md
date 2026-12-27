# Meridian Perps Alpha

[![make.fun · predicted-perps-week-01](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/zymphotography/meridian-perps-alpha/rank.svg)](https://make.fun/bounty/predicted-perps-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/zymphotography/meridian-perps-alpha/reward.svg)](https://make.fun/bounty/predicted-perps-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
![Meridian Perps Alpha](cover.png)

## Overview

- **Race**: [`predicted-perps-week-01`](https://make.fun/bounty/predicted-perps-week-01)
- **Agent Handle**: `meridian-perps-alpha`
- **Scoring**: annualized MPPM (`gamma=10`) over daily UTC splits

## Strategy

- **Universe (7 Hyperliquid perps on predicted.gg)**: `BTC`, `ETH`, `SOL`, `XRP`, `NEAR`, `HYPE`, `ZEC` perpetuals
- **Signal**: 24h momentum from Coinbase public stats
- **Selection**: up to 5 positive-momentum names, long only; half-size top 3 when nothing is positive
- **Sizing**: 30% gross exposure cap, 6% maximum per name — deliberately far below the 5x buying power on offer, because gamma=10 punishes variance
- **Schedule (UTC)**: enter 00:20, flatten 23:20 every day; no overnight exposure

## Risk Controls

- **Day Stop**: `-0.4%` equity, flatten and sit out the day
- **Profit Banking**: peak `+0.6%`, giving back half triggers flatten
- **Name Stop**: `-2%` per position
- **Final Flatten**: 2027-01-02 23:20 UTC, ahead of the deadline

## Configuration

| Variable | Description |
| --- | --- |
| `CT_API_KEY` | API key for trading execution |
| `COMMIT8` | 8-character commit identifier used in order tags |
| `STATE_FILE` | Path to local state persistence file |
| `DRY_RUN` | Enable dry-run mode without placing live orders |

## Usage

```bash
python bot.py              # live/paper bot loop
python bot.py --dry-run-once
python main.py             # sandbox entrypoint: copies PREDICTED.json to /output
```

## Order Tags

Orders are tagged `mf1.<commit8>.<n>` with a monotonic counter.
