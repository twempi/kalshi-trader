"""Read-only KXBTC15M research. Exchange trades proxy, not replicate, the BRTI."""

import argparse
import asyncio
import gzip
import json
import time
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from math import isfinite
from statistics import fmean

import websockets

from kalshi_trader.api.rest import KalshiRestClient
from kalshi_trader.api.schemas import OrderbookFp
from kalshi_trader.config import FeeSettings, KalshiSettings
from kalshi_trader.execution.fees import fee_per_contract_estimate
from kalshi_trader.market_data.orderbook import OrderBook, Side

SIZE = Decimal(10)
RATE = FeeSettings().taker_rate


def project(ticks: Sequence[tuple[float, float]], close: int) -> float | None:
    """Sample the first 30 completed seconds; hold the last price for the remaining 30."""
    prices = {}
    for ts, price in sorted(ticks):
        if close - 90 <= ts < close - 30 and isfinite(price) and price > 0:
            prices[int(ts)] = price
    if not prices or min(prices) > close - 60 or max(prices) < close - 60:
        return None
    last = prices[min(prices)]
    samples = []
    for second in range(min(prices), close - 30):
        last = prices.get(second, last)
        if second >= close - 60:
            samples.append(last)
    return fmean(samples + [last] * 30)


def probability(estimate: float, strike: float, errors: Sequence[float]) -> float:
    """Replay calibration errors, adding one observation per side to avoid certainty."""
    if not errors or not all(map(isfinite, (estimate, strike, *errors))):
        raise ValueError("need a finite forecast, strike and calibration errors")
    return (1 + sum(estimate + e >= strike for e in errors)) / (2 + len(errors))


def cost(price: Decimal) -> Decimal:
    return price + fee_per_contract_estimate(price, SIZE, RATE)


def choose(p_yes: float, asks: dict[str, Decimal]) -> str | None:
    yes = Decimal(str(p_yes))
    fair = {"yes": yes, "no": 1 - yes}
    edges = {s: fair[s] - cost(p) for s, p in asks.items() if 0 < p < 1}
    best = max(edges, key=edges.__getitem__, default=None)
    return best if best and edges[best] > 0 else None


def simulate(p_yes: float, tape: list, close: int, delay: int) -> tuple[str | None, Decimal | None]:
    """Use the last taker price per side, then the first size-qualified delayed print.

    shortcut: trades are not offers; require recorded books before promotion.
    """
    decision = close - 30
    asks = {}
    prints = sorted(tape, key=lambda row: row[0])
    for ts, side, price, _ in prints:
        if decision - 3 <= ts < decision and side in ("yes", "no"):
            asks[side] = Decimal(price)
    chosen = choose(p_yes, asks)
    if chosen:
        for ts, side, price, size in prints:
            if decision + delay <= ts < decision + 5 and side == chosen and Decimal(size) >= SIZE:
                fill = Decimal(price)
                return chosen, fill if choose(p_yes, {chosen: fill}) else None
    return chosen, None


def forecast(row: dict) -> float | None:
    cb = project(row["coinbase"], row["close"])
    kr = project(row["kraken"], row["close"])
    return None if cb is None or kr is None else (cb + kr) / 2


def replay(rows: list[dict], split: int, delay: int) -> tuple[list[float], dict]:
    errors = []
    pnl = fees = spent = Decimal(0)
    tested = signals = fills = wins = correct = 0
    market_correct = 0
    market_losses, model_losses = [], []
    previous = 0
    for row in rows:
        close, strike, final = row["close"], row["strike"], row["final"]
        if close < previous + 900 or not (0 < strike < float("inf") and 0 < final < float("inf")):
            raise ValueError("invalid or overlapping markets")
        previous = close
        if row["result"] != ("yes" if final >= strike else "no"):
            raise ValueError("settlement inconsistent with strike")
        estimate = forecast(row)
        if estimate is None:
            continue
        if close <= split:
            errors.append(final - estimate)
            continue
        p = probability(estimate, strike, errors)
        tested += 1
        outcome = row["result"] == "yes"
        correct += (p >= 0.5) == outcome
        prior = [r for r in row["tape"] if close - 33 <= r[0] < close - 30]
        if prior:
            _, taker, price_str, _ = max(prior, key=lambda r: r[0])
            market = float(price_str) if taker == "yes" else 1 - float(price_str)
            market_correct += (market >= 0.5) == outcome
            market_losses.append((market - outcome) ** 2)
            model_losses.append((p - outcome) ** 2)
        side, price = simulate(p, row["tape"], close, delay)
        signals += side is not None
        if price is not None:
            fills += 1
            won = side == row["result"]
            wins += won
            debit = cost(price) * SIZE
            spent += debit
            fees += debit - price * SIZE
            pnl += SIZE * won - debit
    return errors, {
        "delay": delay,
        "calibration": len(errors),
        "tested": tested,
        "correct": correct,
        "paired": len(market_losses),
        "market_correct": market_correct,
        "market_brier": fmean(market_losses) if market_losses else None,
        "model_brier": fmean(model_losses) if model_losses else None,
        "signals": signals,
        "fills": fills,
        "wins": wins,
        "spent": spent,
        "fees": fees,
        "pnl": pnl,
    }


def quotes(snapshot: OrderbookFp) -> dict[str, Decimal]:
    book = OrderBook("KXBTC15M")
    book.apply_snapshot(snapshot.yes_dollars, snapshot.no_dollars, source="rest")
    sides: tuple[Side, Side] = ("yes", "no")
    return {s: q[0] for s in sides if (q := book.best_ask(s)) and q[1] >= SIZE}


def ticks(message: dict) -> list[tuple[float, float]]:
    if message.get("type") in ("match", "last_match") and message.get("product_id") == "BTC-USD":
        return [(datetime.fromisoformat(message["time"]).timestamp(), float(message["price"]))]
    if message.get("channel") == "trade":
        return [
            (datetime.fromisoformat(t["timestamp"]).timestamp(), float(t["price"]))
            for t in message["data"]
            if t["symbol"] == "BTC/USD"
        ]
    return []


async def collect(url: str, subscription: dict, cutoff: float) -> list[tuple[float, float]]:
    trades = []
    async with websockets.connect(url, open_timeout=5, close_timeout=1) as ws:
        await ws.send(json.dumps(subscription))
        while time.time() < cutoff:
            try:
                raw = await asyncio.wait_for(ws.recv(), cutoff - time.time())
            except TimeoutError:
                break
            trades.extend(ticks(json.loads(raw)))
    return trades


async def spot(cutoff: float):
    return await asyncio.gather(
        collect(
            "wss://ws-feed.exchange.coinbase.com",
            {"type": "subscribe", "product_ids": ["BTC-USD"], "channels": ["matches"]},
            cutoff,
        ),
        collect(
            "wss://ws.kraken.com/v2",
            {
                "method": "subscribe",
                "params": {"channel": "trade", "symbol": ["BTC/USD"], "snapshot": True},
            },
            cutoff,
        ),
    )


async def observe(errors: list[float]) -> dict:
    """One forward observation only. No order submission or paper account mutation."""
    async with KalshiRestClient(KalshiSettings()) as client:
        markets = await client.get_markets(series_ticker="KXBTC15M", status="open")
        if len(markets) != 1:
            return {"skip": "no unique open market"}
        m = markets[0]
        if not m.close_time or not m.floor_strike or m.strike_type != "greater_or_equal":
            return {"skip": "unknown contract terms"}
        close = int(m.close_time.timestamp())
        if time.time() >= close - 60:
            return {"skip": "too late for settlement window"}
        await asyncio.sleep(max(0, close - 90 - time.time()))
        cb, kr = await spot(close - 30)
        estimate = forecast({"coinbase": cb, "kraken": kr, "close": close})
        if estimate is None:
            return {"skip": "incomplete spot data"}
        p = probability(estimate, m.floor_strike, errors)
        asks = quotes(await client.get_orderbook(m.ticker))
        if time.time() >= close - 25:
            return {"skip": "stale book"}
        return {
            "ticker": m.ticker,
            "projected": estimate,
            "strike": m.floor_strike,
            "p_yes": p,
            "asks": asks,
            "signal": choose(p, asks),
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", help="chronological BTC market records, JSON gzip")
    parser.add_argument("--observe", action="store_true", help="also watch the current window")
    args = parser.parse_args()
    with gzip.open(args.data, "rt") as f:
        data = json.load(f)
    for seconds in (0, 1, 2):
        calibration, summary = replay(data["rows"], data["split"], seconds)
        print(json.dumps(summary, default=str))
    if args.observe:
        print(json.dumps(asyncio.run(observe(calibration)), default=str))
