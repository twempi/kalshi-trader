"""Live smoke check for poly_cross on public endpoints only (no API keys, no orders).

    nix develop -c uv run python scripts/poly_cross_smoke.py [output.txt]

1. Kalshi: generic discovery (GET /events?with_nested_markets) of the pairs' series.
2. Polymarket: each pair's Gamma market (ids, tokens, state, fee schedule) must match the file.
3. One REST book per venue per pair -> both directions: asks, gross gap, fees, net edge.
4. The Polymarket WebSocket must deliver a book snapshot within 15 s.
5. CLOB resolution lookup on an already-settled market (the Dec 2026 FOMC "hike 25" pair).
Anything that fails is printed as a failure; no number is filled in.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from datetime import UTC, datetime

import httpx

from kalshi_trader.api.rest import KalshiRestClient
from kalshi_trader.config import load_settings
from kalshi_trader.database.db import Database
from kalshi_trader.database.repository import Repository
from kalshi_trader.market_data.feeds import MarketDataHub
from kalshi_trader.market_data.generic import GenericDiscovery
from kalshi_trader.market_data.polymarket import GAMMA_URL, PolymarketBooks
from kalshi_trader.strategies.poly_cross import load_pairs, quotes

SETTLED_GAMMA_ID = "3215008"  # Dec 2026 FOMC, increase 25 bp (seed pair KXFEDDECISION-26DEC-H25)


async def main(out_path: str) -> None:
    lines: list[str] = []

    def say(text: str = "") -> None:
        print(text)
        lines.append(text)

    settings = load_settings()
    pc = settings.strategies.poly_cross
    pairs = load_pairs(pc.pairs_path)
    say(f"poly_cross smoke check {datetime.now(UTC).isoformat(timespec='seconds')}")
    say(f"pairs file {pc.pairs_path}: {len(pairs)} enabled pairs")
    say(
        f"fees: Kalshi taker {settings.fees.taker_rate} (rounding {pc.kalshi_fee_rounding}), "
        f"Polymarket rate {pc.poly_fee_rate}"
    )
    rest = KalshiRestClient(settings.kalshi, None)
    gamma = httpx.AsyncClient(timeout=20)
    poly = PolymarketBooks()
    hub = MarketDataHub()
    try:
        # 1. Kalshi discovery
        series = sorted({p.series for p in pairs})
        found = await GenericDiscovery(rest, Repository(Database(":memory:")), series).refresh()
        say(
            f"\n[1] Kalshi discovery {series}: {len(found.groups)} open events, "
            f"{len(found.markets)} markets"
        )
        for event in sorted(found.groups):
            if any(p.kalshi_ticker.startswith(event + "-") for p in pairs):
                say(f"    {event}: {found.groups[event].title}")

        # 2. Gamma check
        say("\n[2] Polymarket Gamma")
        ok_pairs = []
        for p in pairs:
            try:
                r = await gamma.get(f"{GAMMA_URL}/markets/{p.poly_market_id}")
                r.raise_for_status()
                m = r.json()
                tokens = json.loads(m["clobTokenIds"])
                match = m["conditionId"] == p.poly_condition_id and tokens == [
                    p.poly_yes_token,
                    p.poly_no_token,
                ]
                fee = (m.get("feeSchedule") or {}).get("rate")
                state = "closed" if m.get("closed") else "open"
                say(
                    f"    {p.kalshi_ticker:<22} gamma {p.poly_market_id} {state} fee_rate={fee} "
                    f"ids_match={match} | {m['question']}"
                )
                kalshi_open = p.kalshi_ticker in found.markets
                if not kalshi_open:
                    say(f"      FAIL: {p.kalshi_ticker} not among open Kalshi markets")
                if match and kalshi_open and not m.get("closed"):
                    ok_pairs.append(p)
            except (httpx.HTTPError, KeyError, ValueError) as exc:
                say(f"    {p.kalshi_ticker}: FAIL Gamma lookup: {exc!r}"[:300])
        say(f"    resolved on both venues: {len(ok_pairs)}/{len(pairs)}")

        # 3. Books and quotes
        say("\n[3] Books (REST) and gaps; size = contracts at both best asks")
        poly.track({p.poly_ticker: p.poly_yes_token for p in ok_pairs})
        for p in ok_pairs:
            try:
                ob = await rest.get_orderbook(p.kalshi_ticker)
                k_at = time.time()
                hub.apply_rest_snapshot(p.kalshi_ticker, ob, k_at)
                await poly.poll_rest([p.poly_ticker])
                kbook, pbook = hub.books[p.kalshi_ticker], poly.books[p.poly_ticker]
                if not pbook.valid:
                    say(f"    {p.kalshi_ticker}: FAIL no Polymarket book")
                    continue
                apart = abs((pbook.updated_at or 0) - k_at)
                mult = found.markets[p.kalshi_ticker].fee_multiplier
                say(
                    f"  {p.kalshi_ticker} <-> {p.poly_ticker[:14]}... poly_yes_equals="
                    f"{p.poly_yes_equals} (Kalshi fee multiplier {mult}; books {apart:.2f}s apart)"
                )
                for q in quotes(
                    p,
                    kbook,
                    pbook,
                    taker_rate=settings.fees.taker_rate,
                    kalshi_multiplier=mult,
                    kalshi_rounding=pc.kalshi_fee_rounding,
                    poly_fee_rate=pc.poly_fee_rate,
                ):
                    verdict = "PASS gate" if q.net_edge >= pc.min_edge else "below min_edge"
                    say(
                        f"    K {q.kalshi_side:<3} ask {q.kalshi_ask} + P {q.poly_side:<3} ask "
                        f"{q.poly_ask} | size {q.size} | gross {q.gross_gap:+.3f} | fees "
                        f"K {q.kalshi_fee:.5f} + P {q.poly_fee:.5f} | net {q.net_edge:+.5f} "
                        f"({verdict})"
                    )
            except Exception as exc:  # report and continue; never invent a number
                say(f"    {p.kalshi_ticker}: FAIL {type(exc).__name__}: {exc}"[:300])

        # 4. WebSocket
        say("\n[4] Polymarket WebSocket")
        for book in poly.books.values():
            book.invalidate()
        stop = asyncio.Event()
        task = asyncio.create_task(poly.run(stop))
        deadline = time.time() + 15
        while time.time() < deadline and not any(
            b.valid and b.source == "poly_ws" for b in poly.books.values()
        ):
            await asyncio.sleep(0.25)
        ws_books = [t for t, b in poly.books.items() if b.valid and b.source == "poly_ws"]
        await asyncio.sleep(2)
        stop.set()
        await task
        h = poly.health
        say(
            f"    connects={h.connects} messages={h.messages} invalid={poly.invalid_messages} "
            f"books_via_ws={len(ws_books)}/{len(poly.books)} last_error={h.last_error}"
        )
        if ws_books:
            b = poly.books[ws_books[0]]
            say(
                f"    e.g. {ws_books[0][:14]}...: YES ask {b.best_ask('yes')}, NO ask "
                f"{b.best_ask('no')}"
            )

        # 5. Resolution lookup
        say("\n[5] Resolution lookup (settlement path)")
        try:
            r = await gamma.get(f"{GAMMA_URL}/markets/{SETTLED_GAMMA_ID}")
            r.raise_for_status()
            m = r.json()
            result = await poly.resolution(m["conditionId"])
            say(
                f"    gamma {SETTLED_GAMMA_ID} '{m['question']}': closed={m.get('closed')} "
                f"outcomePrices={m.get('outcomePrices')} -> CLOB resolution {result!r}"
            )
            k = await rest.get_market("KXFEDDECISION-26DEC-H25")
            say(f"    Kalshi KXFEDDECISION-26DEC-H25: status={k.status} result={k.result!r}")
        except Exception as exc:
            say(f"    FAIL {type(exc).__name__}: {exc}"[:300])
    finally:
        await rest.close()
        await gamma.aclose()
        await poly.close()
    with open(out_path, "w") as fh:
        fh.write("\n".join(lines) + "\n")
    print(f"\nwritten to {out_path}")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "poly_cross_smoke.txt"))
