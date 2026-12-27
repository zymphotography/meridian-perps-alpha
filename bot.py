"""Conservative long-only momentum bot for the predicted-perps-week-01 race.

Strategy overview
-----------------
This bot trades a fixed basket of seven Hyperliquid perpetual futures listed on
predicted.gg (BTC, ETH, SOL, XRP, NEAR, HYPE, ZEC). It operates exclusively on
the long side, using 24-hour spot price drift from Coinbase Exchange as a clean
external momentum signal to pick up to five names with positive momentum.

Daily UTC cycle
---------------
Scoring for the make.fun race uses annualized MPPM at gamma=10 evaluated across
daily UTC splits. Because overnight gap risk and large drawdowns are heavily
penalized under high risk aversion, the bot follows a strict intraday UTC
schedule:
- Entry window opens at 00:20 UTC each trading day.
- Intraday risk controls monitor account equity and individual positions.
- All open positions are flattened at 23:20 UTC so the book sits in cash
  overnight.
- Trading concludes on the final race day (2027-01-02).

Risk philosophy
---------------
With gamma=10 MPPM, variance hurts far more than modest upside helps. Capital
preservation and smooth daily returns take priority over maximizing leverage:
- Position sizes are capped at 6% of equity per symbol across at most 5 names,
  bounding gross exposure at 30% of equity (well below available buying power).
- A daily portfolio stop triggers at -0.4% equity drawdown for the UTC day.
- Each individual position carries a -2.0% stop threshold.
- Profit banking arms once intraday equity reaches a +0.6% peak, locking in
  favorable sessions rather than giving gains back to late-day volatility.

Transport note
--------------
All HTTP calls are executed via the external ``curl`` binary through
``subprocess`` rather than Python's built-in HTTP libraries, because the venue
occasionally sends chunked responses that ``http.client`` mishandles.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
from typing import Any

# ---------------------------------------------------------------------------
# Environment configuration
# ---------------------------------------------------------------------------

PREDICTED_API_URL: str = os.environ.get(
    "PREDICTED_API_URL", "https://api.predicted.gg"
).rstrip("/")
CT_API_KEY: str = os.environ.get("CT_API_KEY", "").strip()
COMMIT8: str = os.environ.get("COMMIT8", "").strip()[:8]
STATE_FILE: str = os.environ.get("STATE_FILE", "bot-state.json")
DRY_RUN: bool = os.environ.get("DRY_RUN") == "1"

# ---------------------------------------------------------------------------
# Trading universe: venue symbol -> (Coinbase product id, quantity increment)
# ---------------------------------------------------------------------------

UNIVERSE: dict[str, tuple[str, float]] = {
    "BTC-PERP.HYPERLIQUID": ("BTC-USD", 0.00001),
    "ETH-PERP.HYPERLIQUID": ("ETH-USD", 0.0001),
    "SOL-PERP.HYPERLIQUID": ("SOL-USD", 0.01),
    "XRP-PERP.HYPERLIQUID": ("XRP-USD", 1.0),
    "NEAR-PERP.HYPERLIQUID": ("NEAR-USD", 0.1),
    "HYPE-PERP.HYPERLIQUID": ("HYPE-USD", 0.01),
    "ZEC-PERP.HYPERLIQUID": ("ZEC-USD", 0.01),
}

# ---------------------------------------------------------------------------
# Strategy and risk constants
# ---------------------------------------------------------------------------

MAX_PICKS: int = 5
MAX_PER_NAME_PCT: float = 0.06
MAX_GROSS_PCT: float = 0.30
DAY_STOP_PCT: float = -0.004
NAME_STOP_PCT: float = -0.02
PROFIT_ARM_PCT: float = 0.006
ENTRY_UTC: tuple[int, int] = (0, 20)
FLATTEN_UTC: tuple[int, int] = (23, 20)
FINAL_RACE_DAY: str = "2027-01-02"

# HTTP transport limits (seconds)
VENUE_TIMEOUT_S: int = 30
COINBASE_TIMEOUT_S: int = 20
COINBASE_API_URL: str = "https://api.exchange.coinbase.com"


class VenueAPIError(RuntimeError):
    """Raised when a venue or market-data HTTP request fails."""


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------


def utc_now() -> datetime:
    """Return the current timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def log(message: str) -> None:
    """Print a message prefixed with an ISO-8601 UTC timestamp."""
    stamp = utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"{stamp} {message}", flush=True)


# ---------------------------------------------------------------------------
# HTTP transport via curl
# ---------------------------------------------------------------------------


def _curl_json(
    method: str,
    url: str,
    *,
    timeout_s: int,
    headers: list[str] | None = None,
    payload: dict[str, Any] | None = None,
    label: str = "",
) -> tuple[int, Any]:
    """Execute an HTTP request via curl and decode its JSON response.

    Returns ``(http_status, decoded_json)``. Never logs or echoes headers so
    credentials such as ``CT_API_KEY`` cannot leak into exceptions or logs.
    """
    desc = label or f"{method.upper()} {url}"
    cmd: list[str] = [
        "curl",
        "-sS",
        "--max-time",
        str(timeout_s),
        "-X",
        method.upper(),
        "-w",
        "\n%{http_code}",
    ]
    for header in headers or ():
        cmd.extend(["-H", header])
    if payload is not None:
        cmd.extend(["-d", json.dumps(payload, separators=(",", ":"))])
    cmd.append(url)

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s + 5,
            check=False,
        )
    except FileNotFoundError as exc:
        raise VenueAPIError(f"curl executable not found during {desc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise VenueAPIError(
            f"curl timed out after {timeout_s}s during {desc}"
        ) from exc

    if proc.returncode != 0:
        err_text = (proc.stderr or "").strip()
        raise VenueAPIError(
            f"curl failed (exit {proc.returncode}) during {desc}: {err_text}"
        )

    raw = proc.stdout or ""
    if "\n" in raw:
        body, status_text = raw.rsplit("\n", 1)
    else:
        body, status_text = "", raw

    try:
        status_code = int(status_text.strip())
    except ValueError as exc:
        raise VenueAPIError(
            f"Unexpected curl status output during {desc}: {status_text!r}"
        ) from exc

    body_stripped = body.strip()
    if not body_stripped:
        raise VenueAPIError(
            f"Empty response body (HTTP {status_code}) on {desc}"
        )

    try:
        data = json.loads(body_stripped)
    except json.JSONDecodeError as exc:
        snippet = body_stripped[:200]
        raise VenueAPIError(
            f"Invalid JSON response (HTTP {status_code}) on {desc}: {snippet!r}"
        ) from exc

    return status_code, data


def venue_api(
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
) -> Any:
    """Call the predicted.gg venue API via curl with bearer authentication.

    Raises ``VenueAPIError`` on transport failure, non-2xx HTTP responses, or
    venue error payloads (a dict containing ``code`` and no ``order`` field).
    """
    if not CT_API_KEY:
        raise VenueAPIError("CT_API_KEY environment variable is not set")

    clean_path = path if path.startswith("/") else f"/{path}"
    url = f"{PREDICTED_API_URL}{clean_path}"
    headers = [
        f"Authorization: Bearer {CT_API_KEY}",
        "Content-Type: application/json",
        "Accept: application/json",
    ]
    status_code, data = _curl_json(
        method,
        url,
        timeout_s=VENUE_TIMEOUT_S,
        headers=headers,
        payload=payload,
        label=f"{method.upper()} {clean_path}",
    )

    if isinstance(data, dict) and "code" in data and "order" not in data:
        raise VenueAPIError(
            f"Venue returned error on {method.upper()} {clean_path} "
            f"(HTTP {status_code}): {data}"
        )

    if status_code >= 400:
        raise VenueAPIError(
            f"Venue HTTP {status_code} on {method.upper()} {clean_path}: {data}"
        )

    return data


def fetch_coinbase_quote(product_id: str) -> tuple[float, float]:
    """Fetch last price and 24h drift (last/open - 1) from Coinbase Exchange."""
    url = f"{COINBASE_API_URL}/products/{product_id}/stats"
    status_code, data = _curl_json(
        "GET",
        url,
        timeout_s=COINBASE_TIMEOUT_S,
        headers=[
            "Accept: application/json",
            "User-Agent: predicted-perps-bot/1.0",
        ],
        label=f"GET Coinbase stats {product_id}",
    )

    if status_code >= 400:
        raise VenueAPIError(
            f"Coinbase HTTP {status_code} for {product_id}: {data}"
        )

    if not isinstance(data, dict) or "last" not in data or "open" not in data:
        raise VenueAPIError(
            f"Malformed Coinbase stats payload for {product_id}: {data}"
        )

    try:
        last_price = float(data["last"])
        open_price = float(data["open"])
    except (TypeError, ValueError) as exc:
        raise VenueAPIError(
            f"Non-numeric Coinbase stats for {product_id}: {data}"
        ) from exc

    if (
        not math.isfinite(last_price)
        or not math.isfinite(open_price)
        or last_price <= 0.0
        or open_price <= 0.0
    ):
        raise VenueAPIError(
            f"Invalid non-positive/non-finite Coinbase quote for {product_id}: "
            f"last={last_price}, open={open_price}"
        )

    drift_24h = (last_price / open_price) - 1.0
    return last_price, drift_24h


# ---------------------------------------------------------------------------
# Atomic JSON state persistence
# ---------------------------------------------------------------------------


def default_state() -> dict[str, Any]:
    """Return a fresh bot state dictionary."""
    return {"n": 0, "days": {}}


def load_state(path: str | None = None) -> dict[str, Any]:
    """Load persisted JSON state, returning defaults if the file is absent."""
    target = STATE_FILE if path is None else path
    if not os.path.exists(target):
        return default_state()

    with open(target, "r", encoding="utf-8") as fh:
        loaded = json.load(fh)

    if not isinstance(loaded, dict):
        raise ValueError(f"State file {target!r} must contain a JSON object")

    state: dict[str, Any] = dict(loaded)
    if not isinstance(state.get("n"), int):
        state["n"] = 0
    if not isinstance(state.get("days"), dict):
        state["days"] = {}
    return state


def save_state(state: dict[str, Any], path: str | None = None) -> None:
    """Atomically persist state as JSON via a same-directory temp file."""
    target = os.path.abspath(STATE_FILE if path is None else path)
    parent = os.path.dirname(target)
    os.makedirs(parent, exist_ok=True)

    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=parent,
            prefix=f".{os.path.basename(target)}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            json.dump(state, tmp, indent=2, sort_keys=True)
            tmp.write("\n")
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Account and order execution
# ---------------------------------------------------------------------------


def get_equity() -> float:
    """Fetch current account equity from GET /v1/account as a float."""
    data = venue_api("GET", "/v1/account")
    if not isinstance(data, dict) or "equity" not in data:
        raise VenueAPIError(f"Malformed /v1/account response: {data}")
    try:
        equity = float(data["equity"])
    except (TypeError, ValueError) as exc:
        raise VenueAPIError(
            f"Non-numeric equity in /v1/account response: {data['equity']!r}"
        ) from exc
    if not math.isfinite(equity):
        raise VenueAPIError(
            f"Non-finite equity in /v1/account response: {data['equity']!r}"
        )
    return equity


def get_positions() -> dict[str, dict[str, Any]]:
    """Fetch open positions from GET /v1/positions keyed by symbol."""
    data = venue_api("GET", "/v1/positions")
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict) and isinstance(data.get("positions"), list):
        items = data["positions"]
    else:
        raise VenueAPIError(f"Malformed /v1/positions response: {data}")

    open_positions: dict[str, dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        symbol = item.get("symbol")
        if not symbol:
            continue
        try:
            qty = float(item.get("qty", 0.0))
        except (TypeError, ValueError):
            continue
        if qty != 0.0:
            open_positions[str(symbol)] = item
    return open_positions


def _format_qty(qty: float) -> str:
    """Format a positive finite quantity as a decimal string without scientific notation."""
    if not math.isfinite(qty) or qty <= 0.0:
        raise ValueError(f"Order quantity must be finite and positive, got {qty!r}")
    formatted = f"{qty:.10f}".rstrip("0").rstrip(".")
    if not formatted or formatted == "0":
        raise ValueError(f"Order quantity rounds to zero: {qty!r}")
    return formatted


def send_order(
    state: dict[str, Any],
    side: str,
    symbol: str,
    qty: float,
) -> dict[str, Any]:
    """Send a tagged market order (or log it in dry-run mode).

    Increments and persists the order counter in ``state`` *before* calling the
    venue so a mid-request crash can never reuse a ``client_order_id``.
    """
    side_clean = side.strip().lower()
    if side_clean not in ("buy", "sell"):
        raise ValueError(f"Unsupported order side: {side!r}")

    qty_str = _format_qty(float(qty))

    next_n = int(state.get("n", 0)) + 1
    state["n"] = next_n
    tag = f"mf1.{COMMIT8}.{next_n}"
    save_state(state, STATE_FILE)

    payload: dict[str, Any] = {
        "client_order_id": tag,
        "symbol": symbol,
        "asset_class": "crypto",
        "side": side_clean,
        "type": "market",
        "qty": qty_str,
        "time_in_force": "gtc",
    }

    if DRY_RUN:
        log(f"DRY_RUN order {tag} {side_clean} {symbol} qty={qty_str}")
        return {
            "dry_run": True,
            "client_order_id": tag,
            "symbol": symbol,
            "side": side_clean,
            "qty": qty_str,
            "status": "dry_run",
        }

    resp = venue_api("POST", "/v1/orders", payload)
    if not isinstance(resp, dict) or not isinstance(resp.get("order"), dict):
        raise VenueAPIError(f"Malformed /v1/orders response for {tag}: {resp}")

    order: dict[str, Any] = resp["order"]
    status = order.get("status", "unknown")
    filled_qty = order.get("filled_qty", order.get("filled_quantity", "0"))
    log(
        f"ORDER {tag} {side_clean} {symbol} qty={qty_str} "
        f"status={status} filled_qty={filled_qty}"
    )
    return order


def flatten_all(state: dict[str, Any], reason: str) -> None:
    """Close every open position at market, continuing past per-symbol errors."""
    log(f"FLATTEN start reason={reason}")
    positions = get_positions()
    if not positions:
        log(f"FLATTEN no open positions reason={reason}")
        return

    for symbol, pos in sorted(positions.items()):
        try:
            raw_qty = float(pos.get("qty", 0.0))
            if raw_qty == 0.0:
                continue
            pos_side = str(pos.get("side", "")).strip().lower()
            close_side = "buy" if (pos_side == "short" or raw_qty < 0.0) else "sell"
            send_order(state, close_side, symbol, abs(raw_qty))
        except Exception as exc:
            log(f"FLATTEN error closing {symbol}: {exc}")


# ---------------------------------------------------------------------------
# Daily entry logic
# ---------------------------------------------------------------------------

FALLBACK_PICKS: int = 3
FALLBACK_SIZE_SCALE: float = 0.5


def _size_qty_from_notional(
    notional_usd: Decimal,
    price: float,
    increment: float,
) -> float:
    """Convert a USD notional (Decimal) into a quantity floored to ``increment``."""
    if notional_usd <= 0 or not math.isfinite(price) or price <= 0.0 or increment <= 0.0:
        return 0.0
    d_price = Decimal(str(price))
    d_step = Decimal(str(increment))
    steps = (notional_usd / d_price / d_step).to_integral_value(rounding=ROUND_DOWN)
    if steps <= 0:
        return 0.0
    return float(steps * d_step)


def _size_qty(
    equity: float,
    per_name_pct: float,
    price: float,
    increment: float,
) -> float:
    """Convert an equity fraction into a quantity rounded down to ``increment``."""
    if not math.isfinite(equity) or equity <= 0.0 or per_name_pct <= 0.0:
        return 0.0
    d_notional = Decimal(str(equity)) * Decimal(str(per_name_pct))
    return _size_qty_from_notional(d_notional, price, increment)


def _position_notional(
    symbol: str,
    pos: dict[str, Any],
    quote_prices: dict[str, float],
) -> float:
    """Estimate absolute USD notional exposure of an open venue position."""
    mv_raw = pos.get("market_value")
    if mv_raw is not None and mv_raw != "":
        try:
            mv = abs(float(mv_raw))
            if math.isfinite(mv) and mv > 0.0:
                return mv
        except (TypeError, ValueError):
            pass

    try:
        qty = abs(float(pos.get("qty", 0.0)))
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(qty) or qty <= 0.0:
        return 0.0

    for key in ("market_price", "current_price", "avg_entry_price"):
        raw_p = pos.get(key)
        if raw_p is not None and raw_p != "":
            try:
                price = float(raw_p)
                if math.isfinite(price) and price > 0.0:
                    return qty * price
            except (TypeError, ValueError):
                continue

    fallback_price = quote_prices.get(symbol, 0.0)
    return qty * fallback_price if fallback_price > 0.0 else 0.0


def enter(state: dict[str, Any], equity: float) -> list[str]:
    """Select daily long momentum picks, reserve existing exposure, and send buys.

    Uses live venue positions as the source of truth so restarts or partial
    failures never double-buy already-held symbols or exceed ``MAX_GROSS_PCT``.
    Returns the list of chosen venue symbols for the day.
    """
    if not math.isfinite(equity) or equity <= 0.0:
        log(f"ENTER skipped: non-positive equity={equity!r}")
        return []

    open_positions = get_positions()
    held_symbols: set[str] = set(open_positions.keys())

    quoted: list[tuple[str, float, float]] = []
    quote_prices: dict[str, float] = {}
    for symbol, (product_id, _increment) in UNIVERSE.items():
        try:
            price, drift = fetch_coinbase_quote(product_id)
        except Exception as exc:
            log(f"QUOTE error {symbol} ({product_id}): {exc}")
            continue
        log(f"QUOTE {symbol} ({product_id}) price={price:.6g} drift_24h={drift:+.4%}")
        quoted.append((symbol, price, drift))
        quote_prices[symbol] = price

    if not quoted:
        log("ENTER aborted: no quotes available from Coinbase")
        return []

    existing_notional = sum(
        _position_notional(sym, pos, quote_prices)
        for sym, pos in open_positions.items()
    )

    ranked = sorted(quoted, key=lambda item: item[2], reverse=True)
    positives = [item for item in ranked if item[2] > 0.0]

    if positives:
        picks = positives[:MAX_PICKS]
        base_per_name_pct = MAX_PER_NAME_PCT
        mode = "momentum"
    else:
        picks = ranked[:FALLBACK_PICKS]
        base_per_name_pct = MAX_PER_NAME_PCT * FALLBACK_SIZE_SCALE
        mode = "defensive_fallback"

    chosen_symbols = [sym for sym, _price, _drift in picks]
    to_buy: list[tuple[str, float, float]] = []
    for item in picks:
        if item[0] in held_symbols:
            log(f"ENTER skip {item[0]}: already held on venue")
        else:
            to_buy.append(item)

    if not to_buy:
        log(
            f"ENTER mode={mode} picks={chosen_symbols} "
            f"all picks already held (existing_notional={existing_notional:.2f})"
        )
        return chosen_symbols

    d_equity = Decimal(str(equity))
    d_existing = Decimal(str(existing_notional))
    d_max_gross = d_equity * Decimal(str(MAX_GROSS_PCT))
    d_remaining = max(Decimal("0"), d_max_gross - d_existing)

    if d_remaining <= 0:
        log(
            f"ENTER mode={mode} picks={chosen_symbols} skipped buys: "
            f"gross cap reached (existing_notional={existing_notional:.2f}, "
            f"cap={float(d_max_gross):.2f})"
        )
        return chosen_symbols

    d_base_notional = d_equity * Decimal(str(base_per_name_pct))
    d_notional_each = min(d_base_notional, d_remaining / Decimal(len(to_buy)))
    per_name_pct = float(d_notional_each / d_equity)

    log(
        f"ENTER mode={mode} picks={chosen_symbols} "
        f"to_buy={[s for s, _, _ in to_buy]} "
        f"existing_notional={existing_notional:.2f} "
        f"remaining_gross={float(d_remaining):.2f} "
        f"per_name_pct={per_name_pct:.4%} notional_each={float(d_notional_each):.2f}"
    )

    budget_left = d_remaining
    for symbol, price, _drift in to_buy:
        increment = UNIVERSE[symbol][1]
        order_notional = min(d_notional_each, max(Decimal("0"), budget_left))
        qty = _size_qty_from_notional(order_notional, price, increment)
        if qty <= 0.0:
            log(
                f"ENTER skip {symbol}: rounded qty is zero "
                f"(budget_left={float(budget_left):.2f}, price={price:.6g}, step={increment})"
            )
            continue
        try:
            send_order(state, "buy", symbol, qty)
            spent = Decimal(str(qty)) * Decimal(str(price))
            budget_left = max(Decimal("0"), budget_left - spent)
        except Exception as exc:
            log(f"ENTER error buying {symbol}: {exc}")

    return chosen_symbols


# ---------------------------------------------------------------------------
# Per-day control loop
# ---------------------------------------------------------------------------

POLL_INTERVAL_S: int = 240  # ~4 minutes between intraday risk/schedule checks


def _check_name_stops(state: dict[str, Any]) -> None:
    """Sell in full any long position whose mark-to-entry return is <= -2%."""
    try:
        positions = get_positions()
    except Exception as exc:
        log(f"NAME_STOP error fetching positions: {exc}")
        return

    for symbol, pos in sorted(positions.items()):
        try:
            raw_qty = float(pos.get("qty", 0.0))
            pos_side = str(pos.get("side", "")).strip().lower()
            if raw_qty <= 0.0 or pos_side == "short":
                continue

            mark_raw = pos.get("market_price")
            if mark_raw is None or mark_raw == "":
                mark_raw = pos.get("current_price")
            entry_raw = pos.get("avg_entry_price")
            if mark_raw is None or entry_raw is None:
                continue

            mark_price = float(mark_raw)
            entry_price = float(entry_raw)
            if mark_price <= 0.0 or entry_price <= 0.0:
                continue

            name_pnl = (mark_price / entry_price) - 1.0
            if name_pnl <= NAME_STOP_PCT:
                log(
                    f"NAME_STOP {symbol} mark={mark_price:.6g} "
                    f"entry={entry_price:.6g} pnl={name_pnl:+.4%} qty={raw_qty}"
                )
                send_order(state, "sell", symbol, abs(raw_qty))
        except Exception as exc:
            log(f"NAME_STOP error handling {symbol}: {exc}")


def _sleep_anchored(next_tick: float, interval_s: int) -> float:
    """Sleep until ``next_tick`` without cumulative drift or busy-spinning.

    Returns the monotonic timestamp for the following tick.
    """
    now_mono = time.monotonic()
    if next_tick <= now_mono:
        # Fell behind (e.g. slow API calls or suspend); re-anchor cleanly.
        next_tick = now_mono + interval_s
    delay = max(1.0, next_tick - now_mono)
    time.sleep(delay)
    return next_tick + interval_s


def run_day(state: dict[str, Any], day: str) -> None:
    """Manage one UTC trading day from start-equity capture through wrap-up."""
    days = state.setdefault("days", {})
    rec = days.get(day)
    if not isinstance(rec, dict) or "start_equity" not in rec:
        start_equity = get_equity()
        rec = {
            "start_equity": start_equity,
            "peak_pnl": 0.0,
            "entered": False,
            "basket": [],
            "done": None,
        }
        days[day] = rec
        save_state(state, STATE_FILE)
        log(f"DAY {day} initialized start_equity={start_equity:.2f}")
    else:
        rec.setdefault("peak_pnl", 0.0)
        rec.setdefault("entered", False)
        rec.setdefault("basket", [])
        rec.setdefault("done", None)
        start_equity = float(rec["start_equity"])
        log(
            f"DAY {day} resumed start_equity={start_equity:.2f} "
            f"peak={float(rec['peak_pnl']):+.4%} "
            f"entered={rec['entered']} done={rec['done']}"
        )

    if rec.get("done"):
        log(f"DAY {day} already marked done={rec['done']}; skipping loop")
        return

    last_equity = start_equity
    loop_ran = False
    next_tick = time.monotonic() + POLL_INTERVAL_S

    while not rec.get("done"):
        now = utc_now()
        if now.strftime("%Y-%m-%d") != day:
            break

        loop_ran = True
        hhmm = (now.hour, now.minute)

        try:
            equity = get_equity()
        except Exception as exc:
            log(f"DAY {day} error reading equity: {exc}")
            next_tick = _sleep_anchored(next_tick, POLL_INTERVAL_S)
            continue

        last_equity = equity
        pnl_pct = (
            (equity - start_equity) / start_equity if start_equity > 0.0 else 0.0
        )

        peak_pnl = float(rec.get("peak_pnl", 0.0))
        if pnl_pct > peak_pnl:
            peak_pnl = pnl_pct
            rec["peak_pnl"] = peak_pnl
            save_state(state, STATE_FILE)

        log(
            f"TICK {day} equity={equity:.2f} pnl={pnl_pct:+.4%} "
            f"peak={peak_pnl:+.4%} entered={rec['entered']}"
        )

        # 1. Day stop (-0.4% equity) — stops the day even before entry time
        if pnl_pct <= DAY_STOP_PCT:
            flatten_all(state, f"day_stop pnl={pnl_pct:+.4%}")
            rec["done"] = "day_stop"
            save_state(state, STATE_FILE)
            break

        # 2. Profit banking (armed at +0.6% peak, triggers at <= half of peak)
        if peak_pnl >= PROFIT_ARM_PCT and pnl_pct <= peak_pnl * 0.5:
            flatten_all(
                state,
                f"profit_banked peak={peak_pnl:+.4%} pnl={pnl_pct:+.4%}",
            )
            rec["done"] = "banked"
            save_state(state, STATE_FILE)
            break

        # 3. Per-name stop (-2% mark vs avg_entry_price on longs)
        _check_name_stops(state)

        # 4. End-of-day flatten at or after 23:20 UTC (checked before late entry)
        if hhmm >= FLATTEN_UTC:
            flatten_all(state, "eod_utc_flatten")
            rec["done"] = "flattened"
            save_state(state, STATE_FILE)
            break

        # 5. Daily entry at or after 00:20 UTC if not yet entered
        if not rec.get("entered") and hhmm >= ENTRY_UTC:
            basket = enter(state, equity)
            if basket:
                rec["basket"] = basket
                rec["entered"] = True
                save_state(state, STATE_FILE)

        next_tick = _sleep_anchored(next_tick, POLL_INTERVAL_S)

    if loop_ran or "end_equity" not in rec:
        try:
            end_equity = get_equity()
        except Exception as exc:
            log(f"DAY {day} error reading end equity, using last={last_equity:.2f}: {exc}")
            end_equity = last_equity
        rec["end_equity"] = end_equity
        save_state(state, STATE_FILE)
    else:
        end_equity = float(rec["end_equity"])

    final_pnl = (
        (end_equity - start_equity) / start_equity if start_equity > 0.0 else 0.0
    )
    log(
        f"DAY_SUMMARY {day} start_equity={start_equity:.2f} "
        f"end_equity={end_equity:.2f} pnl={final_pnl:+.4%} "
        f"peak={float(rec.get('peak_pnl', 0.0)):+.4%} "
        f"done={rec.get('done')} basket={rec.get('basket', [])}"
    )


# ---------------------------------------------------------------------------
# CLI entrypoints
# ---------------------------------------------------------------------------

RETRY_DELAY_S: int = 120   # 2 minutes after an outer-loop error
OUTER_POLL_S: int = 300    # ~5 minutes between outer-loop iterations


def dry_run_once() -> None:
    """Quote the full universe and print the basket entry logic would pick."""
    quoted: list[tuple[str, float, float]] = []
    for symbol, (product_id, _increment) in UNIVERSE.items():
        try:
            price, drift = fetch_coinbase_quote(product_id)
        except Exception as exc:
            log(f"DRY_RUN_ONCE quote error {symbol} ({product_id}): {exc}")
            continue
        print(f"{symbol:22s} price={price:12.6g} drift_24h={drift:+.4%}", flush=True)
        quoted.append((symbol, price, drift))

    if not quoted:
        print("Basket (none): [] (no quotes retrieved)", flush=True)
        return

    ranked = sorted(quoted, key=lambda item: item[2], reverse=True)
    positives = [item for item in ranked if item[2] > 0.0]
    if positives:
        picks = positives[:MAX_PICKS]
        mode = "momentum"
    else:
        picks = ranked[:FALLBACK_PICKS]
        mode = "defensive_fallback"

    basket = [sym for sym, _price, _drift in picks]
    print(f"Basket ({mode}): {basket}", flush=True)


def main(argv: list[str] | None = None) -> None:
    """Run either --dry-run-once or the continuous live paper-trading daemon."""
    args = sys.argv[1:] if argv is None else argv
    if "--dry-run-once" in args:
        dry_run_once()
        sys.exit(0)

    missing: list[str] = []
    if not CT_API_KEY:
        missing.append("CT_API_KEY must be set")
    if len(COMMIT8) < 8:
        missing.append("COMMIT8 must be at least 8 characters")
    if missing:
        print(f"Configuration error: {'; '.join(missing)}", file=sys.stderr)
        sys.exit(2)

    state = load_state(STATE_FILE)
    log(
        f"STARTUP counter={state['n']} dry_run={DRY_RUN} "
        f"tag=mf1.{COMMIT8} state_file={STATE_FILE}"
    )

    while True:
        today = utc_now().strftime("%Y-%m-%d")
        if today > FINAL_RACE_DAY:
            flatten_all(state, f"race_ended {today} > {FINAL_RACE_DAY}")
            try:
                final_equity = get_equity()
                log(f"RACE_COMPLETE final_equity={final_equity:.2f}")
            except Exception as exc:
                log(f"RACE_COMPLETE error reading final equity: {exc}")
            sys.exit(0)

        day_rec = state.get("days", {}).get(today)
        is_done = isinstance(day_rec, dict) and bool(day_rec.get("done"))
        if not is_done:
            try:
                run_day(state, today)
            except Exception as exc:
                log(
                    f"OUTER error in run_day({today}): {exc}; "
                    f"retrying in {RETRY_DELAY_S}s"
                )
                time.sleep(RETRY_DELAY_S)
                continue

        time.sleep(OUTER_POLL_S)


if __name__ == "__main__":
    main()




