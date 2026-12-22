# kalshi-trader

A locally hosted, **multi-strategy** quantitative research and **paper-trading** platform for
Kalshi prediction markets.

It discovers markets, streams their order books (and, for tennis, live point-by-point scores),
lets several independent strategies propose opportunities, evaluates every proposal at its
*actual executable* size and cost, ranks them centrally, and executes the survivors in a
**simulated** paper account against real, live Kalshi prices. Every observation and every
decision (including every rejection and its reason) is recorded so strategies can be replayed,
compared and either validated or rejected on evidence.

No strategy in this repository has demonstrated profitability. The platform exists to find out
whether any can, without assuming it. Zero trades is an acceptable outcome when nothing clears
the requirements.

> **No real money.** The application never places real orders. The REST client refuses any
> non-`GET` request (`ReadOnlyViolation`), no order endpoints exist in the code base, and a test
> asserts that. API credentials are optional and only needed for the real-time WebSocket feed.
> All P&L shown anywhere is **simulated**.

---

## Contents

1. [What works today](#what-works-today)
2. [Architecture](#architecture)
3. [Strategies and operating modes](#strategies-and-operating-modes)
4. [How opportunities are evaluated, ranked and allocated](#how-opportunities-are-evaluated-ranked-and-allocated)
5. [The tennis probability model](#the-tennis-probability-model)
6. [Installation on NixOS](#installation-on-nixos)
7. [Configuration and API credentials](#configuration-and-api-credentials)
8. [Running the application](#running-the-application)
9. [The dashboard](#the-dashboard)
10. [Starting, pausing and stopping paper trading](#starting-pausing-and-stopping-paper-trading)
11. [Running continuously (systemd user service)](#running-continuously-systemd-user-service)
12. [Running on a NixOS server (nix-inputs module)](#running-on-a-nixos-server-nix-inputs-module)
13. [Backtesting and research](#backtesting-and-research)
14. [Strategy evaluation and selection](#strategy-evaluation-and-selection)
15. [Understanding the performance statistics](#understanding-the-performance-statistics)
16. [Running the tests](#running-the-tests)
17. [Logs and data files](#logs-and-data-files)
18. [Data sources: free vs paid](#data-sources-free-vs-paid)
19. [Known limitations and missing data](#known-limitations-and-missing-data)
20. [Results to date](#results-to-date)
21. [Milestone status](#milestone-status)
22. [Troubleshooting](#troubleshooting)

---

## What works today

| Capability | Status |
| --- | --- |
| Tennis market discovery (ATP, WTA, Challenger, ITF match-winner series) | Verified live 2026-11-02: 45 matches / 90 markets |
| Generic event discovery for cross-market research (`GET /events?with_nested_markets`) | Implemented and unit-tested; opt-in per series (`strategies.cross_market.series_tickers`), not yet run live |
| Order books over REST (public) / WebSocket (API key) | REST verified live; WebSocket tested against a local fake server only |
| Live tennis scores (Kalshi Live Data) with freshness checks | Verified live; CDN `Age` header captured, out-of-order responses rejected |
| Shared strategy framework (Opportunity, evaluator, risk, allocator, diagnostics) | Unit- and integration-tested; run live 2026-11-02 |
| Strategy A/C `tennis_model` (statistical mispricing, all match stages) | Observe mode since 2026-11-20 (was paper); no edge over the market since Nov 9 |
| Strategy B `cross_market` (verified settlement relationships, multi-leg) | Paper mode for tennis pairs; generic relationships unit-tested only |
| Strategy D `market_making` | **Research simulation only** (pessimistic fill model); never paper capital |
| `poly_cross` (Kalshi + Polymarket same-event baskets) | Added 2026-12-12, `mode = "off"`; unit/pipeline-tested; live smoke check of discovery, both venues' books, the Polymarket WebSocket and resolution lookup passed; never forward-tested |
| Baselines: `late_match` (original rules), `price_threshold`, market-implied benchmark | `late_match` paper mode since 2026-11-20 (passed the evidence gate); `price_threshold` observe; benchmark in model evaluation |
| Per-strategy shadow ledgers + evidence-based strategy lifecycle | Unit-tested; run live |
| Paper broker: book-walking fills, exact fees, partial fills, basket unwinds, settlement | Unit-tested with hand-checked numbers |
| Event-driven replay with chronological settlement | Tested (capital-recycling scenario) and run on the recorded database |
| Model evaluation vs market, sensitivity analysis | Implemented; 894 settled matches recorded on the server by 2026-11-04 |
| Probability calibration of the tennis model (held-out fit, decision check, `research calibrate`) | Implemented and unit-tested; not yet fitted on the server's data, so off in the shipped config |
| Dashboard: overview, opportunities, strategies, diagnostics, research, markets, analytics, health | Verified in a browser against live-recorded data |
| NixOS service module (nix-inputs) / systemd user unit | Unchanged; NixOS module tested in VMs earlier |

## Architecture

```
 Kalshi REST (public)         Kalshi WebSocket (API key)        Kalshi Live Data (public)
 markets, events, books,      order-book deltas,                tennis scores
 status, settlement           lifecycle events                  (+ HTTP Age of the cache)
        │                             │                                 │
        ▼                             ▼                                 ▼
 TennisDiscovery / GenericDiscovery ─► MarketDataHub ◄──┐        TennisTracker
 (tracked markets, related groups)    (valid books)    │   (regression guard, freshness,
                                              │         │    pre-match prior, Markov model)
                                              ▼         │                │
                         ScanContext (one instant: markets, books, matches, groups)
                                              ▼
              Strategies ──► Opportunity proposals (candidates + filtered/unsupported notes)
   tennis_model · cross_market · late_match · price_threshold     market_making (research sim)
                                              ▼
 TradingCore (shared by live engine and replay; clock injected)
   market checks ─► portfolio checks ─► risk budget ─► ExecutionEvaluator ─► allocator rank
   ─► re-check on current state ─► PaperBroker (main account)   +   per-strategy shadow ledgers
                                              ▼
 SQLite (WAL): snapshots · opportunities · diagnostics · predictions · orders · trades · equity
               · strategy state · safety flags · backtest runs (with config, universe, ledger)
                                              ▼
                     Dashboard (FastAPI, 127.0.0.1) · CLI · replay · research
```

| Path | Responsibility |
| --- | --- |
| `src/kalshi_trader/core/opportunity.py` | Standard `Opportunity` / `Leg` / `FairValue` types and decision statuses |
| `src/kalshi_trader/core/evaluator.py` | Execution-aware sizing: walks the book for the final size, exact fees, EV at the final fill, basket legging risk |
| `src/kalshi_trader/core/allocator.py` | Ranking objective (documented below) |
| `src/kalshi_trader/core/pipeline.py` | `TradingCore`: the single decision path, main + shadow ledgers, basket execution |
| `src/kalshi_trader/core/registry.py` | Strategy lifecycle and evidence requirements |
| `src/kalshi_trader/core/diagnostics.py` | Per-strategy outcome/reason counts and the opportunity log |
| `src/kalshi_trader/core/tennis_tracker.py` | Tennis state shared by live and replay: freshness, regression guard, priors, estimates |
| `src/kalshi_trader/strategies/` | `stat_mispricing.py` (A/C), `cross_market.py` (B), `market_making.py` (D), `late_match.py`, `price_threshold.py`, `poly_cross.py` (Kalshi ↔ Polymarket pairs) |
| `src/kalshi_trader/risk/manager.py` | Market/portfolio checks, exposure caps, risk budget, persistent safety state |
| `src/kalshi_trader/execution/` | Fee formula, fill simulation, paper broker (main + shadow accounts) |
| `src/kalshi_trader/backtesting/` | Replay (event-driven), historical price-only backtest, metrics, significance |
| `src/kalshi_trader/research/` | Event/time splits, model evaluation vs market, probability calibration fit, sensitivity analysis |
| `src/kalshi_trader/market_data/` | Tennis + generic discovery, order books, recorder, pre-match capture, `polymarket.py` (public Polymarket CLOB books and resolution, read-only) |
| `src/kalshi_trader/api/`, `tennis/`, `models/` | Kalshi clients and schemas, tennis scoring and parsing, Markov model (unchanged design) |
| `src/kalshi_trader/engine.py` | Async loops, task supervision/restart, settlement monitor |
| `src/kalshi_trader/dashboard/` | FastAPI app and static front end (no external CDNs) |

All components run in one asyncio process (`kalshi-trader run`). Each loop survives its own
errors; a supervisor restarts any background task that ends unexpectedly (with backoff), and
repeated strategy/settlement errors auto-pause paper trading. Existing databases are migrated
additively on start-up (new tables and nullable columns only).

Market data and score feeds are treated as **untrusted input**: tickers are validated, prices
must lie in `[0, 1]`, sizes must be non-negative, malformed messages are rejected and counted,
sequence gaps mark books out of sync until a fresh snapshot arrives, and internally inconsistent
score payloads never reach a decision.

## Strategies and operating modes

Each strategy has a `mode` in `config/settings.toml`:

| Mode | Behaviour |
| --- | --- |
| `off` | Not loaded |
| `observe` | Scanned and fully evaluated (size, fees, risk) against the main account but ends as `observed`; trades only its own **shadow ledger** |
| `paper` | Eligible for the **main paper account** through the central allocator (and also trades its shadow ledger) |

| Strategy | What it does | Default | Status of the evidence |
| --- | --- | --- | --- |
| `tennis_model` (A/C) | Buys a tennis contract when the Markov model's **conservative** probability beats the full executable cost by `min_edge` after fees. Works at any configured stage: `early` (first set), `mid`, `late` (a player within 3 games of winning). `prematch` is always *unsupported*: the only pre-match information is the market price itself, which cannot prove the market wrong. Requires a pre-match price prior by default; other categories are reported as unsupported ("no independent probability model"). | `observe` | Picks won as often as the ask implied since Nov 9 (see Results) |
| `cross_market` (B) | Buys baskets whose combined payoff is fixed by **verifiable** settlement rules: tennis pairs (after the first ball), `mutually_exclusive` NO-baskets (pays ≥ N−1), exhaustive bracket YES-baskets (strict coverage check, no integer-outcome assumption), threshold ladders. Requires the mispricing to persist (2 scans, 2 s), includes fees for every leg, budgets legging risk, executes least-liquid leg first and unwinds excess legs into the bid. Never recorded as risk-free. | `paper` | No opportunity observed so far |
| `late_match` (baseline 2) | The original late-match favourite rules, unchanged, for comparison | `paper` | Passed the evidence gate 2026-11-20 (68 trades); price-only favourites lost money historically |
| `price_threshold` (baseline 1) | Buy the favourite when its ask is in a band; no model, not edge-gated | `off` | Lost money historically (see Results) |
| market-implied benchmark (baseline 3) | Market mid used as a probability forecast; every model is scored against it | always on in evaluation | – |
| `poly_cross` | The same binary event listed on Kalshi and Polymarket (`config/pairs.toml`): buys Kalshi YES + the Polymarket side that pays on Kalshi NO, or the reverse, when the two best asks plus **both** venues' taker fees are below $1 by `min_edge`. Kalshi asks come from its bids (YES ask = 1 − NO bid); Polymarket books stream over its public WebSocket (REST fallback). Runs as a two-leg basket through the shared evaluator (guaranteed payout 1, legging risk budgeted); the Polymarket leg settles from Polymarket's own resolution. Only pairs with a hand-verified `resolution_note` trade: the venues can still settle differently (3 of 177 settled Fed/CPI pairs did in a 2024–26 study). | `off` | No forward evidence |
| `market_making` (D) | Hypothetical one-tick-improved quotes on wide markets; simulated maker fills only when the market trades **through** the quote; maker fee always charged; inventory limits; adverse selection measured. **Cannot** be set to `paper`. | `observe` (research) | Insufficient data; fill model is deliberately pessimistic |

Change modes in `config/settings.toml` or from the environment, e.g.
`KT_STRATEGIES__LATE_MATCH__MODE=paper`. Changing a strategy's parameters changes its version
tag (`version+confighash`), which resets its evidence status: results earned under different
rules never count. Operators can also pause/resume a single strategy at runtime (persisted):

**Variants** test changes to `tennis_model` side by side without resetting its evidence.
Each `[strategies.tennis_model_variants.<name>]` table overrides a few `tennis_model`
settings; the copy runs as strategy `tennis_model_<name>`, always in `observe` mode, with its
own shadow ledger (`/api/trades?ledger=tennis_model_<name>`). The shipped config runs
`itf_only` (ITF tours only), `itf_women` (ITF women only), `no_late` (no late-stage
entries), `gap_cap` (`max_model_gap = 0.20`: skip an option when the model's point
probability is more than 20¢ above its ask), `edge_exit`
(`exit_edge = 0.03`: sell once the bid after the taker fee beats the model's point probability
by 3¢, never on a stale or suspect score), and **`comeback`** (the original pre-match favourite
has lost set one and set two is underway in a best-of-three match). The comeback experiment
only backs that original favourite, through its YES contract or the opponent's NO contract,
and uses the same entry checks and sale rule as `edge_exit`. Favourite means a pre-match
chance above 50%; no new strength cutoff, recovery target or exit parameter was fitted or
guessed. It does not assume every price drop is a bargain, predict short-term price rebounds,
or fetch head-to-head history. It appears as **Favourite after a first-set loss** in Basic
and `tennis_model_comeback` in Advanced, with its own shadow ledger and early-exit comparison.

A data-collection batch added on 2026-11-13 is grouped in `config/settings.toml` (see
[Results to date](#results-to-date)):
- **Shrink toward the market** (`shrink50`, `shrink75`, `shrink50_exit`) uses the existing
  calibration blend, with the model taken halfway or three quarters of the way to the mid.
- **Higher bar and tight books** (`edge6`, `tight_spread`).
- **Partitions** that split `tennis_model`'s trades into non-overlapping parts: by price
  (`favourites` / `underdogs`), stage (`early_only` / `mid_only` / `late_only`) and tour
  (`itf_men` / `itf_women` / `pro_tours`).
- **The no-model control** `price_threshold` is also on in observe mode.

With this many variants, the best one will look good by luck. A winner should be confirmed on a
later, separate window before you promote it by copying its settings into
`[strategies.tennis_model]`.

**`poly_cross`** ships `off`. To collect evidence, set `mode = "observe"` in
`[strategies.poly_cross]` (or `KT_STRATEGIES__POLY_CROSS__MODE=observe`): the engine then opens a
public Polymarket WebSocket for the enabled pairs' YES tokens, discovers their Kalshi series,
and trades the strategy's shadow ledger only. Pairs live in `config/pairs.toml`; a pair only
trades with `enabled = true` and a `resolution_note` saying what was checked in both venues'
rules, and changing the set of enabled pairs changes the version tag (evidence restarts). Fee
knobs: `kalshi_fee_rounding` (`cent`, the conservative default for accounts held through an
FCM, or `centicent` for direct members; paper fills always use cents) and `poly_fee_rate`
(Polymarket's `rate × C × p × (1 − p)`; 0.01 for the paired markets on 2026-12-12). Check a
fresh set of pairs with `nix develop -c uv run python scripts/poly_cross_smoke.py out.txt`
(public endpoints only). Limits: replay cannot run it (Polymarket books are not recorded), the
fees are those of the international Polymarket CLOB (Polymarket US is unverified), and real
execution on Polymarket is not possible from this code base.

```bash
uv run kalshi-trader strategies                      # modes, statuses, evidence
uv run kalshi-trader strategies pause tennis_model   # stop main-account entries for one strategy
uv run kalshi-trader strategies resume tennis_model
```

## How opportunities are evaluated, ranked and allocated

Every proposal passes, in order (`core/pipeline.py`):

1. **Strategy filters.** Failures are kept as `filtered` / `unsupported` with the reason.
2. **Market checks** per leg (`risk/manager.py`): exchange and market open, order book younger
   than 10 s, for score strategies a score younger than 30 s **including the source's cache age**
   (HTTP `Age`, or 10 s when unknown), score not frozen for > 300 s, market mid not moved > 10¢
   since the last score change, no score-feed anomaly; spread ≤ 5¢, ≥ 10 contracts at the limit,
   trade-count limits per market/event, not already exposed to the event.
3. **Portfolio checks**: emergency stop, operator pause, max open positions, daily loss, drawdown.
4. **Risk budget**: the maximum *loss* this trade may add = the smallest of per-trade cap
   (2% of equity, so it grows with the account; an optional fixed dollar ceiling,
   `risk.max_position_cost`, is unset in the shipped config), cash, and the remaining headroom of the aggregate (30%), per-event (3%),
   per-strategy (15%) and correlation-group (8%; same tournament or series) caps. Exposure is
   always measured as **maximum possible loss**, not win probability.
5. **Execution evaluator** (`core/evaluator.py`): finds the largest whole-contract order that fits
   the budget (× `risk.unvalidated_size_multiplier` for strategies without validated evidence:
   0.25 in the shipped config, the cautious setting; 1.0 sizes the main account like the
   shadow ledgers), fits fractional Kelly (`risk.kelly_fraction`, 0.10 in the shipped config)
   on the conservative probability at the *actual* average cost, is fillable from displayed depth
   (× 50% liquidity haircut) within the limit price, and still clears `min_edge` **after** the
   walked average price and the exact Kalshi fee for that order size:

   ```
   expected_profit_low = n × q_low − (walked notional + fees)    must be ≥ n × min_edge
   expected_profit     = n × p     − (walked notional + fees)
   max_loss            = notional + fees                          (directional)
   baskets: guaranteed = n × G − Σ legs (notional + fees);  max_loss = max(0, −guaranteed, legging risk)
   ```

   NO contracts use the complementary probability (NO on player A pays when player B wins).
6. **Ranking** (`core/allocator.py`). Objective: maximise total conservative expected profit
   subject to the capital and exposure caps. With one binding capital constraint this is a
   knapsack whose LP relaxation is solved exactly by ordering items by value per unit of
   capital, so candidates are ranked by `expected_profit_low / max_loss`. Uncertainty enters
   through `q_low` (a wider posterior lowers it) and evidence through the size multiplier; no
   arbitrary weighted score is used. Baselines (not edge-gated) rank after edge-gated
   candidates.
7. **Allocation**: in rank order, each candidate is re-checked and re-sized against the account
   *as it is after earlier allocations in the same cycle*, on the current book, immediately
   before simulated execution. Two correlated candidates on one event cannot both take capital.

Each order has a deterministic client order id with a database UNIQUE constraint, plus
trade-count limits and a cooldown, so restarts and repeated signals cannot duplicate positions.
Sizing depends only on current equity, exposure and edge: there is **no** martingale, revenge
trading or loss chasing. Daily-loss and drawdown limits block *new* entries; they are **not** a
loss ceiling, because positions already open can still lose their full cost.

**Fees** follow Kalshi's schedule and rounding: `0.07 × multiplier × C × P × (1 − P)` per
order, rounded up to $0.000001, cash debit rounded up to the cent (so small orders pay more per
contract). Event-level fee overrides are read for generic events. The maker fee
(`0.0175 × …`) is used only by the market-making research simulation.

**Paper execution**: IOC limit orders walk the real displayed book, take whole contracts, can
fill partially, and update cash, orders and trades in one transaction. Each trade stores its
ex-ante expected P&L *at the actual fill*, maximum loss and slippage versus the best ask, so
expected and realised results can be compared. Multi-leg baskets: legs after the first may only
take `paper.basket_later_leg_liquidity_fraction` (50%) of their displayed depth, because real
books move between legs; mismatched legs are unwound into the bid and anything unsellable keeps
its full cost as maximum loss. Settlement uses Kalshi's own `result` / `settlement_value`.

## The tennis probability model

Unchanged in design (`src/kalshi_trader/models/`), now with explicit validation tooling:

- *Markov chain*: exact recursion point → game → tiebreak → set → match for all common formats.
- *Player strength*: `p1 = μ + δ/2`, `p2 = μ − δ/2`; `μ` from tour-level serve priors; `δ`
  anchored on the **pre-match market price** (captured live ≥ 60 s before the first live score,
  or backfilled from public candles that predate it), updated with in-match serve points.
- *Uncertainty*: posterior draws; decisions use the 10th percentile, minimised over all scores
  reachable within `latency_points` (1) further points (latency guard).
- *Retirements*: a small per-game hazard pulls probabilities toward ½.
- *Calibration* (optional, `[strategies.tennis_model.calibration]`): before the strategy trades,
  `logit(p) = slope · logit(p_model) + market_weight · logit(p_market)`, applied to the point
  estimate and the conservative bound alike. `slope` > 1 corrects a model that is too timid;
  `market_weight` > 0 shrinks the estimate toward the live mid, so only larger disagreements
  clear the edge. The shipped values (1, 0) are the raw model. Fit them with
  `research calibrate` (below); never set them by hand. Recorded predictions stay raw, so
  refits always start from the model itself. Changing them changes the strategy's version tag,
  so its evidence starts again.

The independent information versus the live market is the in-play state (score, server, serve
statistics) propagated through the Markov chain; the market enters only through the pre-match
prior. Whether that adds accuracy over the live market is an **open empirical question**; the
model is not described as accurate. `kalshi-trader research model-eval` and
`research sensitivity` measure calibration, Brier score and log loss overall and by stage, tour
and probability band, always against the market-implied benchmark, plus sensitivity to serve
priors, prior width, retirement hazard, latency guard and stale (delayed) scores.

## Installation on NixOS

Requirements: Nix with flakes enabled and Git. Nothing is installed system-wide; the flake
provides Python 3.13, `uv` and SQLite in a development shell.

```bash
cd ~/Projects/kalshi-trader
nix develop              # enter the dev shell (Python 3.13, uv, sqlite)
uv sync                  # create .venv from uv.lock (first time and after dependency changes)
uv run pytest            # optional: run the test suite
uv run kalshi-trader scan --live-only
```

If flakes are not enabled on your system, you do not need to change your NixOS configuration.
Pass the feature flag per command instead:

```bash
nix --extra-experimental-features 'nix-command flakes' develop
```

Notes:

- Run project commands **inside** `nix develop`. The shell sets `LD_LIBRARY_PATH` so that the
  prebuilt NumPy/pandas wheels can find `libstdc++` on NixOS. It also stops `uv` from downloading
  its own Python.
- Nix only sees files tracked by Git. `flake.nix` and `flake.lock` must stay committed or staged
  (`git add flake.nix flake.lock`). The "Git tree is dirty" warning is harmless.
- One-off commands without an interactive shell:
  `nix develop -c uv run kalshi-trader status`.

## Configuration and API credentials

- `config/settings.toml`: every non-secret setting, with comments (risk limits, strategy
  thresholds, model priors, polling intervals, paper bankroll, dashboard port).
- Environment variables override any setting with the `KT_` prefix and `__` for nesting, e.g.
  `KT_RISK__MAX_OPEN_POSITIONS=3` or `KT_PAPER__STARTING_BALANCE=500`.
- `.env` (git-ignored) holds secrets. Copy `.env.example` to start. Secrets placed in the TOML
  file are **rejected** at start-up.

**No credentials are needed** for scanning, REST order books, live scores, paper trading, the
dashboard or backtests. All of that uses Kalshi's public endpoints.

Optional: to use the lower-latency WebSocket order-book feed, Kalshi requires an authenticated
handshake even for public channels.

1. In your Kalshi account's API key settings, create a key. Choose **read-only** access if
   scopes are offered; this application never needs write/trading permission.
2. Save the private key inside the project and restrict it:
   ```bash
   mkdir -p secrets
   mv ~/Downloads/<your-key-file> secrets/kalshi-read-only.key
   chmod 600 secrets/kalshi-read-only.key
   ```
   (`secrets/`, `*.key` and `*.pem` are git-ignored.)
3. Create `.env`:
   ```bash
   cp .env.example .env
   # then edit .env and uncomment/fill:
   # KT_KALSHI__API_KEY_ID=<your key id>
   # KT_KALSHI__PRIVATE_KEY_PATH=secrets/kalshi-read-only.key
   ```
4. Verify, using read-only calls only:
   ```bash
   uv run kalshi-trader check-auth
   ```
   It prints the key's scopes and warns if the key can trade.

Credentials are never logged. A log processor redacts any field that looks like a key,
signature, secret or authorization header.

## Running the application

All commands are run from `~/Projects/kalshi-trader` inside `nix develop`.

```bash
uv run kalshi-trader scan                 # one-shot table of live + upcoming tennis markets
uv run kalshi-trader scan --live-only     # only matches in progress (score, prices, model)
uv run kalshi-trader scan --json          # machine-readable

uv run kalshi-trader run                  # engine: record data + all strategies + dashboard
uv run kalshi-trader run --record-only    # record + evaluate strategies, never simulate any trade
uv run kalshi-trader run --no-dashboard   # engine without the web server

uv run kalshi-trader dashboard            # dashboard only (reads the database)
uv run kalshi-trader status               # account, safety state, strategies, health, row counts
uv run kalshi-trader strategies           # strategy modes, evidence status, version tags
uv run kalshi-trader diagnostics          # why each strategy is (not) trading today, by reason

uv run kalshi-trader backtest replay      # event-driven replay of your recordings (see below)
uv run kalshi-trader research model-eval --source live    # forward model vs market calibration
uv run kalshi-trader research model-eval --source replay  # same, on replayed recordings
uv run kalshi-trader research calibrate                   # fit + held-out check of a probability calibration
uv run kalshi-trader research sensitivity                 # assumption sensitivity (slow: ~12 replays)
```

Stop `run` with `Ctrl+C` (SIGINT) or SIGTERM. Shutdown is graceful: loops stop, the recorder
flushes, equity is snapshotted, and connections are closed.

`scan` output and the dashboard are labelled with their data source. Live prices and scores are
**real**; model probabilities and EV are **estimates**; account figures are **simulated**.

## The dashboard

Start `uv run kalshi-trader run` (or `uv run kalshi-trader dashboard`) and open
**http://127.0.0.1:8787**. It binds to localhost only. Change the port with
`KT_DASHBOARD__PORT=9000`.

The dashboard opens in **Basic** view by default. It shows practice account value, total
gain or loss, available cash, open trades, account history, plain-English strategy summaries
the five latest completed trades and the disk space the bot uses. Strategy summaries use only the current rules' test
results and keep them separate from the main account. Labels explain estimated values and
make clear that a positive practice result alone does not prove profitability.

Use **Basic / Advanced** in the header to switch views; the browser remembers your choice.
Basic's **Pause new trades / Resume new trades** controls the main paper account only;
existing positions and separate experiments continue. Its **More details** buttons open
the relevant Advanced tab. Safety-stop controls and all original detailed tables, charts,
filters, research reports and exports remain in **Advanced**, with the tabs below.

| Tab | Contents |
| --- | --- |
| Overview | Simulated equity, total / realised / unrealised / daily P&L, drawdown, available capital, open positions, active strategies, system health, equity chart, recent activity |
| Opportunities | Scanner of every opportunity evaluated in the last 15 minutes: strategy and mode, market or basket legs, bid/ask, fair value (conservative), size and average fill, fees, expected net profit, expected return on capital, maximum risk, data ages, decision status and rejection reason. Filter by strategy, status and category |
| Strategies | Strategy comparison (main account vs standalone shadow ledgers: P&L, trades, win rate, profit factor, drawdown, capital in use, fees, expected vs realised, evidence status, today's outcome counts) with per-strategy Pause/Resume, and exposure by strategy/event/correlation group against the caps |
| Why no trades? | Today's outcome counts and most common normalised rejection reasons per strategy, plus the last one-second cycle |
| Research | Forward model-vs-market calibration (Brier, log loss, reliability chart, by stage), the probability-calibration fit (candidates scored on held-out matches, whether the model adds anything to the market price, a decision check, and the suggested settings) and the market-making research simulation (hypothetical quote cycles vs simulated fills, adverse selection, P&L) |
| Live tennis markets | One row per player contract: score, server, games to win, bid/ask, spread, depth, market vs model vs robust-low probability, conservative EV, flagged opportunities, data age. Filter by text, tour, live matches, opportunities; sort by EV, match progress, price, liquidity or start time |
| Trading activity | Main-account open positions, cumulative P&L, completed simulated trades with CSV export, and recent decisions that reached the risk/allocation stage |

Raw data for your own analysis (GET, no login, same host restrictions as the dashboard):
`/api/export/predictions.csv` (every settled forward prediction with its outcome),
`/api/export/trades.csv?ledger=tennis_model` and `/api/trades?ledger=tennis_model` (a
strategy's shadow ledger; without `ledger` they return the main account).
| Analytics | Equity curve, P&L over time, drawdown, win rate by entry price vs break-even, outcome distribution, performance by strategy, a "skill or luck?" significance panel, stored backtest runs |
| System health | Recorded-data counts and per-component status (Kalshi REST and WebSocket, score feed, exchange status, engine loops): last update and success, last error, details such as request counts, failures and latency; components that stop updating are marked stale. Storage: disk space used by the database, logs and other data files (as `du` counts it), and free space on that disk (`/api/storage`). Recent warnings and errors |

Every chart has a "Table view" toggle. Light and dark themes are supported. Data kinds are kept
apart everywhere: `live_paper` (main account, simulated fills on real books), `shadow`
(per-strategy ledgers), `replay` (backtests), research simulations, and synthetic test data
(tests only, never displayed as results).

The header has **Pause / Resume / Emergency stop / Clear stop** buttons. They work from this
machine and, if you use Tailscale (below), from devices on your tailnet. Every request must carry
a custom header, and the page is served with a strict Content-Security-Policy.

### Viewing it from your phone or laptop (Tailscale)

The dashboard only listens on `127.0.0.1`, so your LAN and the internet cannot reach it. To open
it from any device on your tailnet, let Tailscale Serve share it over HTTPS. Run this once on
the machine that runs the engine:

```bash
sudo tailscale serve --bg 8787
tailscale serve status    # shows the address, e.g. https://<machine>.<your-tailnet>.ts.net/
```

Open that address on any device signed in to your tailnet.

- This puts the dashboard on HTTPS port 443 of the machine's tailnet name, in front of anything
  else serving there. If that port is taken (Caddy uses it on the T480s), give the dashboard its
  own port with `sudo tailscale serve --bg --https=8787 8787` and open
  `https://<machine>.<your-tailnet>.ts.net:8787/`. On a NixOS server, use the
  [module](#running-on-a-nixos-server-nix-inputs-module) instead.
- `--bg` makes it persistent: it keeps working across reboots and engine restarts.
- The first run may print a link to enable HTTPS certificates for your tailnet. Approve it once
  in the Tailscale admin console.
- To skip `sudo` for Tailscale commands, run `sudo tailscale set --operator=$USER` once.
- To stop sharing: `sudo tailscale serve --https=443 off` (or `--https=8787 off`). Avoid
  `sudo tailscale serve reset` on a server: it removes every share on the machine, including
  those of other services.

Security notes:

- Only devices on your tailnet can reach it, plus anyone you share the machine with in Tailscale.
- **Never** use `tailscale funnel` for this dashboard. Funnel publishes to the public internet, and
  the dashboard has no login. As a safeguard it refuses any request that arrives through Funnel.
- Tailnet devices can also use the control buttons. This is set by `dashboard.control_networks`
  in `config/settings.toml`, which lists Tailscale's address ranges. Set it to `[]` to make the
  buttons work only on the machine itself.

## Starting, pausing and stopping paper trading

Paper trading starts automatically with `uv run kalshi-trader run` (unless `--record-only`).

```bash
uv run kalshi-trader trading pause        # stop opening new simulated positions
uv run kalshi-trader trading resume
uv run kalshi-trader trading stop         # emergency stop (persists across restarts)
uv run kalshi-trader trading clear-stop   # clear the emergency stop, then `resume`
uv run kalshi-trader status

uv run kalshi-trader export --out paper_trades.csv     # export simulated trades
uv run kalshi-trader reset-account --yes               # wipe simulated history, restore bankroll
```

The same controls are on the dashboard. A paused engine keeps recording data, evaluating
strategies (shadow ledgers keep running) and settling existing positions. Individual strategies
are paused with `uv run kalshi-trader strategies pause <name>` or the Strategies tab. The emergency stop is also triggered automatically when the drawdown limit
(`risk.max_drawdown_fraction`, measured from the main account's peak equity) is hit. While the
drawdown is still past the limit, the dashboard's **Clear stop** is refused, because the engine
would re-engage the stop on its next check. **Reset peak** (Advanced) sets the peak to the
current equity, which accepts the loss so far; the limit is then measured from there. Do that
only as a deliberate decision, and record it in [Results to date](#results-to-date). Loss
limits apply to the main account only: shadow ledgers keep trading through a drawdown so the
evidence is not cut off at its low point. Change the bankroll with `KT_PAPER__STARTING_BALANCE` before the first run, or with
`reset-account` afterwards.

## Running continuously (systemd user service)

Optional. Nothing below is done automatically. It writes to `~/.config/systemd/user`, outside
this project, so it is left for you to run. Both options use `scripts/run-service.sh`, which runs
the engine inside the project's Nix shell. For an always-on NixOS server, the
[NixOS module](#running-on-a-nixos-server-nix-inputs-module) is the better fit.

**Plain systemd user unit:**

```bash
mkdir -p ~/.config/systemd/user
cp deploy/systemd/kalshi-trader.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now kalshi-trader
systemctl --user status kalshi-trader
journalctl --user -u kalshi-trader -f
systemctl --user stop kalshi-trader          # graceful (SIGTERM)
systemctl --user disable --now kalshi-trader # uninstall step 1; then delete the unit file
```

To keep it running while you are logged out: `loginctl enable-linger "$USER"`. The declarative
NixOS equivalent is `users.users.<you>.linger = true;`. That is a system configuration change, so
it is your call.

**Home Manager:** import `deploy/home-manager/kalshi-trader.nix` in your Home Manager
configuration and run `home-manager switch`. The file's header has the details. It is not
imported anywhere by default.

## Running on a NixOS server (nix-inputs module)

[twempi/nix-inputs](https://github.com/twempi/nix-inputs) builds this repository as a Nix package
(with uv2nix, from `uv.lock`) and provides a NixOS module, `services.kalshi-trader`. It pins this
repository from GitHub, so a change here reaches the server only after it is pushed (see
[Updating](#updating-the-server) below).

The module runs `kalshi-trader run` as a system service:

- as its own `kalshi-trader` system user, with systemd sandboxing;
- with the database at `/var/lib/kalshi-trader/kalshi_trader.db` and JSON logs in
  `/var/lib/kalshi-trader/logs/`. Console logs go to the journal;
- with the dashboard on `127.0.0.1` only;
- without credentials unless you add them. It then polls public REST data, as it does without `.env`.

Host configuration, set up like the other services on the T480s (a Tailscale Service in front):

```nix
{ inputs, pkgs, ... }: let
  kalshiTraderPort = 8787;
in {
  imports = [ inputs.twempi.nixosModules.kalshi-trader ];

  services.kalshi-trader = {
    enable = true;
    port = kalshiTraderPort;
  };

  systemd.services.tailscale-serve-kalshi-trader = import ./_tailscale-serve-service.nix {
    inherit pkgs;
    name = "kalshi-trader";
    description = "Expose kalshi-trader as a Tailscale Service";
    port = kalshiTraderPort;
  };
}
```

The Tailscale Service also needs a one-time setup in the Tailscale admin console:

1. Define a service named `kalshi-trader` with endpoint `tcp:8787`.
2. Approve the server as its host.
3. Make sure an access rule lets your devices reach it.

The dashboard is then at `https://kalshi-trader.<your-tailnet>.ts.net:8787/`.

| Option | Default | Meaning |
| --- | --- | --- |
| `enable` | `false` | Run the engine and the dashboard |
| `port` | `8787` | Dashboard port on `127.0.0.1` |
| `configFile` | this repository's `config/settings.toml` | Non-secret settings. The module always sets `db_path`, `log_dir` and the dashboard port itself |
| `environmentFile` | `null` | Optional `KT_*` secrets kept out of the Nix store, e.g. `KT_KALSHI__API_KEY_ID` and `KT_KALSHI__PRIVATE_KEY_PATH`. The key path must be absolute and readable by the `kalshi-trader` user. Use a read-only key |

The module also installs a `kalshi-trader` command on the server that works on the service's
database. It re-runs itself through `sudo` as the `kalshi-trader` user, so sudo may ask for
your password:

```bash
kalshi-trader status
kalshi-trader trading pause
kalshi-trader backtest historical --days 30 --cache-dir /var/lib/kalshi-trader/cache
kalshi-trader export --out /var/lib/kalshi-trader/paper_trades.csv
journalctl -u kalshi-trader -f
```

Files it writes belong to `kalshi-trader`, so put output paths under `/var/lib/kalshi-trader`.

To keep the history recorded on another machine, stop the engine there, copy its
`data/kalshi_trader.db` to the server, and install it while the service is stopped:

```bash
sudo systemctl stop kalshi-trader
sudo install -o kalshi-trader -g kalshi-trader -m 640 kalshi_trader.db /var/lib/kalshi-trader/
sudo systemctl start kalshi-trader
```

### Updating the server

1. Commit and push this repository.
2. In nix-inputs: `nix flake update kalshi-trader-src`, then commit and push.
3. In the system flake: `nix flake update twempi`, then rebuild the server.

## Backtesting and research

Nothing here fabricates data: when the data does not exist, the tools say so.

### 1. Historical, price-only (real Kalshi candles)

Kalshi does not publish historical scores, so score-aware strategies cannot be backtested on
history. What can be tested is the price-only favourite baseline: "buy the favourite when its
ask enters a price band during play".

```bash
uv run kalshi-trader backtest historical --days 30 --max-events 400 \
    --cache-dir data/cache/historical
```

Decisions see only closed 1-minute candles, fills use the **next** minute's opening ask, nothing
after market close is fillable, one entry per match, 10 contracts, taker fees, chronological
out-of-sample split. Limitations: no depth data and minute granularity.

### 2. Event-driven replay of your recordings (all strategies)

`kalshi-trader run` (or `run --record-only`) records order books and scores. The replay merges
book snapshots, score snapshots **and market settlements** into one chronological stream and runs
the **same** `TennisTracker` + `TradingCore` used live, with a simulated clock:

- positions settle when their result became known, so cash, equity, open positions, exposure,
  daily-loss and drawdown limits reflect the simulated state at every moment;
- market status comes from the recorded snapshots and nothing trades after close;
- a recorded book/score counts as continuously confirmed until its next record only if the gap
  is within the recorder heartbeat, otherwise it ages exactly like stale live data;
- pre-match priors are captured from replayed books before the first live score; stored priors
  are used only if observed before it (no in-play leakage);
- events (not observations) are split chronologically into train / validation / test with an
  embargo, so one match never appears in two groups.

```bash
uv run kalshi-trader backtest replay                       # train / validation / test
uv run kalshi-trader backtest replay --no-test             # keep the test split untouched
uv run kalshi-trader backtest replay --grid                # choose params on VALIDATION only
uv run kalshi-trader backtest replay --embargo-hours 0 --market-making
```

The report shows the main account, every shadow ledger, model evaluation vs market, the
diagnostics and the split sizes. Every run is stored with its full configuration, market
universe, input fingerprint, code version and trade ledger (`backtest_runs`), and the report
warns how many times the test split has already been evaluated on the same data, so repeated
peeking is visible. Results need recorded matches that have since **settled**; weeks of
recordings are required for meaningful sample sizes.

### 3. Model evaluation and sensitivity

```bash
uv run kalshi-trader research model-eval --source live     # forward predictions (model_predictions table)
uv run kalshi-trader research model-eval --source replay
uv run kalshi-trader research sensitivity
```

Statistics use one market per match (the two complementary markets are not double-counted),
weigh every observation the same, and are reported next to the market-implied benchmark, with
a CI of the paired Brier difference that resamples whole matches. Fewer than 30 settled events
are flagged as insufficient.

Until 2026-11-04 every match had a total weight of 1 instead (weight 1/n for a match with n
observations). That is biased because n depends on how the match ends: matches the favourite
wins quickly have few observations, so each of them counts more. In a simulation of 40,000
matches with exact Markov probabilities (a perfectly calibrated forecaster), the old
weighting showed underdogs at 10–40% winning 2–3 points less often than predicted and
favourites at 60–90% 2–3 points more often. Equal observation weights showed no bias (within
±0.5 points). Calibration tables from before that date overstate how timid the model is.

### 4. Probability calibration

```bash
uv run kalshi-trader research calibrate                    # forward predictions recorded live
uv run kalshi-trader research calibrate --test-fraction 0.3 --embargo-hours 1
```

The same report is on the dashboard's Research tab (`/api/research/calibration`, recomputed
at most every 10 minutes), so it can be read on the server without `sudo`. It uses the
observations the strategy could trade on: its stages and tours, the pre-match prior, spread
≤ `max_spread`, and a mid inside the buyable band. It fits three logistic recalibrations on the
earlier 70% of matches and scores them on the later 30%:

- `model_slope`: `logit(p) = slope · logit(p_model)`;
- `market_anchored`: `slope · logit(p_model) + market_weight · logit(p_market)`;
- `market_slope`: a recalibrated market. This is the benchmark, not a candidate: it never
  disagrees with the market.

"Model adds information" compares `market_anchored` with `market_slope` on the held-out
matches. If the CI does not exclude zero, the model has shown nothing the price did not
already contain. The decision check buys one contract at the first observation per held-out
match that clears the entry rule (conservative probability − ask − taker fee ≥ `min_edge`, ask
inside the price band) and holds it to settlement, for the raw model and each candidate.
A candidate is recommended only if it beats the raw model on held-out log loss with a CI that
excludes zero. Its parameters are then refitted on all matches and printed as a
`[strategies.tennis_model.calibration]` block to paste into `config/settings.toml`.

### 5. Fill delay

`/api/research/fill-delay?ledger=<main|strategy>` re-prices every settled paper trade of a
ledger on the recorded order book 0, 1, 2 and 5 seconds after the trade (same contracts, limit
price, liquidity haircut and fees). A real order arrives a moment after the decision; if the
ask has moved past the limit by then, the trade is missed. Delay 0 should reproduce the
recorded P&L and checks the reconstruction. `pnl_retained` is the share of the paper profit
that survives the delay; `missed_trades_actual_pnl` shows whether the trades that vanish
were the winners.

### 6. Early selling vs holding

The Research tab's **Early selling vs holding to settlement** table
(`/api/research/early-exits`) evaluates every configured tennis variant with an `exit_edge`.
It uses only that strategy's current version and its standalone shadow ledger. For each
purchase, compare the actual simulated P&L (including entry and sale fees, partial exits
and any remaining settlement payout) with holding the exact same contracts to settlement.
Positive difference means the exit decisions earned more on those purchases.

Both totals wait for a final market outcome and a completed trade. A position sold early
is still shown as pending until the market settles; open positions are also pending, so
unfinished trades cannot inflate either total. The engine continues fetching final outcomes
for fully sold positions after restarts, without paying those positions again. Confidence
intervals resample whole matches. This isolates exit decisions, not the effect of reusing
released capital, and does not validate execution delays or prove profitability. It never
promotes a strategy or changes its evidence status automatically.

## Strategy evaluation and selection

Each strategy's status (`kalshi-trader strategies`, Strategies tab):

| Status | Meaning |
| --- | --- |
| `experimental` | New, or its rules changed (version or config hash); no evidence |
| `collecting_data` | Observe mode, accumulating forward shadow-ledger results |
| `ready_for_paper` | Forward evidence meets every requirement; an operator *may* set `mode = "paper"` (never automatic). `mode` is not part of the version tag, so the evidence carries over |
| `paper_trading` | `mode = "paper"`; sized at `risk.unvalidated_size_multiplier` (0.25 in the shipped config, the cautious setting) until validated |
| `paused` | Paused by an operator (persists) |
| `rejected` | Forward evidence significantly negative; main-account entries blocked until the rules change |

Evidence = settled trades in the strategy's shadow ledger under its current version tag
(genuinely out-of-sample: nothing was tuned on them). Requirements (`[evidence]`): ≥ 50 trades
across ≥ 30 independent events, calibration-null p ≤ 0.05, cluster-bootstrap CI of mean P&L
above zero, drawdown ≤ 20%. Backtests never change a status, so a strategy cannot be enabled
because it looked good in historical optimisation. Metrics reported per strategy: net P&L,
return on capital, EV per trade, average winner/loser, win rate, profit factor, max drawdown,
capital utilisation, fees, slippage, trade count, expected vs realised P&L, significance.

## Understanding the performance statistics

| Metric | Meaning |
| --- | --- |
| Total P&L | Realised simulated profit after fees |
| Return on bankroll | Total P&L ÷ starting balance |
| ROI on capital | Total P&L ÷ total cost of all entries |
| Win rate | Share of trades that settled in the money. **High by construction** for favourites; meaningless on its own |
| Average win / loss | Mean P&L of winners / losers. Buying at 93¢ wins about 7¢ and loses about 93¢ per contract |
| Profit factor | Gross wins ÷ gross losses. Above 1 means profitable |
| EV per trade | Mean realised P&L per trade |
| Max drawdown | Largest peak-to-trough fall in equity ($ and %) |
| Bankroll utilisation | Average and peak share of equity at risk |
| Win rate by entry price | Empirical win rate per price bucket vs the average entry price (the break-even line before fees). A real edge shows bars consistently **above** the ticks |

**Is it skill or luck?** Every report includes a significance check against the null hypothesis
that each contract wins with probability equal to its entry price (the market is calibrated):

- a Monte Carlo p-value: how often a calibrated market would produce at least the observed P&L
  (near 0 suggests an edge, near 1 means worse than fair prices);
- a bootstrap confidence interval for mean P&L per trade, resampling whole matches;
- a Wilson interval for the win rate vs the average price paid.

Reports turn these into a plain-language verdict, e.g. "consistent with fair prices", "loses money
after fees", or "significantly worse than fair prices".

Favourite-buying needs **large** samples. At a 93.5¢ break-even, distinguishing a true win rate of
95% from 93.5% at about two standard errors takes roughly 850 independent trades. Treat fewer than
a few hundred trades as anecdotal, whatever the P&L says. When several configurations are compared,
the best in-sample result is optimistic; only the out-of-sample numbers count.

## Running the tests

```bash
nix develop
uv run pytest               # full suite (no network access needed)
uv run pytest -k risk       # a subset
uv run pytest -m live       # opt-in smoke tests against the real Kalshi API (network, read-only)
uv run ruff check src tests && uv run ruff format --check src tests
```

Highlights of what is verified (all with synthetic data unless noted): execution-aware EV
with hand-checked numbers against an independent fee implementation (multi-level walks, per-order
fee rounding, edges that vanish after fees), risk budgets under aggregate/event/strategy/
correlated caps, allocation of correlated same-event opportunities, ranking under a binding
position limit, observe vs paper modes, restart duplicate prevention, basket legging failures
and unwinds, cross-market relationship verification (bracket gaps, MECNET, ladders, tennis
pairs + persistence), market-making trade-through fills, score regression/staleness guards,
event splits, observation-weighted calibration (exact on a calibrated forecaster), the
probability-calibration map, fit and report, schema migration, and a replay where chronological
settlement recycles capital that end-of-replay settlement would have blocked.

The suite also covers API parsing (with **real captured Kalshi responses** in `tests/fixtures/`),
ticker validation, request signing, retries and rate limiting, WebSocket sequence gaps and
reconnects (against a local fake server), the tennis state machine and format inference, the Markov
model (including a martingale consistency check), EV and fees, sizing, fill simulation, settlement,
every risk limit, persistence, duplicate prevention, the engine cycle, dashboard endpoints and
controls, and look-ahead protection in both backtests. Test data other than the captured fixtures
is synthetic and is never shown as trading results.

## Logs and data files

| Path | Contents |
| --- | --- |
| `data/kalshi_trader.db` | SQLite database (WAL; order-book snapshots kept `market_data.snapshot_retention_days`, 14 in the shipped config): markets, events, snapshots, opportunities and rejection reasons, daily diagnostics, model predictions, simulated orders and trades (main + shadow accounts), equity, strategy state and history, safety state, health, market-making research fills, backtest runs (with config, universe and ledger) |
| `data/logs/kalshi-trader.jsonl` | Structured JSON logs from `kalshi-trader run`, rotated at 20 MB × 10 files (one-shot commands such as `scan` and `backtest` log to the console only) |
| `data/cache/` | Optional backtest download cache |

```bash
tail -f data/logs/kalshi-trader.jsonl                         # follow the log
grep '"level": "warning"' data/logs/kalshi-trader.jsonl | tail  # recent warnings
journalctl --user -u kalshi-trader -f                         # when run as a service
nix develop -c sqlite3 data/kalshi_trader.db '.tables'        # inspect the database
```

The console shows human-readable logs. Recent warnings and system events also appear on the
dashboard's System health tab. Everything under `data/` is git-ignored. Under the NixOS module
the database and log files are in `/var/lib/kalshi-trader/` instead, and
`journalctl -u kalshi-trader` shows the console log.

## Data sources: free vs paid

**Used (free):**

- **Kalshi Trade API v2.** Markets, events, order books, trades, candlesticks, historical data
  (public REST); real-time order books over WebSocket (requires a free API key).
- **Kalshi Live Data API** (`/milestones`, `/live_data`). Free point-level tennis scores (sets,
  games, points, server, status, retirements) for the matches Kalshi lists. These are the scores
  Kalshi's own site displays. Responses are CDN-cached (about 10 s) and may lag television.

**Paid services (not integrated, documented for evaluation only):** lower-latency, independent
point-by-point feeds would make the latency guard less necessary and allow cross-checking scores.
Candidates found during research:

- Sportradar Tennis API: enterprise licensing; contact sales.
- Goalserve tennis feed: listed at roughly US$150/month at the time of research.
- API-Tennis (api-tennis.com): paid tiers.

The provider interface (`src/kalshi_trader/tennis/providers/base.py`) is designed for adding one.
None is required. Scraping sites in breach of their terms is deliberately not done.

**Not used, possibly useful:** Jeff Sackmann's ATP/WTA point and match datasets (free, CC BY-NC-SA
4.0, non-commercial) could provide player-specific serve priors in future.

## Known limitations and missing data

- **Not enough settled, recorded data.** As of 2026-11-02 the database holds about 9 hours of
  recordings with 6 settled markets (3 settled matches with model predictions). No statistical
  claim about any strategy or about the model is possible yet. Run the engine for weeks.
- **Score latency remains the central risk** for the tennis model. The CDN age, frozen-score,
  regression and market-moved guards reduce it; they cannot remove it. Kalshi's live data has no
  source timestamp, so the true source age is unknowable (the HTTP `Age` header is a lower bound).
- **No independent probability models outside tennis.** Other categories are marked
  `unsupported` rather than guessed. Pre-match tennis is unsupported for the same reason.
- **Cross-market residual risks**: voided markets or fair-price settlements can pay other than
  0/1; legging is stressed but simulated on one book snapshot per leg; generic bracket and
  ladder relationships have only been unit-tested (no series configured by default).
- **Market making cannot be simulated credibly** from public books: queue position and trades at
  our price are unobservable, so fills are only counted when the market trades through the quote
  (pessimistic, adverse-selection-heavy). It stays research-only.
- **Paper fills are not validated against real fills** (no real orders exist). They take
  displayed liquidity with a 50% haircut and ignore hidden liquidity and other traders.
- **Replay fidelity**: market metadata (fee multiplier, tick size) is the latest recorded value;
  recorded depth is limited to the configured top levels; periods when the engine was off are
  missing.
- **Fees**: Kalshi's published taker formula with API multipliers and event overrides; `flat`
  fee-type series are not modelled specially. Check the current schedule before trusting small edges.
- **WebSocket** implemented and tested against a fake server only (no API key available).
- **Single machine**, SQLite, one process.

## Results to date

**BTC settlement-average replay 2026-12-21 (research only, not validated):** `KXBTC15M`,
472 markets opened Dec 17–21 UTC. Average Coinbase and Kraken BTC/USD last trades sampled
each second for the first half of the final minute, then project the last prices flat for
the remaining 30 seconds. This proxies CF Benchmarks' BRTI, not an exact reconstruction.
Use empirical dollar errors against Kalshi's final values (one extra observation per side
to avoid certainty). Calibrate Dec 17 → test Dec 18–19, separately Dec 20 → test Dec 21.
184 calibration and 280 test markets; eight skipped for missing Coinbase data. Both the
model and the last pre-decision Kalshi trade predicted 276/280 directions correctly.

Choose the side with the largest positive edge after rounded taker fees at its last taker
price in the preceding 3 seconds. Proxy a 10-contract entry by the first same-side trade
of at least that size after the delay and before 5 seconds, only if still favourable.
Hold to settlement. These are alternative simulations, not additive or verified fills.

| Delay | Fills | Wins | Fees | Net P&L | Calibration-null p |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 0 s | 276 | 16 | $4.52 | +$27.63 | 0.061 |
| 1 s | 271 | 13 | $4.18 | +$15.57 | 0.176 |
| 2 s | 265 | 11 | $4.01 | +$23.65 | 0.075 |

At 2 s, daily net +$16.08 / −$5.55 / +$13.12. Market-bootstrap 95% CI per 10-contract
trade −$0.031 to +$0.230. Smoothing put a roughly 1% floor on longshots: 213 entries at
0.1¢ all lost. Only three test days; historical prints cannot establish executable depth.
Keep outside the bot. Replay each downloaded `btc15-dec17-19-2026.json.gz` and
`btc15-dec20-21-2026.json.gz` separately with
`nix develop -c uv run python -m kalshi_trader.research.btc_settlement <file>`.
Append `--observe` before the final minute to stream both venues and check the current
market's displayed asks once. This prints a signal only, without writing to any ledger.

**15-minute crypto retest 2026-12-21 (offline, no settings changed):** 9,960 settled Kalshi
markets opened Dec 1–21 UTC (1,992 each BTC, ETH, SOL, XRP, DOGE). Buy 10 contracts at the
one-minute candle's closing ask, hold to settlement, 7% quadratic taker fee, debit rounded
up to cents. Skip ties and missing or invalid two-sided quotes. Across 50 rules (coin ×
favourite/underdog × 14/10/5/2/1 minutes left), the Dec 1–14 winner, DOGE underdogs with
14 minutes left, went from +2.48¢ to −4.26¢ per contract on Dec 15–21. Only two rules
were positive in both periods; both lost with one tick worse execution (full sample).

| Underdog entry | Trades | Dec 1–14 | Dec 15–21 | Full sample, 95% day bootstrap CI | One tick worse |
| --- | ---: | ---: | ---: | ---: | ---: |
| SOL, 2 min left | 1,734 | +0.32¢ | +0.34¢ | +0.32¢ [−0.99, +1.60] | −0.11¢ |
| ETH, 1 min left | 977 | +0.32¢ | +0.24¢ | +0.30¢ [−0.99, +1.56] | −0.04¢ |

These are retrospective picks, not validated signals. Candle quotes give no fill depth or
latency guarantee. No strategy added.

**Forward paper trading on the server (trades settled 2026-11-02 10:23 → 2026-11-04 03:15 UTC, ~41 h):**

| Ledger | Trades | P&L | Notes |
| --- | ---: | ---: | --- |
| `tennis_model`, main account (× 0.25 size) | 57 | +$12.32 | ~$1.90 per trade; 25 wins where the market mid implied 19.1 |
| `tennis_model`, shadow ledger (full size) | 57 | +$75.11 | 16% return on capital deployed; calibration-null p = 0.14 (not significant) |
| `cross_market`, main | 2 baskets | +$0.02 | two tennis-pair baskets, +1¢ each after fees |
| `late_match`, shadow | 5 | −$10.81 | 4 small wins and one −$19.24 loss (average entry 89¢) |
| `poly_cross`, shadow | – | – | added 2026-12-12; not forward-tested yet |

- Contracts bought under 20¢ (21 of the 57) lost 18% of their cost; trades at 20¢ or more made
  money. This is why `tennis_model.min_price` is now 0.20. The calibration table then also
  showed the model overrating 10–30% underdogs by 3–5 points, but that table weighted every
  match equally. That weighting alone makes a calibrated forecaster look about 3 points too
  timid (see [Model evaluation](#3-model-evaluation-and-sensitivity)), and the market's own
  table showed a similar gap. Only part of it is the model.
- Model vs market over 557 settled matches (forward predictions, the old match weighting):
  Brier 0.1201 (model) vs 0.1179 (market mid). Paired difference +0.0022, 95% CI [+0.0001,
  +0.0043], so the market is still slightly more accurate on average. By 2026-11-04 (894
  matches) it was 0.1175 vs 0.1153, CI [+0.0005, +0.0039].
- Fees plus half the spread cost 1.85¢ per contract on these trades, 8% of the average price.
  At about 33 trades a day that hurdle dominates: with no real edge, shadow-size trading loses
  about $14 a day on $1,000.

The main account's size multiplier is now 1.0 (it was 0.25), so the main account trades at
shadow-ledger size: about $8 per trade on $1,000, at most 2% of equity.

**Update 2026-11-06 (127 main-account trades since 2026-11-02):** main account $1,000 → $1,089
(+8.9%, max drawdown 0.7%). `tennis_model` shadow ledger: 120 trades, +$221, max drawdown 3.9%.
The current rules (`1+6b183f35`) have 30 of the 50 trades needed and are still unvalidated
(calibration-null p = 0.09; bootstrap CI of mean P&L includes zero).

- **The edge is in ITF matches.** Of the 92 shadow trades at 20¢ or more, 83 were ITF (+$234);
  the 9 Challenger/ATP/WTA trades lost $31. Those trades won 56 times, where the market mid implied
  43 and the model 60, so the model looks informative but overstates its edge. Per contract it
  predicted 17.3¢, and 10.3¢ was realised. Fees plus the ask's premium over the mid cost about
  2.1¢ per contract.
- **Calibration fit** (`/api/research/calibration`, 128k observations over 1,239 matches): no
  recalibration is recommended. The model improves on the market mid's log loss by 0.004, with a
  CI [−0.009, +0.001] that includes zero. By stage it beats the mid early (−0.005) and mid-match
  (−0.008) but hardly late (−0.001), and the 15 late-stage trades broke even.
- **Sizing.** Every trade under the current rules was sized by Kelly; the 2% per-trade cap never
  bound. Trades with a bigger estimated edge did *not* earn more: in terciles of the Kelly
  fraction, wins exceeded the market's expectation by +5.7, +3.5 and +3.5, and the least
  confident third had the best return. `risk.kelly_fraction` therefore went from 0.10 to 0.20,
  scaling all bets evenly, and the fixed $25 per-trade ceiling was removed so the cap stays
  2% of equity as the account grows. Replaying the 120 shadow trades at 0.20 gives +$397 instead
  of +$221 with a 9.3% drawdown instead of 3.9%; with no edge, fees would cost about $17 a day
  instead of $9. 0.25 reached an 11.7% drawdown, too close to the 15% emergency stop. Go back to
  0.10 if drawdown nears 10%.
- **Open questions being tested:** whether the paper fills survive a real order's delay
  ([Fill delay](#5-fill-delay)), and three observe-only variants (`itf_only`, `no_late`,
  `edge_exit`, see [Strategies](#strategies-and-operating-modes)). Compare them after about
  300 trades.

**Review 2026-11-07 (live dashboard snapshot around 2026-11-08 04:50 UTC):** main paper
equity was $1,191.59 on a $1,000 start, including two open positions marked to bid;
136 completed trade rows had realised $192.96 after fees. These totals mix earlier rules
and sizes. No strategy was validated, and no trading settings were changed in this review.

- **Current tennis evidence:** `1+6b183f35` had 37 settled shadow trades across 37 events,
  +$183.59 after fees, versus +$42.63 of ex-ante model-expected P&L. Its statistical checks
  passed at this snapshot, but it still lacked the configured minimum of 50 trades. The
  realised excess over the forecast is not an estimate of repeatable profit. Freeze the
  rules and collect fresh evidence across more days and tournaments before increasing size;
  the minimum trade count alone does not establish realistic execution or persistence.
- **Execution data is the first priority:** live health reported WebSocket disabled because
  no API credentials were configured, REST polling active, and 18 rate-limit responses since
  process start. Configure a read-only key for the existing WebSocket feed and verify its
  live recovery behaviour. Book streaming cannot fix latency in the separate score feed.
  The fill-delay report reconstructed all 126 eligible main-account directional trades at
  delay zero exactly (+$192.30); at five seconds it returned +$184.83 (96.1%), with 118 full
  fills, two partial fills and six misses. This is a fixed-size reconstruction over mixed
  rules, not a portfolio replay. It uses the last recorded book at or before each target
  time without an age bound; REST polling and recording only changed books leave intervals
  unobserved. Record observation coverage and measure quote survival and post-signal price
  moves before treating this as evidence of executable profit.
- **Variants remain inconclusive:** `itf_only` and `no_late` each had six settled shadow
  trades and identical +$88.19 results; `edge_exit` had eight and +$102.52. Compare paired
  event results over a common evaluation window, including open-position values and exit
  costs. Earlier closure or overlapping trades must not be mistaken for an independent win.
- **Calibration still recommends no change:** 147,933 eligible observations over 1,404
  events, with 388 held-out events. Raw-model versus market-mid log-loss difference was
  -0.00013 (95% CI [-0.00844, +0.00818]); the best recalibration's improvement over the raw
  model also included zero. Player/surface serve-and-return priors and independent reference
  prices are research hypotheses to test on future data, not supported replacements yet.
- **Expand only after measuring the edge:** generic cross-market discovery remained empty;
  cross-market main-account P&L was +$0.66 overall. Additional verified settlement groups
  could be tested in observe mode, with all leg fees, liquidity and failed-leg costs.
  Larger Kelly fractions, looser entry filters and faster turnover have no new supporting
  evidence here. Any eventual scaling should pass liquidity-capacity checks and drawdown
  stress tests that preserve clustering by day/tournament, including ongoing data costs.

**Review 2026-11-08 (live-readiness check, about 19:00 UTC; no settings changed):** not ready
for real money. Main paper equity $1,314 on $1,000. `tennis_model` (`1+6b183f35`) now passes
the evidence gate: 60 settled shadow trades, +$321 after fees, 41 wins where the ask implied
30.2 (p ≈ 0.002), tournament-clustered 95% CI of total P&L +$100 to +$572, max drawdown 3.3%.

- **Too short and not steady:** the 60 trades span 3.9 days. Nov 7–8 made $264 of the $321
  (82%), partly because Kelly 0.20 took the average stake from about $9 to about $20. Without
  the best 10 trades the total is +$54.
- **One niche:** 56 of the 60 trades were ITF (+$323); all other tours −$2. Over all 150 shadow
  trades, non-ITF lost $46 on 13.
- **Fill delay, split by book quality:** the 133 trades before the WebSocket connected (Nov 8
  05:16 UTC) relied on 3-second REST polling and mostly saw an unchanged book, so their 97.6%
  retention at 5 s flatters the result. The 17 WebSocket-era trades kept 95.4% at 2 s and 85.7%
  at 5 s, with 3 of 17 missed. Still profitable, but a very small sample.
- **Model versus market is unstable:** raw-model minus mid log loss was −0.007 (CI [−0.016,
  +0.001]), against −0.0001 in the previous day's review. The held-out decision check was
  +20¢ per contract (CI 6–33¢) on only 26 entries.
- **Execution is unmeasured:** there is no order path (the client is GET-only) and paper fills
  have never been compared with real ones (audit finding 7).

**Review 2026-11-11 (dashboard API about 18:10 UTC):** the main account
hit the 15% emergency stop (peak $1,479 marked, now $1,248, all positions closed). Since the
realised peak on Nov 10 10:34 UTC, 58 trades lost $198 at about $18 a trade. `tennis_model`
(`1+6b183f35`) is unvalidated again: 154 shadow trades, +$252, calibration-null p = 0.098,
verdict "consistent with random variation around fair market prices".

- **The Nov 8 result did not hold out of sample.** The 94 main-account trades opened after
  that review won 43 times. The ask implied 41.3 and the model 58.8. They lost $66 after fees,
  against +$286 on the 60 trades before. Over all 154 trades the model expected
  $1,020 (point estimate) and $220 was realised. It overstates its edge several times over,
  so Kelly 0.20 on its probabilities oversizes.
- **Bigger disagreements do not win more.** Shadow trades with model minus ask of 15–20¢ won
  36 where the ask implied 27.1 (+$262). At 20–30¢ they won 15 where it implied 15.4 (−$122).
  Large gaps with a liquid market look like model error, not mispricing.
- **Held-out calibration (717 test events)** now has the raw model worse than the mid (log
  loss +0.0022, CI [−0.005, +0.010]): "no evidence the model adds information". Decision
  check −0.8¢ per contract on 52 entries. No recalibration recommended.
- **Slices (subgroups, so multiple comparisons):** ITF men flipped from +$132 to −$125.
  ITF women were positive in both periods (+$156, +$87; 55 trades). NO-side entries lost in
  both (−$74 on 23). ATP Challenger −$47 on 8. Late stage −$89 on 19 after Nov 8.
- **Variants after Nov 8:** `edge_exit` +$105 on 96 (the best). Over all its trades it made
  $162 more than holding the same buys (per-trade CI −$0.38 to +$3.09); 19 exits avoided
  $358 of losses and 23 gave up $196 of wins. `itf_only` −$33, `no_late` −$7, `comeback`
  −$55 on 16. `late_match` +$46 on 35 (p = 0.10) contradicts the 30-day favourite backtest.
  `cross_market` made 12 trades in 10 days (+$1.24).
- **Changes made after this review:** `risk.kelly_fraction` 0.20 → 0.10 (the rule above was to
  go back at a 10% drawdown) and `risk.unvalidated_size_multiplier` 1.0 → 0.25. Neither is
  part of a strategy's version tag, so no evidence was reset. Two new observe-only variants:
  `itf_women` and `gap_cap` (`max_model_gap = 0.20`, a new optional setting that is excluded
  from the hash when unset). Both ideas were picked from the data above, so only their
  forward results count. All existing version tags were checked unchanged. The emergency stop
  was left on.

**Player-rating test 2026-11-11 (offline; no code or settings changed):** does a player's
record add anything to the pre-match price? Elo ratings were built from Kalshi's own results
(65,247 settled matches; players keyed by `custom_strike.tennis_competitor`; ATP/WTA from
June 2025, Challengers from January 2026, ITF from April 2026), using FiveThirtyEight's
published K = 250/(n+5)^0.4, not tuned. Ratings were taken as of each match's milestone
start, using only results whose market had already closed. Pre-match price: the last
1-minute candle ending ≥ 10 min before the start with spread ≤ 10¢, as in
`market_data/prematch.py`.

- **Elo alone works but is weak:** 64% of winners right, log loss 0.628. The pre-match mid
  scores 0.533.
- **Elo adds nothing to the price.** 13,827 matches since Sep 1 had a usable quote. Fit
  before Oct 16 (7,242), tested after (6,585). Blend weight on Elo 0.02 ± 0.05.
  Held-out log loss: blend minus recalibrated price +0.00005 (day-clustered CI −0.00008 to
  +0.00021). No tour or experience bucket improved. The betting rule (3¢ after fees) found
  no bets.
- **Big disagreements favour the market.** Of 10,954 matches where both players had ≥ 5
  prior matches, 879 had Elo ≥ 30 points above the price for one player: price 24.3¢,
  Elo 60%, won 24.3%. Backing Elo's side lost 1–5¢ per contract in every gap bucket.
- **Limitations:** results only cover matches Kalshi listed, there is no surface split, and
  18–23% of ITF matches had no quote within 10¢ (the bot cannot use those either). A better
  rating (surface, margin of victory) could still add something, but this test gives no
  reason to build it.

**Drawdown review and peak reset 2026-11-13 (dashboard API):** the main account had been on
the emergency stop since 2026-11-11 (last entry 19:26 UTC). Equity $1,248.20 against a peak of
$1,478.97 marked ($1,453.61 realised, Nov 10 10:34 UTC): a 15.6% drawdown against the 15%
limit, with no open positions. Clearing the stop from the dashboard could not work. The engine
re-engaged it within a minute every time (eight tries, Nov 12 17:16 to Nov 13 11:04 UTC),
because the drawdown was still past the limit. **Operator decision:** reset the main account's peak to its current equity ($1,248.20)
and clear the stop, keeping the reduced sizing from 11-11. This accepts the $231 drop as the
new baseline. It is a risk decision, not evidence that the strategy works.

- **Where the money went.** The 57 trades after the realised peak lost $205.41 at about $18 a
  stake (Kelly 0.20, size multiplier 1.0). They won 22 times where the ask implied 25.2 and the
  model 36.2. ITF men −$157 on 30; ATP/WTA Challenger −$79 on 5; ITF women +$31 on 22. Entries
  at 20–30¢ −$157 on 15 (2 wins, ask implied 3.7). Early stage −$166 on 27. At the current
  sizing (Kelly 0.10, multiplier 0.25, about ⅛ of the stake) the same trades would have lost
  about $26.
- **The edge faded around Nov 9; the model's overconfidence did not.** All 253 main-account
  trades: +$248, 128 wins where the ask implied 105.5 and the model 147.1. By opening date
  (the split was picked after seeing daily results, and trades cluster by tournament and
  day, so these z-scores are descriptive only):
  Nov 2–8, 160 trades, +$327, 86 wins vs ask 64.9 (z +4.1) and model 89.1.
  Nov 9–11, 93 trades, −$79 after $60 of fees, 42 wins vs ask 40.7 (z +0.3) and model 58.0
  (z −3.7). In the second period the picks won only as often as the price implied, so fees
  made it a loss. Meanwhile the model still predicted 17 extra wins and $766 of point-estimate
  expected P&L.
- **Forward shadow data since the 11-11 deploy (about 36 h, 21 events):** `edge_exit` −$20.65
  on 21; `itf_only` −$28.98 on 19; `no_late` +$25.99 on 17; `itf_women` +$27.70 on 9 (5 wins vs
  ask 3.1); `gap_cap` −$15.68 on 19 (9 wins vs ask 10.1); `comeback` −$11.66 on 2; `late_match`
  +$9.92 on 5. In every tennis variant except `itf_women`, realised wins fell 1.5–3 sd short of
  the model's expectation. Far too few trades to rank variants, but consistent with the market
  price being right since Nov 9.
- **Bug found: shadow ledgers froze on drawdown.** Shadow ledgers skipped the pause and stop
  flags but still applied the daily-loss and drawdown limits. The `tennis_model` shadow ledger
  passed 15% below its own marked peak and stopped at the same moment as main (last entry
  Nov 11 19:26 UTC), while `edge_exit`, with identical entries, opened 21 more. Nothing can
  clear a shadow ledger's halt. The main strategy's evidence had therefore stopped at its low
  point, and the evidence gate's own 20% drawdown failure (`evidence.max_drawdown_fraction`)
  could never be reached. **Fixed:** loss limits now apply to the main account only. No
  version tag changes; the `tennis_model` shadow ledger resumes under `1+6b183f35` after
  deploy.
- **Dashboard:** Clear stop is now refused, with the reason, while the drawdown is past the
  limit. A Reset peak action was added (see
  [Starting, pausing and stopping](#starting-pausing-and-stopping-paper-trading)), so a
  future reset needs no sudo.
- **No strategy or sizing setting changed.** With no edge, the Nov 9–11 loss rate at the
  current size is about −$0.11 a trade, roughly −$3 a day at 33 trades a day. A fresh 15%
  drawdown ($187) would take about two months at that rate, so a losing streak, not fee drag,
  is the realistic way to hit the stop again. If it trips again, stop rather than reset.
- **What would change the picture:** the model is overconfident specifically on the trades it
  selects. Picking the largest model-versus-market gaps also picks the model's largest errors
  (winner's curse), which the all-observation calibration fit cannot see. A candidate is an
  observe-only variant that shrinks the model toward the mid (p = mid + k·(model − mid)), with
  k fitted on held-out *entered* trades, not on all observations. It was not built: about 100
  post-Nov-9 trades are too few to fit k.

**Observe-only variant batch 2026-11-13 (data collection; nothing promoted):** after the
drawdown review above, 12 `tennis_model` variants were added and the `price_threshold` control
was switched from off to observe. The goal is broad forward data on where, if anywhere, the
edge survives, not a bet on any single idea. All 9 existing version tags were checked
unchanged, so no evidence was reset. The values are fixed test points, not fitted:
`shrink50` and `shrink75` use calibration (slope, market_weight) = (0.5, 0.5) and
(0.25, 0.75), targeting the model's overconfidence on the trades it picks. `edge6` uses
min_edge 0.06, `tight_spread` max_spread 0.02, and `underdogs` / `favourites` split at 49¢ /
50¢ (bounds are inclusive). The stage and tour partitions repeat the slices that looked good
or bad in the review, but now as a forward test.

How to read them later:
- Compare variants over the same window and the same events.
- Count tournament-days, not trades: shadow trades cluster.
- With 22 strategies running, expect one or two to look significant by chance, so a winner
  needs to repeat on a later window first.
- `price_threshold` is the bar: a model variant that cannot beat the no-model control has not
  shown the model adds anything.

**Disk usage 2026-11-13:** the database reached 101 GB, with the server disk 95% full
(25 GB free). `market_snapshots` held 238.8 million rows. Since the WebSocket connected
(Nov 8), every change in a market's top 5 book levels wrote a row: about 340 rows a second
for 62 markets, about 12 GB a day at roughly 425 bytes a row. systemd counted 116 GB written
in the 36 hours before the 11:20 UTC restart. At that rate the disk would have filled in
about 2 days, stopping the bot.

- **New `market_data.snapshot_min_interval_s = 1.0`:** a market's changed book is written at
  most once a second. The latest state is still written, with its own receive time, once the
  second has passed, so replay never sees a stale book for more than about a second. This
  cuts the volume to at most 62 rows a second.
- **Cost:** quotes that lived under a second are no longer recorded. Fill-delay checks at 2 s
  and 5 s are still meaningful. Sub-second ones are not.
- Recording settings are not part of any strategy's version tag.
- **New `market_data.snapshot_retention_days`:** recorded order books older than this are
  deleted in small batches during housekeeping (10,000 rows every 2 s). SQLite reuses the
  freed space, so the file levels off instead of growing.
  - It was first 14 days, then 3 the same day. At about 0.8 GB a day after the throttle, 3
    days levels off around 2–3 GB (about 6 GB on busy days). The file never shrinks on its
    own, so the busiest stretch sets its size.
  - Trades, shadow ledgers, evidence, model predictions and score snapshots are not touched.
  - Replays and fill-delay checks can only use the last 3 days of books. Older trades appear
    in the fill-delay report under `no_recorded_book`.
- **One-off cleanup (operator, bot stopped, done 2026-11-13):** every order book recorded
  before the throttle deploy (11:56 UTC) was removed. In-place attempts did not work: a single
  `DELETE`, then a drop-and-rebuild, wrote through the write-ahead log at about 35 MB/s and
  nearly filled the disk. Both were stopped before committing, so nothing changed, but they
  left an oversized `-wal` file.
  - What worked was copying every table into a new file, keeping only order books from after
    the cutoff. Row counts were checked for every table, the integrity check passed, and the
    new file replaced the old one, whose side files were deleted with it.
  - It took about 2 minutes. The database went from 132.7 GB (including the inflated log) to
    2.6 GB, and disk free from 47 GB to 172 GB.
  - The main account (peak $1,248.20), all 253 main trades and every shadow ledger came
    through unchanged. `/api/health` now answers in 0.06 s. This
  includes the Nov 8–13 every-change WebSocket recordings, the only sub-second book data.
  Those days' fills can no longer be re-checked at fine resolution. The README's earlier
  fill-delay results stand as recorded.
- **Health page fix:** `/api/health` counted every snapshot row on each call, which took about
  20 s at 239M rows. With the dashboard open, those slow calls used up the database connection
  pool ("QueuePool limit … reached" at 03:53 UTC-8). The two snapshot counts are now estimated
  from the id range (shown as "≈") and return instantly.
- **Deployed 11:56 UTC:** about 22 book rows a second (was about 340) from the same WebSocket
  traffic. Over one minute the table grew by exactly the rows written: nothing is older than
  14 days yet, so automatic deletion starts around Nov 15–16.

**`poly_cross` added 2026-12-12 (new strategy, `mode = "off"`; no other settings changed):**
a Kalshi ↔ Polymarket pair strategy (see [Strategies](#strategies-and-operating-modes)).
Pairs were seeded from github.com/wtcan/pm-arbitrage-public (155 verified Fed/CPI pairs,
Nov 2024–Nov 2026; 3 of 177 settled pairs paid differently across venues) and re-discovered
live: 12 enabled pairs (the 10 buckets of the Jan and Mar 2027 FOMC meetings, Dec 2026 CPI MoM
≥0.3% and YoY ≤3.2%) plus one disabled pair whose wording was not read. Both venues' rules
were read for each enabled pair (Kalshi API rules plus the FEDDECISION/CPI/YOYCPI contract
PDFs, Polymarket descriptions): same statistic, period, release and source. Known edge cases are
in each `resolution_note` (Fed moves that are not multiples of 25 bp, a cancelled or moved
meeting, a delayed CPI release). Polymarket had no January 2027 CPI markets yet. Polymarket's
live fee schedule for these markets is `rate 0.01` (the study's 2026 data had 0.05).

- **Live smoke check** (`data/smoke/poly_cross_smoke_2026-12-12.txt`, ~08:00 UTC Dec 13,
  public endpoints only): all 12 pairs found open on both venues with matching ids; books
  0.15–0.21 s apart. No pair cleared `min_edge` = 1¢: the best net edges were +0.55¢ (Kalshi
  NO 98¢ + Polymarket YES 1.3¢ on the Jan 2027 "hike >25 bp" bucket, 7,683 contracts) and
  +0.02¢ (Mar 2027 same bucket); the liquid buckets had gross gaps of 0 to −3¢ before fees
  of 1.5–2¢. The Polymarket WebSocket delivered all 12 books (0 invalid messages) and the CLOB
  resolution of the settled Dec 2026 "hike 25 bp" market (yes) matched Kalshi's.
- **Engine run** (45 s, throwaway database, `observe`): the 12 Kalshi markets were discovered
  and every pair was logged as filtered with its reason. No trade, so the paper fill and
  settlement path is covered by tests only.

**Review 2026-12-12 (dashboard API ~16:00 UTC; no code or settings changed):** the 11-20
changes (`tennis_model` → observe, `late_match` → paper) were never deployed. The server still
runs the old config. Main account $1,199.84 (peak $1,251.90). "Post" means opened after the
11-20 decision (20:30 UTC), so it is true out-of-sample for that decision.

| Ledger | Post trades | Post P&L | Wins | Ask |
| --- | ---: | ---: | ---: | ---: |
| main (all `tennis_model`) | 364 | −$37.11 | 185 | 187.2 |
| `tennis_model`, shadow | 371 | −$125.41 | 192 | 192.7 |
| `late_match`, shadow | 68 | +$108.01 | 64 | 59.1 |
| `tennis_model_itf_women` | 127 | +$25.40 | 70 | 68.0 |
| `price_threshold` | 1,638 | −$139.00 | 1,528 | 1,526.6 |

- **`late_match` held up out of sample:** +$1.59 per trade, the same as before the decision
  (+$1.57). z = 1.8 on wins vs ask, and event bootstrap P(mean ≤ 0) = 0.01. Over all 136
  trades it won 94.9% (Wilson 95% CI 89.8–97.5%). Break-even after fees is 87.9%. Positive on
  30 of 36 days, largest drawdown $31. On the 44 trades with a recorded book, a 1–5 s fill
  delay kept 76–93% of the P&L. Its 7 losses cost $13–23 each against wins of about $1–3.
- **`itf_women` regressed to noise** (+$0.20 per trade post, was +$2.11). `tennis_model`
  matched the ask exactly, and calibration still finds "no evidence the model adds information
  beyond the market price".
- **Recommendation:** deploy the 11-20 config. Keep every strategy paper-only until
  `late_match` has main-account fills. The 68 post trades are one pre-registered test passing
  at p ≈ 0.04, and ITF/Challenger books are thin.

**Review 2026-11-20 (dashboard API about 20:30 UTC; first common window for the 11-13 batch):**
from the 11-13 peak reset ($1,248.20) the main account is at $1,243.32. All figures below are
trades opened since the batch deploy (2026-11-13 11:56 UTC), about 7 days, settled shadow trades
unless marked main. "Ask" is the number of wins the entry prices implied.

| Ledger | Trades | P&L | Wins | Ask | Model |
| --- | ---: | ---: | ---: | ---: | ---: |
| main account | 172 | −$5.97 | 82 | 84.3 | 113.8 |
| `tennis_model` | 175 | −$15.87 | 85 | 87.0 | 116.9 |
| `price_threshold` (no-model control) | 747 | −$145.73 | 694 | 698.1 | – |
| `late_match` | 28 | +$51.11 | 27 | 24.4 | 26.8 |
| `tennis_model_itf_women` | 60 | +$138.29 | 34 | 30.0 | 40.3 |
| `tennis_model_itf_men` | 99 | −$104.99 | 42 | 48.3 | 65.4 |
| `tennis_model_mid_only` | 110 | −$149.93 | 47 | 51.3 | 70.1 |
| `tennis_model_comeback` | 31 | −$82.41 | 8 | 9.4 | 15.1 |

- **The tennis model has no edge over the market.** Since Nov 9 its picks have won exactly as
  often as the ask implied, while it keeps predicting about 37% more wins. Every one of the 18
  tennis variants is within noise of the ask, including the shrink-to-mid variants, so the
  model is not recoverable by a setting. With no edge, fees are a sure loss.
- **`late_match` passed the evidence gate** (status `ready_for_paper`): 68 trades over 18 days,
  65 wins where the ask implied 59.3 (z = 2.1), +$106.59 after fees, max drawdown 3%, positive
  on 16 of the 18 days. It is the original pre-registered rule, running since Nov 2, not a
  slice picked from results. Caveats: z = 2.1 among about 22 running strategies is weak on its
  own, and its payoff is lopsided (wins of $1–3.50, the 3 losses −$15 to −$19), so a few more
  losses would erase most of the margin. Fills late in a match are the least checked part.
- **`itf_women` also passed** (69 trades since 11-11, +$165.99, 39 wins where the ask implied
  33.1, z = 1.6), but it is a slice picked from data, and its mirror `itf_men` lost about as
  much in the same week. That pattern is also what pure noise produces. Not promoted.
- **Bug fixed: `mode` was part of the version tag.** Switching a strategy between `observe` and
  `paper` changed its config hash, which reset its evidence. The registry code meant to keep
  evidence across a mode change never ran, and promoting a `ready_for_paper` strategy would
  have thrown its evidence away. The hash now pins `mode` to `"observe"`. Every observe
  strategy keeps its exact tag (all 20 checked against the live dashboard). The two `paper`
  strategies get new tags once: `tennis_model` (329 trades, unvalidated, failing on drawdown
  28.5% and p = 0.106; its trades stay in the database) and `cross_market` (6 trades).
- **Changes:** `tennis_model` paper → observe (shadow ledger and variants keep running);
  `late_match` observe → paper. It is validated, so the main account sizes it at full Kelly
  0.10 within the 2% per-trade cap (about $25 maximum loss per trade). If its evidence fails
  again it drops to the 0.25 multiplier on its own. If it reaches a 10% drawdown on the main
  account, put it back to observe rather than resetting.

**Bitcoin 15-minute markets test 2026-11-20 (offline, real Kalshi data; no code or settings
changed):** are Kalshi's crypto markets easier to beat than tennis? `KXBTC15M` asks whether
bitcoin (CF Benchmarks index) ends a 15-minute window at or above its starting price. It is
Kalshi's busiest crypto series: median 3.5 million contracts per market and a 1¢ spread.
Data: 2,858 of the last 3,000 settled markets (Oct 20 – Nov 21; 142 skipped after rate
limits), public 1-minute candles. Rule: at 14, 10, 5, 2 or 1 minute before close, buy the
favourite or the underdog at the ask, hold to settlement, taker fee 0.07·P·(1−P). First 70%
in-sample, last 30% (from Nov 11 14:45 UTC) out-of-sample.

- **The prices are right.** Over all 25,356 entry points the side bought won 50.0% of the time
  at an average price of 50.4¢: −1.4¢ per contract after fees. Out-of-sample, 26 of 31
  (minute × price band) cells lost money, and no cell's win rate differed from its price by
  more than 2.1 standard errors before fees, about what 31 tries produce by chance.
- **In-sample winners did not repeat:** 1 minute before close at 50–70¢ made +7.6¢ in-sample,
  +0.5¢ out-of-sample; 10 minutes at 10–30¢ +2.7¢ then −0.5¢; 5 minutes at 30–50¢ +2.8¢ then
  −3.6¢.
- **The fee is the real hurdle.** At 50¢ the taker fee is 1.75¢, more than the 1¢ spread, so a
  taker needs to win 1.75 points more often than the price says just to break even. Resting
  (maker) orders pay a quarter of that fee, but risk being filled mainly when the price is about to
  move against them.
- **Not built:** a crypto strategy would need its own independent price model (spot, futures
  and volatility feeds faster than the market makers'). Nothing here suggests such an edge is
  available to this bot. Favourites at 90¢ or more lost in 6 of the 7 out-of-sample cells:
  they win often, but each loss costs more than many small wins (the same lesson as
  `price_threshold`).

**Other Kalshi categories 2026-11-20 (offline, real Kalshi data; no code or settings
changed):** does any category look easier than tennis, politics in particular? Published
work (Bürgi, Deng and Whelan, "Makers and Takers: The Economics of the Kalshi Prediction
Market", GWU working paper 2026-001; 46,282 contracts, 2021 to April 2025) finds a
favourite–longshot bias: contracts at 10¢ or less lose over 60% after fees, contracts above
70¢ earn small but significant positive returns. The bias is weaker in politics and
entertainment, and weaker in 2025.

Test: 2,714 settled markets from 69 high-volume series (up to 120 per series, at least 1,000
contracts traded; Sep 13 – Nov 21, which is all the public settled endpoint returns). The
price is each daily candle's closing quote over the last 10 days before close, at least 1 h
before, spread ≤ 10¢. Buy YES at the ask or NO at 1 − bid and hold, taker fee included.
Confidence intervals resample whole events.

| Category | ≤ 10¢ (ROI) | 70–90¢ (¢/contract) | 90–97¢ | 97–99¢ |
| --- | ---: | ---: | ---: | ---: |
| Political (40 series) | −96% | +8.7 [+0.5, +15.5] | +4.4 [+3.2, +5.2] | +1.2 |
| Economics | −64% | +6.9 (16 events) | +0.9 | +1.4 (16 events) |
| Weather | −41% | +1.9 | −0.5 | +1.0 |
| Mentions | −72% | −6.0 | −0.1 | +1.8 |
| Sports (NFL, NBA, MLB, college football) | −83% | −0.8 | +5.8 (19 events) | – |
| Entertainment / science | −45% / −46% | −1.8 / +3.9 | −1.1 / −0.2 | +0.8 / −0.7 |

- **Longshots lose everywhere,** which supports `tennis_model.min_price`. Nothing priced 1–10¢
  came close to break-even in any category.
- **The political favourite profit is one election night.** 1,779 of the 2,185 political
  prices at 70¢ or more were on markets settled with the Nov 3 midterms. Those races move
  together, so resampling by event overstates the evidence. Upsets show the tail: Mississippi
  and South Carolina Senate favourites at 72–91¢ went to zero. The other 406 prices cover 44
  events, 309 of them one Nobel Peace Prize event. In the 97–99¢ band nothing lost, so its
  narrow interval only reflects price variation. With 183 events and no losses, the true loss
  rate could still be 1.6%, above the 1.2% a 98.7¢ contract can afford after fees.
- **Weather is the only category with many independent events** (about 200 city-days here)
  and an outside forecast (NWS, weather models). Its prices were calibrated within noise in
  every band, so a weather strategy would need a better forecast than the market already has.
- **Not built.** Next cheap test, if wanted: the same favourite rule on older elections from
  Kalshi's historical-markets endpoint (2022, 2024, 2025), to see whether one election
  night's result repeats across cycles.

**Early-exit experiment review 2026-11-07:** verified through the live dashboard API that
`tennis_model_edge_exit` was already running alongside the other strategies, in `observe`
mode, unpaused, with version `1+ac00da6e`. It had nine completed shadow trades (+$103.36
after fees), two of which had actually sold before settlement; these are far too few to
establish profitability or an advantage over holding. Added a current-version comparison
against holding its exact purchases, with fees, partial sales, pending-market exclusions
and match-cluster confidence intervals, plus final-outcome collection for exited positions
after restart. The experiment's settings, version and the main strategy were preserved;
the comparison requires deployment, while the existing experiment is already collecting
forward paper evidence. No new take-profit threshold was guessed or fitted to these results.

**Singh–Bessonov review 2026-11-07 (dashboard snapshot 2026-11-08 06:07 UTC):** the
current model does not fetch player histories or head-to-head results. It anchors strength
to pre-match prices and updates from the current score, server and available live serve
statistics. In `KXITFMATCH-26NOV08SINBES`, Singh had lost the first set 2–6 and led the
second 3–0. His YES ask was 67¢, versus model probability 63.35% and latency-adjusted
conservative probability 50.27%; buying at that snapshot did not clear the entry rule.
No main-account open position or completed tennis-model/early-exit shadow trade for this
event appeared in the queried endpoints. The opportunities API returns latest decisions
per opportunity, so this check does not reconstruct the beginning of the second set or
establish whether a delayed, executable early purchase and later sale would have profited.
An isolated comeback is not evidence for a strategy; a historical-strength or first-set-loss
variant would need an independent forward test. No strategy settings changed.

**Comeback experiment added 2026-11-07:** added the observe-only `tennis_model_comeback`
variant (`entry_pattern = "first_set_comeback"`), motivated by the Singh–Bessonov question,
not selected for profitability on that match. It backs only the original pre-match favourite
after losing set one, while set two of a best-of-three match is underway, and only when the
existing conservative model edge survives fees and execution checks. It reuses the existing
`edge_exit` sale rule and all portfolio limits; it may hold to settlement when no sale
qualifies. This is a structural forward-test hypothesis, not a fitted historical-strength
model or a claim of a profitable rebound signal. Head-to-head/player-history data is still
absent. Existing strategy version tags were checked unchanged, and synthetic tests verify
shadow-only entry, rejection of the wrong player and insufficient edge, and exits after the
entry window closes. Results start collecting after deployment; no forward results yet.

**Real-money readiness review 2026-11-07:** `/api/strategies` still reported no validated
strategy. The current tennis rules (`1+6b183f35`) had 39 settled shadow trades across
39 events and +$207.62 after fees; the remaining configured evidence failure was 39/50
trades. The ITF-only and no-late variants had eight completed trades each, and edge-exit
had nine. These paper samples do not establish durable, executable profitability, and
reaching the minimum count alone would not establish readiness for real money. Keep all
strategies paper-only while collecting fresh evidence and validating delayed entry/exit
fills. A future individually approved live strategy with other experiments left on paper
is a possible architecture, not an implemented feature or an automatic promotion rule.
Authenticated market data is already connected; the REST client remains GET-only.

**Paper trading, first live check:** in a 2.5-minute
live verification run on 2026-11-02 (3 matches in progress), every opportunity was evaluated
and none cleared its requirements: the tennis model's best conservative edge stayed below 3¢
after fees, tennis pairs never crossed after fees, and the late-match baseline's leader
probabilities were below 0.90.

**Replay of all recordings (2026-11-02, 67 events, embargo 0):** 0 trades in every split and
every ledger; 5–8 out-of-order score responses per split were rejected; the most frequent
rejection reasons were insufficient conservative edge, prices outside bands, and (new) the
market moving ≥ 10¢ without a score change. Model vs market on the 3 settled events: Brier
0.0176 (model) vs 0.0151 (market mid), i.e. the market was more accurate, but 3 events cannot
support any conclusion.

**Historical price-only backtest on real Kalshi data** (run 2026-10-29):

```bash
uv run kalshi-trader backtest historical --days 30 --max-events 1500 --cache-dir data/cache/historical
```

- Data: 1,500 of the 7,587 tennis matches that settled in the 30 days to 2026-10-29 (an evenly
  spaced sample across the ATP, WTA, Challenger and ITF series), with 1-minute candles for both
  players' markets. No match lacked a start time and no market lacked candles.
- Rule: buy 10 YES contracts of a player in the first in-play minute their ask is inside the
  band, hold to settlement, at most one trade per match.
- In-sample: matches starting before 2026-10-21 14:01 UTC. Out-of-sample: the remaining 30%
  (the last 8 days).
- p-value: the probability that fair prices (each contract winning exactly as often as its price
  implies, fees included) would have done at least this well. Values near 0 would suggest an
  edge; values near 1 mean the trades did **worse** than fair prices.

| Ask band | In-sample trades | In-sample P&L | Out-of-sample trades | Out-of-sample P&L | Out-of-sample win rate vs avg price paid | Out-of-sample p-value |
| --- | ---: | ---: | ---: | ---: | --- | ---: |
| 80–85¢ | 871 | +$8.16 | 378 | −$203.21 | 77.5% vs 81.8¢ | 0.98 |
| 85–90¢ | 928 | −$10.44 | 383 | −$131.45 | 84.1% vs 86.7¢ | 0.94 |
| 90–93¢ | 898 | −$16.60 | 385 | −$209.42 | 86.2% vs 91.0¢ | 0.999 |
| 93–95¢ | 900 | −$32.68 | 367 | −$145.11 | 90.2% vs 93.7¢ | 0.997 |
| 95–97¢ | 873 | −$9.04 | 373 | −$147.66 | 92.0% vs 95.6¢ | 0.999 |
| 97–99¢ | 857 | −$37.32 | 373 | −$114.41 | 94.6% vs 97.5¢ | 0.999 |

Default band (90–97¢) over all 1,406 trades: favourites won 90.5% of the time, against the 92.2%
needed to break even after fees. P&L was −$238.10 after $83.10 of fees, or −1.7¢ per contract
(95% confidence interval −3.2¢ to −0.2¢). The band chosen on the in-sample period (80–85¢) lost
$203.21 out of sample on 378 trades.

**Interpretation:** there is no evidence that Kalshi tennis favourites are underpriced. In-sample,
every band was within half a cent per contract of break-even after fees. In the last 8 days every
band lost: favourites won 2.6–4.8 points less often than their prices implied, which is worse than
fair prices (p > 0.99 for four of the six bands). The two periods differ, so results cluster in
time, and short windows can mislead in either direction. The bands overlap (one match can appear
in several), so they are not independent tests.

This is the price-only baseline. It does not test the score-aware late-match model, because Kalshi
publishes no historical scores. That needs weeks of recordings (`kalshi-trader run`) followed by
`kalshi-trader backtest replay`.

## Milestone status

| Milestone | Status |
| --- | --- |
| 1. Review of the existing implementation and audit findings | Done (findings 1–6 fixed; 7–10 are data/evidence gaps, documented) |
| 2. Correctness repairs: replay, execution-cost EV, data freshness, accounting | Done |
| 3. Shared strategy framework, diagnostics, central risk allocation | Done |
| 4. Statistical mispricing (`tennis_model`) | Done for tennis; other categories correctly *unsupported* |
| 5. Cross-market inconsistencies | Done (tennis pairs live in paper mode; generic relationships unit-tested, no series configured) |
| 6. Tennis strategy improvements: stages, tours, bands, validation tooling | Done; validation awaits settled data |
| 7. Market making | Research simulation only (data cannot support credible maker fills) |
| 8. Baselines | Done (`late_match`, `price_threshold`, market-implied benchmark) |
| 9. Multi-strategy paper execution through the allocator | Done |
| 10. Dashboard and analytics | Done |
| 11. Validation: tests, live integration run, documentation | Done; profitability **not** demonstrated |

### Audit findings

| # | Finding | Resolution |
| --- | --- | --- |
| 1 | Replay settled positions only at the end | Fixed: chronological event stream; test proves capital recycling |
| 2 | Replay did not reproduce live risk/lifecycle | Fixed: replay runs `TradingCore` + `TennisTracker`; recorded status, close times, marks, day limits |
| 3 | Locally fresh responses could hold stale scores | Mitigated: HTTP `Age`/assumed cache age added, regressions rejected, frozen-score and market-moved guards |
| 4 | EV computed for a hypothetical 10-contract order | Fixed: EV, fees and Kelly at the final simulated fill |
| 5 | Filter failures were not recorded | Fixed: every opportunity outcome + reason counted and logged |
| 6 | Metadata/priors not as known at decision time | Fixed for priors (observation time must predate the first live score) and status; fee/tick metadata documented as latest-known |
| 7 | Paper fills not validated against real fills | Open (impossible without real orders); conservative assumptions documented |
| 8 | No profitable forward paper trading | Open; forward shadow ledgers now collect the evidence |
| 9 | −$238 over 1,406 price-only trades | Confirmed; the price-band baseline stays off / observe |
| 10 | Model accuracy beyond market unproven | Open; forward predictions now recorded and scored against the market |

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| `ImportError: libstdc++.so.6` (NumPy/pandas) | Run inside `nix develop` |
| `error: experimental Nix feature 'nix-command' is disabled` | `nix --extra-experimental-features 'nix-command flakes' develop` |
| `path '.../flake.nix' does not exist` inside the repo | `git add flake.nix flake.lock` (Nix only sees tracked files) |
| Dashboard port in use | `KT_DASHBOARD__PORT=8790 uv run kalshi-trader run` |
| "kalshi_ws disabled" on the health tab | Expected without API credentials; REST polling is used |
| No live matches in `scan --live-only` | Tennis is seasonal and time-zone dependent; try `scan` for upcoming matches |
| Trading never happens | Usually correct behaviour. Open the **Why no trades?** tab or run `kalshi-trader diagnostics`: every evaluated opportunity is counted with its rejection reason. Check `kalshi-trader strategies` for modes (`observe` never uses the main account) |
| Many `kalshi_request_retry ... status=429` log lines | Another process (e.g. a backtest) is sharing the request budget. The client halves its rate and retries automatically |
| `https://kalshi-trader.<tailnet>.ts.net:8787` does not load | `systemctl status kalshi-trader tailscale-serve-kalshi-trader` on the server, and check that the service is defined and the host approved in the Tailscale admin console |
