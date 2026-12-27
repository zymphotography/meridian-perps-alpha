"""Meridian Perps Alpha: conservative perp momentum for predicted.gg.

Race: make.fun predicted-perps-week-01, scored by annualized MPPM at
gamma=10 over daily (UTC) splits, which punishes variance hard. So this
bot trades small and flat: gross exposure capped at 30% of equity,
6% maximum per name, long-only across the seven Hyperliquid perps
listed on predicted.gg (asset_class "crypto", instrument_type "perp").

Daily cycle (UTC, matching the scoring splits):
  00:20  rank the universe by 24h momentum (Coinbase public stats),
         buy up to five positive names; if none are positive, buy the
         three least-negative at half size so the day still trades.
  hourly equity stop -0.4%, profit banking (peak +0.6%, give back
         half -> flatten), per-name stop -2%.
  23:20  flatten everything: no overnight perp exposure, no gap or
         liquidation risk carried into the next split.

Final flatten 2027-01-02 23:20 UTC, ahead of the 23:48 UTC deadline.
Every order is tagged mf1.<commit8>.<n>; the agent key arrives via
CT_API_KEY and is never written to disk by this program. At least ten
fills come from the daily enter/exit cycle alone.
"""

import json
import math
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

VENUE = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg")
KEY = os.environ.get("CT_API_KEY", "")
TAG = os.environ.get("COMMIT8", "")[:8]
STATE_FILE = Path(os.environ.get("STATE_FILE", "bot-state.json"))
DRY_RUN = os.environ.get("DRY_RUN", "") == "1"

# symbol -> (coinbase product, qty increment)
UNIVERSE = {
    "BTC-PERP.HYPERLIQUID": ("BTC-USD", 0.00001),
    "ETH-PERP.HYPERLIQUID": ("ETH-USD", 0.0001),
    "SOL-PERP.HYPERLIQUID": ("SOL-USD", 0.01),
    "XRP-PERP.HYPERLIQUID": ("XRP-USD", 1.0),
    "NEAR-PERP.HYPERLIQUID": ("NEAR-USD", 0.1),
    "HYPE-PERP.HYPERLIQUID": ("HYPE-USD", 0.01),
    "ZEC-PERP.HYPERLIQUID": ("ZEC-USD", 0.01),
}
PICKS = 5
PER_NAME = 0.06
MAX_GROSS = 0.30
DAY_STOP = -0.004
NAME_STOP = -0.02
BANK_ARM = 0.006
ENTER_MIN = 20        # 00:20 UTC
FLATTEN_MIN = 23 * 60 + 20  # 23:20 UTC
FINAL_DAY = "2027-01-02"


def say(*parts):
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(stamp, *parts, flush=True)


def call(method, path, payload=None):
    argv = ["curl", "-sS", "--max-time", "30", "-X", method, VENUE + path,
            "-H", "Authorization: Bearer " + KEY,
            "-H", "Content-Type: application/json"]
    if payload is not None:
        argv += ["-d", json.dumps(payload)]
    done = subprocess.run(argv, capture_output=True, text=True)
    if done.returncode != 0:
        raise RuntimeError("curl exit %d %s" % (done.returncode, done.stderr[:160]))
    body = json.loads(done.stdout)
    if isinstance(body, dict) and body.get("code") and "order" not in body:
        raise RuntimeError("venue refused: " + json.dumps(body)[:280])
    return body


def quote(product):
    url = "https://api.exchange.coinbase.com/products/%s/stats" % product
    done = subprocess.run(["curl", "-sS", "--max-time", "20", url],
                          capture_output=True, text=True)
    tick = json.loads(done.stdout)
    last, opened = float(tick["last"]), float(tick["open"])
    return last, last / opened - 1.0


def read_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {"n": 0, "days": {}}


def write_state(state):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True))
    tmp.replace(STATE_FILE)


def equity_now():
    return float(call("GET", "/v1/account")["equity"])


def positions_now():
    out = {}
    for item in call("GET", "/v1/positions").get("items", []):
        qty = float(item.get("qty", 0) or 0)
        if qty != 0:
            out[item["symbol"]] = item
    return out


def send(state, side, symbol, qty):
    state["n"] = state.get("n", 0) + 1
    cid = "mf1.%s.%d" % (TAG, state["n"])
    write_state(state)
    qty_text = ("%.8f" % qty).rstrip("0").rstrip(".")
    body = {"client_order_id": cid, "symbol": symbol,
            "asset_class": "crypto", "side": side, "type": "market",
            "qty": qty_text, "time_in_force": "gtc"}
    if DRY_RUN:
        say("DRY_RUN", cid, side, symbol, qty_text)
        return {"status": "dry"}
    order = call("POST", "/v1/orders", body)["order"]
    say(cid, side, symbol, qty_text, order.get("status"),
        "filled", order.get("filled_qty"))
    return order


def flatten(state, why):
    say("flatten:", why)
    for symbol, item in positions_now().items():
        qty = float(item.get("qty", 0) or 0)
        try:
            if qty > 0:
                send(state, "sell", symbol, qty)
            elif qty < 0:
                send(state, "buy", symbol, abs(qty))
        except Exception as err:
            say("flatten failed", symbol, str(err)[:180])


def enter(state, equity):
    ranked = []
    for symbol, (product, _inc) in UNIVERSE.items():
        try:
            price, drift = quote(product)
            ranked.append((drift, symbol, price))
            say("quote", symbol, price, round(drift, 5))
        except Exception as err:
            say("quote failed", symbol, str(err)[:140])
    ranked.sort(reverse=True)
    chosen = [row for row in ranked if row[0] > 0][:PICKS]
    size = PER_NAME
    if not chosen:
        chosen = ranked[:3]
        size = PER_NAME / 2
    size = min(size, MAX_GROSS / max(1, len(chosen)))
    for drift, symbol, price in chosen:
        inc = UNIVERSE[symbol][1]
        qty = math.floor(equity * size / price / inc) * inc
        if qty <= 0:
            continue
        try:
            send(state, "buy", symbol, qty)
        except Exception as err:
            say("buy failed", symbol, str(err)[:180])
    return [row[1] for row in chosen]


def run_day(state, day):
    record = state.setdefault("days", {}).setdefault(day, {})
    if record.get("start_equity") is None:
        record["start_equity"] = equity_now()
        write_state(state)
    start = record["start_equity"]
    say("day", day, "start equity", start)
    while True:
        now = datetime.now(timezone.utc)
        if now.strftime("%Y-%m-%d") != day:
            break
        minute = now.hour * 60 + now.minute
        if record.get("done"):
            break
        equity = equity_now()
        pnl = equity / start - 1.0
        record["peak"] = max(record.get("peak", 0.0), pnl)
        write_state(state)
        if pnl <= DAY_STOP:
            flatten(state, "day stop %.4f" % pnl)
            record["done"] = "day_stop"
            break
        if record["peak"] >= BANK_ARM and pnl <= record["peak"] / 2:
            flatten(state, "bank peak %.4f -> %.4f" % (record["peak"], pnl))
            record["done"] = "banked"
            break
        for symbol, item in positions_now().items():
            qty = float(item.get("qty", 0) or 0)
            cost = float(item.get("avg_entry_price", 0) or 0)
            mark = float(item.get("market_price") or item.get("current_price") or 0)
            if qty > 0 and cost > 0 and mark > 0 and mark / cost - 1.0 <= NAME_STOP:
                try:
                    send(state, "sell", symbol, qty)
                    say("name stop", symbol, round(mark / cost - 1.0, 4))
                except Exception as err:
                    say("name stop failed", symbol, str(err)[:180])
        if minute >= FLATTEN_MIN:
            flatten(state, "day end")
            record["done"] = "flattened"
            break
        if minute >= ENTER_MIN and not record.get("entered"):
            record["basket"] = enter(state, equity)
            record["entered"] = True
            write_state(state)
        time.sleep(240)
    record["end_equity"] = equity_now()
    write_state(state)
    say("day", day, "end equity", record["end_equity"], "done", record.get("done"))


def dry_run_once():
    ranked = []
    for symbol, (product, _inc) in UNIVERSE.items():
        try:
            price, drift = quote(product)
            ranked.append((drift, symbol, price))
            print("%-24s price=%s drift=%+.5f" % (symbol, price, drift))
        except Exception as err:
            print(symbol, "quote failed", str(err)[:140])
    ranked.sort(reverse=True)
    chosen = [row for row in ranked if row[0] > 0][:PICKS] or ranked[:3]
    print("basket:", [row[1] for row in chosen])
    return 0


def main():
    if "--dry-run-once" in sys.argv:
        return dry_run_once()
    if not KEY or len(TAG) < 8:
        print("CT_API_KEY and COMMIT8 (>=8 chars) are required", file=sys.stderr)
        return 2
    state = read_state()
    say("bot up: counter", state.get("n", 0), "dry_run", DRY_RUN, "tag", TAG)
    while True:
        now = datetime.now(timezone.utc)
        today = now.strftime("%Y-%m-%d")
        if today > FINAL_DAY:
            flatten(state, "race over")
            say("all days complete, final equity", equity_now())
            return 0
        done = state.get("days", {}).get(today, {}).get("done")
        if not done:
            try:
                run_day(state, today)
            except Exception as err:
                say("day error", today, str(err)[:200])
                time.sleep(120)
        time.sleep(300)


if __name__ == "__main__":
    raise SystemExit(main())
