"""poly_cross: the same binary event on Kalshi and Polymarket, bought on both venues.

A pair (``config/pairs.toml``) links a Kalshi market to a Polymarket market whose outcome
is the same, or the opposite (``poly_yes_equals``: which Kalshi side Polymarket's YES pays
with). Buying Kalshi YES plus the Polymarket side that pays when Kalshi YES loses (or
Kalshi NO plus the side that pays when it wins) pays exactly $1 whatever happens, *if both
venues resolve the same way*. Per scan and pair, at the two best asks::

    dir A: kalshi YES ask + poly ask of the side paying on Kalshi NO
    dir B: kalshi NO ask  + poly ask of the side paying on Kalshi YES
    gross_gap = 1 - (kalshi ask + poly ask)       (A + B = -(both spreads): at most one > 0)
    net_edge  = gross_gap - kalshi fee - poly fee  (per contract, at the top-of-book size)

Kalshi fee: 0.07 * M * C * P * (1 - P), debit rounded up to the cent or centicent
(``kalshi_fee_rounding``). Polymarket fee: ``poly_fee_rate`` * C * p * (1 - p), rounded to
$0.00001 (market fee schedule, Gamma ``feeSchedule``; rate 0.01 for the Fed/CPI markets on
2026-12-12). A candidate is emitted when net_edge >= ``min_edge`` persists for
``min_persistence_scans`` scans over ``min_persistence_s``. The shared evaluator then sizes
it as a two-leg basket (guaranteed payout 1, legging risk budgeted) on both books.

Paper fills charge the Polymarket leg through Kalshi's fee formula with
``fee_multiplier = poly_fee_rate / taker_rate`` (the same curve) and Kalshi's cent rounding,
which overstates its fee by under $0.01 per order.

Residual risks this cannot remove: the venues settle differently (3 of 177 settled Fed/CPI
pairs did in the 2024-26 study by wtcan/pm-arbitrage-public), legging, books moving between
legs, and capital locked on two venues until both settle.
"""

from __future__ import annotations

import hashlib
import json
import re
import tomllib
from dataclasses import dataclass
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

from kalshi_trader.api.schemas import validate_ticker
from kalshi_trader.config import PROJECT_ROOT, FeeSettings, PolyCrossStrategySettings
from kalshi_trader.core.opportunity import DecisionStatus, Leg, Opportunity
from kalshi_trader.execution.fees import buy_cash_debit, order_trade_fee
from kalshi_trader.market_data.discovery import TrackedMarket
from kalshi_trader.market_data.orderbook import OrderBook, Side, other_side
from kalshi_trader.market_data.polymarket import poly_ticker
from kalshi_trader.strategies.base import ScanContext, Strategy

ONE = Decimal("1")
ZERO = Decimal("0")
MAX_LIMIT = Decimal("0.99")
POLY_FEE_QUANTUM = Decimal("0.00001")
PRECISION = {"cent": Decimal("0.01"), "centicent": Decimal("0.0001")}
CONDITION_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")


# ------------------------------------------------------------------ pairs
@dataclass(frozen=True)
class Pair:
    kalshi_ticker: str
    poly_condition_id: str
    poly_yes_token: str
    poly_no_token: str
    poly_yes_equals: Side  # "yes": Polymarket YES pays exactly when Kalshi YES does
    resolution_note: str
    enabled: bool
    poly_market_id: str = ""
    poly_question: str = ""

    @property
    def poly_ticker(self) -> str:
        return poly_ticker(self.poly_condition_id)

    @property
    def series(self) -> str:
        return self.kalshi_ticker.split("-", 1)[0]

    def poly_side_against(self, kalshi_side: Side) -> Side:
        """The Polymarket side that pays exactly when ``kalshi_side`` loses."""
        loses_on = other_side(kalshi_side)
        return loses_on if self.poly_yes_equals == "yes" else other_side(loses_on)


def _pair(raw: dict[str, Any]) -> Pair:
    try:
        pair = Pair(
            kalshi_ticker=validate_ticker(raw["kalshi_ticker"]),
            poly_condition_id=str(raw["poly_condition_id"]),
            poly_yes_token=str(raw["poly_yes_token"]),
            poly_no_token=str(raw["poly_no_token"]),
            poly_yes_equals=raw["poly_yes_equals"],
            resolution_note=str(raw.get("resolution_note", "")).strip(),
            enabled=bool(raw.get("enabled", False)),
            poly_market_id=str(raw.get("poly_market_id", "")),
            poly_question=str(raw.get("poly_question", "")),
        )
    except KeyError as exc:
        raise ValueError(f"pair {raw.get('kalshi_ticker')!r}: missing {exc}") from exc
    where = f"pair {pair.kalshi_ticker}"
    if pair.poly_yes_equals not in ("yes", "no"):
        raise ValueError(f"{where}: poly_yes_equals must be 'yes' or 'no'")
    if not CONDITION_RE.match(pair.poly_condition_id):
        raise ValueError(f"{where}: poly_condition_id is not a 0x + 64-hex id")
    if not (pair.poly_yes_token.isdigit() and pair.poly_no_token.isdigit()):
        raise ValueError(f"{where}: Polymarket token ids must be decimal strings")
    if pair.enabled and not pair.resolution_note:
        raise ValueError(f"{where}: enabled pairs need a verified resolution_note")
    return pair


def load_pairs(path: str | Path, *, include_disabled: bool = False) -> list[Pair]:
    """Pairs from a TOML file (``[[pairs]]`` tables). Only enabled pairs unless asked."""
    file = Path(path)
    if not file.is_absolute():
        file = PROJECT_ROOT / file
    with file.open("rb") as fh:
        rows = tomllib.load(fh).get("pairs", [])
    pairs = [_pair(r) for r in rows]
    seen: set[tuple[str, str]] = set()
    for p in pairs:
        key = (p.kalshi_ticker, p.poly_condition_id)
        if key in seen:
            raise ValueError(f"duplicate pair {key}")
        seen.add(key)
    return [p for p in pairs if include_disabled or p.enabled]


# ------------------------------------------------------------ gap and fees
def kalshi_fee_per_contract(
    price: Decimal, contracts: Decimal, rate: Decimal, multiplier: Decimal, rounding: str
) -> Decimal:
    trade_fee = order_trade_fee([(price, contracts)], rate, multiplier)
    _, fee = buy_cash_debit(price * contracts, trade_fee, PRECISION[rounding])
    return fee / contracts


def poly_fee_per_contract(price: Decimal, contracts: Decimal, rate: Decimal) -> Decimal:
    fee = (rate * contracts * price * (ONE - price)).quantize(POLY_FEE_QUANTUM, ROUND_HALF_UP)
    return fee / contracts


@dataclass(frozen=True)
class Quote:
    kalshi_side: Side
    poly_side: Side
    kalshi_ask: Decimal
    poly_ask: Decimal
    size: Decimal  # contracts on offer at both best asks (whole, at least 1 for the fee)
    kalshi_fee: Decimal  # per contract
    poly_fee: Decimal  # per contract

    @property
    def gross_gap(self) -> Decimal:
        return ONE - self.kalshi_ask - self.poly_ask

    @property
    def fees(self) -> Decimal:
        return self.kalshi_fee + self.poly_fee

    @property
    def net_edge(self) -> Decimal:
        return self.gross_gap - self.fees

    def as_dict(self) -> dict[str, str]:
        return {
            "direction": f"kalshi {self.kalshi_side} + poly {self.poly_side}",
            "kalshi_ask": str(self.kalshi_ask),
            "poly_ask": str(self.poly_ask),
            "size": str(self.size),
            "gross_gap": str(self.gross_gap),
            "kalshi_fee": str(self.kalshi_fee),
            "poly_fee": str(self.poly_fee),
            "net_edge": str(self.net_edge),
        }


def quotes(
    pair: Pair,
    kalshi_book: OrderBook,
    poly_book: OrderBook,
    *,
    taker_rate: Decimal,
    kalshi_multiplier: Decimal,
    kalshi_rounding: str,
    poly_fee_rate: Decimal,
) -> list[Quote]:
    """Both directions at the best asks (a direction with a missing ask is left out)."""
    out = []
    for k_side in ("yes", "no"):
        p_side = pair.poly_side_against(k_side)  # type: ignore[arg-type]
        k, p = kalshi_book.best_ask(k_side), poly_book.best_ask(p_side)  # type: ignore[arg-type]
        if k is None or p is None:
            continue
        size = max(ONE, min(k[1], p[1]).to_integral_value(rounding=ROUND_FLOOR))
        out.append(
            Quote(
                kalshi_side=k_side,  # type: ignore[arg-type]
                poly_side=p_side,
                kalshi_ask=k[0],
                poly_ask=p[0],
                size=size,
                kalshi_fee=kalshi_fee_per_contract(
                    k[0], size, taker_rate, kalshi_multiplier, kalshi_rounding
                ),
                poly_fee=poly_fee_per_contract(p[0], size, poly_fee_rate),
            )
        )
    return out


# --------------------------------------------------------------- strategy
class PolyCrossStrategy(Strategy):
    name = "poly_cross"
    version = "1"
    category = "poly_cross"
    requires_score = False

    def __init__(
        self, settings: PolyCrossStrategySettings, fees: FeeSettings, pairs: list[Pair]
    ) -> None:
        super().__init__(settings, fees)
        self.settings: PolyCrossStrategySettings = settings
        wanted = set(settings.series_tickers)
        self.pairs = [p for p in pairs if p.enabled and (not wanted or p.series in wanted)]
        self._persistence: dict[str, tuple[float, int]] = {}
        self._seen: set[str] = set()

    @property
    def config_hash(self) -> str:
        # The traded pairs are part of the rules: a different set restarts the evidence.
        pairs = sorted(
            (p.kalshi_ticker, p.poly_condition_id, p.poly_yes_equals) for p in self.pairs
        )
        raw = super().config_hash + json.dumps(pairs)
        return hashlib.blake2b(raw.encode(), digest_size=8).hexdigest()

    @property
    def poly_fee_multiplier(self) -> Decimal:
        return self.settings.poly_fee_rate / self.fees.taker_rate

    def scan(self, ctx: ScanContext) -> list[Opportunity]:
        self._seen = set()
        out = [self._scan_pair(ctx, pair) for pair in self.pairs]
        for key in list(self._persistence):
            if key not in self._seen:  # the gap closed: persistence starts over
                del self._persistence[key]
        return out

    def _book_problem(self, ctx: ScanContext, label: str, book: OrderBook | None) -> str | None:
        if book is None or not book.valid:
            return f"no valid {label} book"
        if book.updated_at is None or book.updated_at > ctx.now:
            return f"{label} book is newer than the scan time (look-ahead)"
        age = ctx.now - book.updated_at
        if age > self.settings.max_book_age_s:
            return f"{label} book stale ({age:.1f}s > {self.settings.max_book_age_s}s)"
        return None

    def _scan_pair(self, ctx: ScanContext, pair: Pair) -> Opportunity:
        s = self.settings
        market = ctx.markets.get(pair.kalshi_ticker)
        if market is None:
            return self._note(
                ctx, pair, None, DecisionStatus.UNSUPPORTED, "Kalshi market not discovered"
            )
        if not market.tradable:
            return self._note(
                ctx, pair, market, DecisionStatus.FILTERED, f"Kalshi market {market.status}"
            )
        kbook, pbook = ctx.books.get(pair.kalshi_ticker), ctx.books.get(pair.poly_ticker)
        for label, book in (("Kalshi", kbook), ("Polymarket", pbook)):
            problem = self._book_problem(ctx, label, book)
            if problem:
                return self._note(ctx, pair, market, DecisionStatus.FILTERED, problem)
        assert kbook is not None and pbook is not None
        found = quotes(
            pair,
            kbook,
            pbook,
            taker_rate=self.fees.taker_rate,
            kalshi_multiplier=market.fee_multiplier,
            kalshi_rounding=s.kalshi_fee_rounding,
            poly_fee_rate=s.poly_fee_rate,
        )
        if not found:
            return self._note(
                ctx, pair, market, DecisionStatus.FILTERED, "no ask on a leg in either direction"
            )
        best = max(found, key=lambda q: q.net_edge)
        detail = {"quotes": [q.as_dict() for q in found], "best": best.as_dict()}
        for label, book, side in (
            ("Kalshi", kbook, best.kalshi_side),
            ("Polymarket", pbook, best.poly_side),
        ):
            spread = book.spread(side)
            if spread is None or spread > s.max_spread:
                return self._note(
                    ctx,
                    pair,
                    market,
                    DecisionStatus.FILTERED,
                    f"{label} {side} spread {spread} > {s.max_spread}",
                    detail,
                )
        if best.net_edge < s.min_edge:
            return self._note(
                ctx,
                pair,
                market,
                DecisionStatus.FILTERED,
                f"net edge {best.net_edge:+.5f} < {s.min_edge} (gross {best.gross_gap:+.4f}, "
                f"fees {best.fees:.5f}, {best.as_dict()['direction']})",
                detail,
            )
        opp = self._basket(ctx, pair, market, kbook, pbook, best, detail)
        key = opp.opportunity_id
        self._seen.add(key)
        first, count = self._persistence.get(key, (ctx.now, 0))
        count += 1
        self._persistence[key] = (first, count)
        if count < s.min_persistence_scans or ctx.now - first < s.min_persistence_s:
            opp.reject(
                DecisionStatus.FILTERED,
                f"awaiting persistence ({count}/{s.min_persistence_scans} scans, "
                f"{ctx.now - first:.1f}/{s.min_persistence_s}s)",
            )
        return opp

    def _basket(
        self,
        ctx: ScanContext,
        pair: Pair,
        market: TrackedMarket,
        kbook: OrderBook,
        pbook: OrderBook,
        q: Quote,
        detail: dict[str, Any],
    ) -> Opportunity:
        def leg(ticker: str, book: OrderBook, side: Side, mult: Decimal, ranges: list) -> Leg:
            bid, ask = book.best_bid(side), book.best_ask(side)
            return Leg(
                market_ticker=ticker,
                event_ticker=market.event_ticker,
                side=side,
                fee_multiplier=mult,
                price_ranges=ranges,
                best_bid=bid[0] if bid else None,
                best_ask=ask[0] if ask else None,
                ask_size=ask[1] if ask else None,
                limit_price=MAX_LIMIT,
            )

        ages = [b.age_s(ctx.now) for b in (kbook, pbook)]
        return Opportunity(
            strategy=self.name,
            strategy_version=self.version_tag,
            kind="basket",
            category="poly_cross",
            event_ticker=market.event_ticker,
            legs=[
                leg(
                    pair.kalshi_ticker,
                    kbook,
                    q.kalshi_side,
                    market.fee_multiplier,
                    list(market.price_ranges),
                ),
                leg(pair.poly_ticker, pbook, q.poly_side, self.poly_fee_multiplier, []),
            ],
            observed_ts=ctx.now,
            title=market.title or pair.kalshi_ticker,
            guaranteed_payout=ONE,
            relationship=f"poly_cross: Polymarket YES = Kalshi {pair.poly_yes_equals.upper()}",
            min_edge=self.settings.min_edge,
            edge_gated=True,
            requires_score=False,
            correlation_group=f"poly_cross:{market.series_ticker}",
            max_contracts=Decimal(self.settings.max_units),
            book_age_s=max((a for a in ages if a is not None), default=None),
            provenance={
                **detail,
                "poly_market_id": pair.poly_market_id,
                "poly_condition_id": pair.poly_condition_id,
                "resolution_note": pair.resolution_note,
                "residual_risks": "venues settle differently; legging; capital locked",
            },
            reason=f"{q.as_dict()['direction']}: gross {q.gross_gap} - fees {q.fees:.5f} "
            f"= {q.net_edge:+.5f}/unit",
        )

    def _note(
        self,
        ctx: ScanContext,
        pair: Pair,
        market: TrackedMarket | None,
        status: DecisionStatus,
        reason: str,
        detail: dict[str, Any] | None = None,
    ) -> Opportunity:
        event = market.event_ticker if market else pair.kalshi_ticker.rsplit("-", 1)[0]
        return Opportunity(
            strategy=self.name,
            strategy_version=self.version_tag,
            kind="basket",
            category="poly_cross",
            event_ticker=event,
            legs=[Leg(pair.kalshi_ticker, event, "yes"), Leg(pair.poly_ticker, event, "yes")],
            observed_ts=ctx.now,
            title=(market.title if market else "") or pair.kalshi_ticker,
            provenance=dict(detail or {}),
            status=status,
            reasons=[reason],
        )
