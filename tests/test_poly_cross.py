"""poly_cross: Kalshi <-> Polymarket pairs (synthetic books and pairs only)."""

from __future__ import annotations

from decimal import Decimal as D
from pathlib import Path

import pytest

from kalshi_trader.config import FeeSettings, PolyCrossStrategySettings, Settings
from kalshi_trader.core.evaluator import ExecutionEvaluator, SizingBudget
from kalshi_trader.core.opportunity import DecisionStatus
from kalshi_trader.market_data.discovery import TrackedMarket
from kalshi_trader.market_data.orderbook import OrderBook
from kalshi_trader.market_data.polymarket import PolymarketBooks, poly_ticker
from kalshi_trader.strategies import build_strategies
from kalshi_trader.strategies.base import ScanContext
from kalshi_trader.strategies.poly_cross import (
    Pair,
    PolyCrossStrategy,
    kalshi_fee_per_contract,
    load_pairs,
    poly_fee_per_contract,
    quotes,
)

FEES = FeeSettings()
COND = "0x" + "ab" * 32
KT = "KXFEDDECISION-27JAN-H25"
PT = poly_ticker(COND)


def pair(side: str = "yes", enabled: bool = True, note: str = "checked both rules") -> Pair:
    return Pair(KT, COND, "111", "222", side, note, enabled)  # type: ignore[arg-type]


def kalshi_book(yes_bid: str, no_bid: str, size: str = "100", ts: float = 1000.0) -> OrderBook:
    book = OrderBook(KT)
    book.apply_snapshot([(D(yes_bid), D(size))], [(D(no_bid), D(size))], source="t", received_at=ts)
    return book


def poly_books(bid: str, ask: str, size: str = "100", ts: float = 1000.0) -> PolymarketBooks:
    feed = PolymarketBooks()
    feed.track({PT: "111"})
    feed.apply_book(
        "111",
        [{"price": bid, "size": size}],
        [{"price": ask, "size": size}],
        source="t",
        received_at=ts,
    )
    return feed


def ctx(kbook: OrderBook, pbook: OrderBook, now: float = 1000.0) -> ScanContext:
    km = TrackedMarket(KT, "KXFEDDECISION-27JAN", "KXFEDDECISION", "", None, "active")
    pm = TrackedMarket(PT, PT, "POLYMARKET", "", None, "active", category="polymarket")
    return ScanContext(now=now, markets={KT: km, PT: pm}, books={KT: kbook, PT: pbook})


def q(side: str, kbook: OrderBook, pbook: OrderBook, rounding: str = "cent"):
    return quotes(
        pair(side),
        kbook,
        pbook,
        taker_rate=D("0.07"),
        kalshi_multiplier=D("1"),
        kalshi_rounding=rounding,
        poly_fee_rate=D("0.01"),
    )


# Kalshi YES 0.70 bid / 0.72 ask (NO bid 0.28); Polymarket YES 0.74 bid / 0.75 ask.
K = ("0.70", "0.28")
P = ("0.74", "0.75")


# ------------------------------------------------------------------ books
def test_kalshi_bids_only_book_inverts_to_asks() -> None:
    book = kalshi_book(*K)
    assert book.best_ask("yes") == (D("0.72"), D("100"))  # 1 - NO bid 0.28
    assert book.best_ask("no") == (D("0.30"), D("100"))  # 1 - YES bid 0.70


def test_polymarket_yes_book_maps_to_the_kalshi_shape() -> None:
    feed = poly_books(*P)
    book = feed.books[PT]
    assert book.best_ask("yes") == (D("0.75"), D("100"))
    assert book.best_ask("no") == (D("0.26"), D("100"))  # the mirrored NO token
    feed.handle_message(
        '{"event_type":"price_change","price_changes":['
        '{"asset_id":"111","price":"0.76","size":"0","side":"SELL"},'
        '{"asset_id":"111","price":"0.745","size":"50","side":"SELL"},'
        '{"asset_id":"222","price":"0.10","size":"9","side":"BUY"}]}'
    )
    assert book.best_ask("yes") == (D("0.745"), D("50"))
    feed.handle_message(
        '{"event_type":"price_change","price_changes":['
        '{"asset_id":"111","price":"0.745","size":"0","side":"SELL"}]}'
    )
    assert book.best_ask("yes") == (D("0.75"), D("100"))
    feed.handle_message(
        '{"event_type":"book","asset_id":"111","bids":[{"price":"1.5","size":"1"}],"asks":[]}'
    )
    assert feed.invalid_messages == 1 and book.best_ask("yes") == (D("0.75"), D("100"))


# -------------------------------------------------------------- gap/fees
def test_gap_in_both_directions_only_one_positive() -> None:
    a, b = q("yes", kalshi_book(*K), poly_books(*P).books[PT])
    assert (a.kalshi_side, a.poly_side, a.gross_gap) == ("yes", "no", D("0.02"))  # 0.72 + 0.26
    assert (b.kalshi_side, b.poly_side, b.gross_gap) == ("no", "yes", D("-0.05"))  # 0.30 + 0.75
    assert a.gross_gap + b.gross_gap == -(D("0.02") + D("0.01"))  # minus both spreads


def test_inverted_side_mapping_picks_the_other_poly_legs() -> None:
    a, b = q("no", kalshi_book(*K), poly_books(*P).books[PT])
    assert (a.kalshi_side, a.poly_side, a.gross_gap) == (
        "yes",
        "yes",
        D("1") - D("0.72") - D("0.75"),
    )
    assert (b.kalshi_side, b.poly_side, b.gross_gap) == ("no", "no", D("1") - D("0.30") - D("0.26"))
    assert pair("yes").poly_side_against("yes") == "no"
    assert pair("no").poly_side_against("yes") == "yes"


def test_fees_and_kalshi_rounding_modes() -> None:
    # Kalshi fee table: 100 contracts at $0.55 -> $1.74 in cents, $1.7325 in centicents.
    assert kalshi_fee_per_contract(D("0.55"), D("100"), D("0.07"), D("1"), "cent") == D("0.0174")
    assert kalshi_fee_per_contract(D("0.55"), D("100"), D("0.07"), D("1"), "centicent") == D(
        "0.017325"
    )
    # One contract at 0.72: 0.014112 -> 0.02 (cent) or 0.0142 (centicent).
    assert kalshi_fee_per_contract(D("0.72"), D("1"), D("0.07"), D("1"), "cent") == D("0.02")
    assert kalshi_fee_per_contract(D("0.72"), D("1"), D("0.07"), D("1"), "centicent") == D("0.0142")
    assert poly_fee_per_contract(D("0.5"), D("100"), D("0.01")) == D("0.0025")
    (a, _) = q("yes", kalshi_book(*K), poly_books(*P).books[PT])
    assert a.net_edge == D("0.02") - D("0.0142") - D("0.001924")


def test_net_edge_gate_rejects_sub_fee_gaps_and_respects_rounding() -> None:
    k, p = kalshi_book(*K, size="1"), poly_books(*P, size="1").books[PT]
    # 1 contract: gross 0.02; Kalshi fee 0.02 in cents, 0.0142 in centicents; poly 0.001924.
    cent = PolyCrossStrategy(PolyCrossStrategySettings(min_edge=D("0.001")), FEES, [pair()])
    (note,) = cent.scan(ctx(k, p))
    assert note.status == DecisionStatus.FILTERED and "net edge" in note.reasons[0]
    fine = PolyCrossStrategy(
        PolyCrossStrategySettings(min_edge=D("0.001"), kalshi_fee_rounding="centicent"),
        FEES,
        [pair()],
    )
    (first,) = fine.scan(ctx(k, p))
    assert first.status == DecisionStatus.FILTERED and "persistence" in first.reasons[0]


def test_candidate_after_persistence_carries_both_legs_and_evaluates() -> None:
    strat = PolyCrossStrategy(PolyCrossStrategySettings(min_edge=D("0.003")), FEES, [pair()])
    k, p = kalshi_book(*K), poly_books(*P).books[PT]
    (first,) = strat.scan(ctx(k, p, now=1000.0))
    assert first.status == DecisionStatus.FILTERED and "persistence" in first.reasons[0]
    (opp,) = strat.scan(ctx(k, p, now=1003.0))
    assert opp.status == DecisionStatus.CANDIDATE and opp.kind == "basket"
    kleg, pleg = opp.legs
    assert (kleg.market_ticker, kleg.side, pleg.market_ticker, pleg.side) == (KT, "yes", PT, "no")
    assert pleg.fee_multiplier == D("0.01") / D("0.07") and opp.guaranteed_payout == D("1")
    assert opp.provenance["best"]["gross_gap"] == "0.02"
    budget = SizingBudget(
        max_loss=D("1000"),
        equity=D("1000"),
        kelly_fraction=D("0.1"),
        max_contracts=opp.max_contracts,  # as the pipeline passes it
    )
    ExecutionEvaluator(D("0.07")).evaluate(opp, {KT: k, PT: p}, budget)
    assert opp.status == DecisionStatus.CANDIDATE and opp.contracts == D("50")  # max_units
    assert opp.expected_profit is not None and 0 < opp.expected_profit < float(D("0.02") * 50)
    # The gap closing resets persistence.
    (gone,) = strat.scan(ctx(kalshi_book("0.70", "0.25"), p, now=1004.0))
    assert gone.status == DecisionStatus.FILTERED and "net edge" in gone.reasons[0]
    (again,) = strat.scan(ctx(k, p, now=1005.0))
    assert "persistence" in again.reasons[0]


def test_books_from_the_future_or_stale_are_rejected() -> None:
    strat = PolyCrossStrategy(PolyCrossStrategySettings(), FEES, [pair()])
    future = poly_books(*P, ts=1000.5).books[PT]
    (note,) = strat.scan(ctx(kalshi_book(*K), future, now=1000.0))
    assert note.status == DecisionStatus.FILTERED and "look-ahead" in note.reasons[0]
    (stale,) = strat.scan(ctx(kalshi_book(*K, ts=900.0), poly_books(*P).books[PT], now=1000.0))
    assert "stale" in stale.reasons[0]


# ------------------------------------------------------------ pair loader
PAIR_TOML = """
[[pairs]]
kalshi_ticker = "{kt}"
poly_condition_id = "{cond}"
poly_yes_token = "1"
poly_no_token = "2"
poly_yes_equals = "{side}"
enabled = {enabled}
resolution_note = "{note}"
"""


def write_pairs(path: Path, *rows: dict) -> Path:
    path.write_text("".join(PAIR_TOML.format(**r) for r in rows))
    return path


def row(kt: str = KT, side: str = "yes", enabled: str = "true", note: str = "verified") -> dict:
    return {"kt": kt, "cond": COND, "side": side, "enabled": enabled, "note": note}


def test_pair_loader_keeps_only_enabled_verified_pairs(tmp_path: Path) -> None:
    path = write_pairs(
        tmp_path / "p.toml", row(), row(kt="KXCPI-26DEC-T0.2", enabled="false", note="")
    )
    (only,) = load_pairs(path)
    assert only.kalshi_ticker == KT and only.poly_ticker == PT
    assert len(load_pairs(path, include_disabled=True)) == 2
    with pytest.raises(ValueError, match="resolution_note"):
        load_pairs(write_pairs(tmp_path / "q.toml", row(note="")))
    with pytest.raises(ValueError, match="poly_yes_equals"):
        load_pairs(write_pairs(tmp_path / "r.toml", row(side="maybe")))
    strat = PolyCrossStrategy(
        PolyCrossStrategySettings(), FEES, load_pairs(path, include_disabled=True)
    )
    assert [p.kalshi_ticker for p in strat.pairs] == [KT]  # disabled pairs never trade


def test_registry_loads_poly_cross_only_when_on(settings: Settings, tmp_path: Path) -> None:
    assert not any(s.name == "poly_cross" for s in build_strategies(settings))
    settings.strategies.poly_cross.mode = "observe"
    settings.strategies.poly_cross.pairs_path = str(write_pairs(tmp_path / "p.toml", row()))
    (strat,) = [s for s in build_strategies(settings) if s.name == "poly_cross"]
    assert isinstance(strat, PolyCrossStrategy) and len(strat.pairs) == 1


def test_shipped_pairs_file_loads() -> None:
    pairs = load_pairs("config/pairs.toml", include_disabled=True)
    assert pairs and all(p.resolution_note for p in pairs if p.enabled)


def test_pipeline_fills_both_legs_on_the_shadow_ledger_and_settles(settings: Settings) -> None:
    from kalshi_trader.core.pipeline import TradingCore
    from kalshi_trader.database.db import Database
    from kalshi_trader.database.repository import Repository

    strat = PolyCrossStrategy(PolyCrossStrategySettings(mode="observe"), FEES, [pair()])
    db = Database(":memory:")
    core = TradingCore(settings, db, Repository(db), [strat], clock=lambda: 1003.0)
    # 0.72 + 0.24: gross 0.04. Deep books so the later-leg liquidity stress does not bind.
    k, p = kalshi_book(*K, size="1000"), poly_books("0.76", "0.77", size="1000").books[PT]
    core.run_cycle(ctx(k, p, now=1000.0))  # first sighting: awaiting persistence
    (opp,) = core.run_cycle(ctx(k, p, now=1003.0))
    assert opp.status == DecisionStatus.OBSERVED  # observe mode: main account untouched
    shadow = core.shadows["poly_cross"]
    legs = {t.market_ticker: t for t in shadow.open_trades()}
    assert set(legs) == {KT, PT} and legs[KT].side == "yes" and legs[PT].side == "no"
    assert legs[KT].entry_contracts == legs[PT].entry_contracts > 0
    assert core.broker.open_trades() == []
    # The event does not happen: Kalshi YES and Polymarket YES both lose, Polymarket NO pays.
    core.settle(KT, "no", None, 2000.0)
    core.settle(PT, "no", None, 2000.0)
    trades = shadow.all_trades()
    assert all(t.status != "open" for t in trades)
    pnl = sum((t.realized_pnl for t in trades), D("0"))
    n = legs[KT].entry_contracts
    assert D("0") < pnl < n * D("0.04")  # the gap minus both legs' fees
