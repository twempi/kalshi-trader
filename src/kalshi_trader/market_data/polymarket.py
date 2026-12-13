"""Polymarket CLOB order books (public endpoints, no auth), in the same ``OrderBook`` shape the
Kalshi feed produces, so the evaluator, risk checks and paper broker work unchanged.

A Polymarket binary market has a YES and a NO token, and the NO book is the mirror of the
YES book (a NO ask at p is a YES bid at 1 - p with the same size; checked live 2026-12-12).
Only the YES token is followed and stored Kalshi-style: YES bids -> ``yes_bids`` and YES asks
at p -> ``no_bids`` at 1 - p, so ``OrderBook.asks("no")`` is the NO token's ask ladder.

* WebSocket ``wss://ws-subscriptions-clob.polymarket.com/ws/market``: a ``book`` snapshot
  per token, then ``price_change`` messages carrying the *new absolute size* of a level
  (no sequence numbers). Reconnects with exponential backoff and jitter, like the Kalshi
  client; a text ``PING`` keeps the connection alive and a silent socket is recycled.
* REST ``GET https://clob.polymarket.com/book?token_id=``: fallback while the socket is down
  and refresh for quiet books. Sizes are absolute, so a REST snapshot never double-counts.
* Resolution: ``GET /markets/{condition_id}`` (``closed`` and ``tokens[].winner``).

Read-only: only GET requests and subscription messages. There is no order code.
Prices and sizes are untrusted input: a price outside (0, 1) or a negative size rejects the
message.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import random
import time
from collections.abc import Iterable, Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx
import websockets

from kalshi_trader.api.ws import WsHealth
from kalshi_trader.logging_setup import get_logger
from kalshi_trader.market_data.orderbook import OrderBook

log = get_logger("polymarket")

CLOB_REST_URL = "https://clob.polymarket.com"
CLOB_WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
GAMMA_URL = "https://gamma-api.polymarket.com"
POLY_PREFIX = "PM-"
ONE = Decimal("1")
ZERO = Decimal("0")
PING_INTERVAL_S = 10.0


def poly_ticker(condition_id: str) -> str:
    """Pseudo-ticker for a Polymarket market inside books/trades (never sent to Kalshi)."""
    return f"{POLY_PREFIX}{condition_id}"


def is_poly_ticker(ticker: str) -> bool:
    return ticker.startswith(POLY_PREFIX)


def _level(raw: Any) -> tuple[Decimal, Decimal]:
    try:
        price, size = Decimal(str(raw["price"])), Decimal(str(raw["size"]))
    except (KeyError, TypeError, InvalidOperation) as exc:
        raise ValueError(f"bad level {raw!r}") from exc
    if not (ZERO < price < ONE) or not size.is_finite() or size < 0:
        raise ValueError(f"level outside bounds {raw!r}")
    return price, size


class PolymarketBooks:
    def __init__(
        self,
        *,
        rest_url: str = CLOB_REST_URL,
        ws_url: str = CLOB_WS_URL,
        http: httpx.AsyncClient | None = None,
        stale_after_s: float = 60.0,
    ) -> None:
        self.rest_url = rest_url.rstrip("/")
        self.ws_url = ws_url
        self._http = http or httpx.AsyncClient(timeout=httpx.Timeout(10.0))
        self.stale_after_s = stale_after_s
        self.books: dict[str, OrderBook] = {}  # by poly ticker
        self._token_to_ticker: dict[str, str] = {}
        self.health = WsHealth()
        self.invalid_messages = 0
        self._resubscribe = asyncio.Event()

    # ------------------------------------------------------------ tracking
    def track(self, yes_tokens: Mapping[str, str]) -> None:
        """Follow ``{poly ticker: YES token id}``; the socket resubscribes if this changed."""
        mapping = {token: ticker for ticker, token in yes_tokens.items()}
        if mapping == self._token_to_ticker:
            return
        self._token_to_ticker = mapping
        for ticker in yes_tokens:
            self.books.setdefault(ticker, OrderBook(ticker))
        self._resubscribe.set()

    # ------------------------------------------------------------- updates
    def apply_book(
        self,
        token: str,
        bids: Iterable[Any],
        asks: Iterable[Any],
        *,
        source: str,
        received_at: float | None = None,
    ) -> bool:
        ticker = self._token_to_ticker.get(token)
        if ticker is None:
            return False
        yes_bids = [_level(b) for b in bids]
        no_bids = [(ONE - p, s) for p, s in (_level(a) for a in asks)]
        self.books[ticker].apply_snapshot(
            yes_bids, no_bids, source=source, received_at=received_at or time.time()
        )
        return True

    def apply_price_change(
        self, token: str, price: Any, size: Any, side: str, received_at: float | None = None
    ) -> bool:
        ticker = self._token_to_ticker.get(token)
        book = self.books.get(ticker) if ticker else None
        if book is None or not book.valid:  # wait for a snapshot first
            return False
        p, s = _level({"price": price, "size": size})
        if side == "BUY":
            levels, key = book.yes_bids, p
        elif side == "SELL":
            levels, key = book.no_bids, ONE - p
        else:
            raise ValueError(f"bad side {side!r}")
        if s > 0:
            levels[key] = s
        else:
            levels.pop(key, None)
        book.updated_at = received_at or time.time()
        return True

    def handle_message(self, raw: str) -> None:
        if raw in ("PONG", "PING"):
            return
        try:
            data = json.loads(raw)
            items = data if isinstance(data, list) else [data]
            now = time.time()
            for item in items:
                if not isinstance(item, dict):
                    continue
                kind = item.get("event_type")
                if kind == "book":
                    self.apply_book(
                        str(item.get("asset_id")),
                        item.get("bids") or [],
                        item.get("asks") or [],
                        source="poly_ws",
                        received_at=now,
                    )
                elif kind == "price_change":
                    for change in item.get("price_changes") or []:
                        self.apply_price_change(
                            str(change.get("asset_id")),
                            change.get("price"),
                            change.get("size"),
                            str(change.get("side")),
                            now,
                        )
        except (ValueError, TypeError, AttributeError) as exc:
            self.invalid_messages += 1
            log.warning("poly_ws_message_rejected", error=str(exc)[:200])

    # ---------------------------------------------------------------- REST
    async def _get(self, path: str, **params: str) -> Any:
        response = await self._http.get(f"{self.rest_url}{path}", params=params or None)
        response.raise_for_status()
        return response.json()

    async def fetch_book(self, token: str) -> dict[str, Any]:
        return await self._get("/book", token_id=token)

    async def poll_rest(self, tickers: Iterable[str]) -> int:
        """Refresh the given books over REST; returns how many were applied."""
        wanted = set(tickers)
        applied = 0
        for token, ticker in list(self._token_to_ticker.items()):
            if ticker not in wanted:
                continue
            try:
                data = await self.fetch_book(token)
                if self.apply_book(
                    token, data.get("bids") or [], data.get("asks") or [], source="poly_rest"
                ):
                    applied += 1
            except (httpx.HTTPError, ValueError) as exc:
                log.warning("poly_book_failed", ticker=ticker, error=str(exc)[:200])
        return applied

    async def resolution(self, condition_id: str) -> str | None:
        """'yes' / 'no' once the market is closed with a winning token, else None."""
        data = await self._get(f"/markets/{condition_id}")
        if not data.get("closed"):
            return None
        for token in data.get("tokens") or []:
            if token.get("winner"):
                outcome = str(token.get("outcome", "")).lower()
                return outcome if outcome in ("yes", "no") else None
        return None

    async def close(self) -> None:
        await self._http.aclose()

    # ----------------------------------------------------------- WebSocket
    async def run(self, stop: asyncio.Event) -> None:
        attempt = 0
        while not stop.is_set():
            tokens = sorted(self._token_to_ticker)
            if not tokens:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=5.0)
                continue
            self._resubscribe.clear()
            try:
                async with websockets.connect(
                    self.ws_url, ping_interval=None, open_timeout=15
                ) as ws:
                    await ws.send(json.dumps({"assets_ids": tokens, "type": "market"}))
                    self.health.connected = True
                    self.health.connects += 1
                    self.health.last_connected_at = time.time()
                    attempt = 0
                    await self._read(ws, stop)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.health.errors += 1
                self.health.last_error = f"{type(exc).__name__}: {str(exc)[:200]}"
                log.warning("poly_ws_disconnected", error=self.health.last_error)
            finally:
                if self.health.connected:
                    self.health.disconnects += 1
                self.health.connected = False
            if stop.is_set() or self._resubscribe.is_set():
                continue  # new token list: reconnect at once
            attempt += 1
            delay = min(60.0, 2.0 ** min(attempt, 6)) * random.uniform(0.5, 1.0)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=delay)

    async def _read(self, ws: Any, stop: asyncio.Event) -> None:
        last_frame = last_ping = time.monotonic()
        while not stop.is_set() and not self._resubscribe.is_set():
            if time.monotonic() - last_ping >= PING_INTERVAL_S:  # busy sockets need it too
                await ws.send("PING")
                last_ping = time.monotonic()
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=PING_INTERVAL_S)
            except TimeoutError:
                if time.monotonic() - last_frame > self.stale_after_s:
                    raise ConnectionError("no frames; recycling the socket") from None
                continue
            last_frame = time.monotonic()
            self.health.messages += 1
            self.health.last_message_at = time.time()
            self.handle_message(raw if isinstance(raw, str) else raw.decode())
