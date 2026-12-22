from decimal import Decimal

from kalshi_trader.api.schemas import OrderbookFp
from kalshi_trader.research import btc_settlement as btc


def test_projection_uses_only_completed_seconds_and_carries_last_price():
    # Close at 120; first 15 seconds at 100, next 15 and projected 30 at 104.
    ticks = [(59, 100), (75, 104), (90, 500)]
    assert btc.project(ticks, 120) == 103
    assert btc.project(ticks[1:], 120) is None
    assert btc.project([(59, 100)], 120) is None


def test_probability_counts_ties_as_yes_and_signal_pays_rounded_fees():
    assert btc.probability(100, 101, [-1, 1, 2]) == 0.6
    assert btc.choose(0.51, {"yes": Decimal("0.50")}) is None
    assert btc.choose(0.4, {"no": Decimal("0.50")}) == "no"


def test_delayed_print_cannot_choose_side_or_fill_before_latency():
    tape = [
        [89, "yes", "0.55", "20"],
        [91, "yes", "0.20", "20"],
        [92, "no", "0.10", "10"],
        [93, "yes", "0.56", "10"],
    ]
    assert btc.simulate(0.6, tape, 120, 2) == ("yes", Decimal("0.56"))
    assert btc.simulate(0.6, tape[:-1], 120, 2) == ("yes", None)
    assert btc.simulate(0.5, tape, 120, 2) == (None, None)
    assert btc.simulate(0.57, tape, 120, 2) == ("yes", None)


def test_replay_never_calibrates_on_held_out_settlements():
    def market(close, final):
        ticks = [(close - 61, 100), (close - 31, 100)]
        return dict(
            close=close,
            coinbase=ticks,
            kraken=ticks,
            strike=100,
            final=final,
            result="yes" if final >= 100 else "no",
            tape=[[close - 31, "yes", "0.50", "20"], [close - 28, "yes", "0.50", "10"]],
        )

    rows = [market(900, 101), market(1800, 99), market(2700, 99)]
    errors, report = btc.replay(rows, 900, 2)
    assert errors == [1]
    assert report["fills"] == 2
    assert report["pnl"] == Decimal("-10.36")
    assert report["market_correct"] == 0
    assert report["paired"] == 2
    assert report["market_brier"] == 0.25
    assert report["model_brier"] > report["market_brier"]


def test_no_false_profit_at_exact_break_even():
    assert btc.cost(Decimal("0.16")) == Decimal("0.17")
    assert btc.choose(0.83, {"no": Decimal("0.16")}) is None


def test_live_quotes_require_size_and_complement_opposite_bid():
    book = OrderbookFp.model_validate(
        {"yes_dollars": [["0.33", "10"]], "no_dollars": [["0.66", "9"]]}
    )
    assert btc.quotes(book) == {"no": Decimal("0.67")}


def test_live_ticks_only_accept_btc_usd():
    stamp = "2026-12-22T05:30:00Z"
    trade = {"type": "match", "product_id": "BTC-USD", "time": stamp, "price": "45000"}
    assert btc.ticks(trade) == [(1797917400, 45000)]
    assert btc.ticks(dict(trade, product_id="ETH-USD")) == []
    kr = {"channel": "trade", "data": [{"symbol": "BTC/USD", "timestamp": stamp, "price": 45000}]}
    assert btc.ticks(kr) == btc.ticks(trade)
