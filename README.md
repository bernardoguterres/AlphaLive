# AlphaLive

AlphaLive is a Python execution and risk-management engine for systematic trading strategies. It loads schema-compatible strategy configurations exported from [AlphaLab](https://github.com/bernardoguterres/alphalab), independently regenerates trading signals from live market data, applies layered risk controls, optionally consults an AlphaSignal sentiment service, and routes approved orders through an Alpaca broker adapter. Its strongest engineering features are durable order-submission intents that survive crashes and restarts, reconciliation against the broker's actual positions, drift detection, per-timeframe scheduling, and operational controls (Telegram, a pause/resume kill switch, a monitoring dashboard).

**This is a working prototype, not a system that has been validated through a real Alpaca paper-account runtime or with real money.** Exercised so far: config loading/validation against real AlphaLab exports (`run.py --validate-only`); signal generation cross-checked against AlphaLab on historical fixtures; risk management, state persistence, and reconciliation against a mocked broker; the AlphaSignal gate against a running instance over real HTTP calls (fail-open confirmed for timeout/no-data, blocking confirmed for threshold-breaching sentiment). Not exercised: a real paper-account runtime, long-duration unattended operation, any Railway deployment, or real-money trading (see [Known Limitations](#known-limitations)). Treat everything below as implemented and tested in isolation, not proven in production.

<p align="center">
  <img src="docs/screenshots/dashboard-dark.png" alt="AlphaLive execution monitor, dark theme: portfolio value, today's profit and loss, daily loss limit, runtime state and open positions" width="49%">
  <img src="docs/screenshots/dashboard-light.png" alt="AlphaLive execution monitor, light theme" width="49%">
  <br>
  <img src="docs/screenshots/orders-and-screener.png" alt="AlphaLive execution monitor: allocation, the day's orders and the Magic Formula screener" width="98%">
  <br>
  <sub>The read-only execution monitor in its dark and light themes, shown with mock paper-trading data. It does not represent real trading results.</sub>
</p>

---

## Engineering Highlights

- **Independent signal re-implementation.** AlphaLive re-implements each strategy against the same schema rather than importing AlphaLab's code, so a cross-repo parity test can catch drift instead of trusting one implementation by construction.
- **Layered risk gating.** Every signal passes, in order, kill switches, trade-frequency/API-budget limits, degraded-mode detection, loss breakers, position caps, and cooldowns.
- **Durable submission intents.** Each BUY/SELL/CLOSE persists an intent with a UUID-derived `client_order_id` before any broker call, reused across retries and restarts; recovery queries the broker by that ID rather than guessing ([details](#durable-submission-intents-and-restart-reconciliation)).
- **Persisted, reconciled state with drift detection.** State persists after each check, restores at boot, and reconciles against Alpaca's actual positions (ledger as ground truth); mid-session disagreement halts trading rather than continuing on a stale assumption.

---

## System Architecture

```mermaid
flowchart TB
    subgraph INPUT["Strategy definition"]
        JSON["AlphaLab strategy JSON"]
    end

    subgraph LOOP["Main trading loop"]
        CFG["Config loader"]
        MAIN["Main loop\n~30s poll"]
        MD["Market data"]
        SIG["Signal engine"]
        RISK["Risk manager"]
        GATE{"AlphaSignal gate"}
        OM["Order manager"]
        BROKER["Alpaca broker"]
    end

    subgraph PERSIST["Persistence"]
        STATE[("State file")]
    end

    subgraph OPS["Operational interfaces"]
        DASH["Dashboard"]
        PAUSEFILE[("Pause-file sidecar")]
        TG["Telegram"]
    end

    JSON --> CFG --> MAIN
    MAIN --> MD --> SIG --> GATE
    GATE -->|blocked| MAIN
    GATE --> RISK
    RISK -->|blocked| MAIN
    RISK -->|approved| OM
    OM --> BROKER
    OM -->|warnings| TG
    MAIN -->|alerts, summaries| TG
    MAIN -->|reads pause file| PAUSEFILE
    DASH -->|writes| PAUSEFILE
    MAIN -->|reads/writes| STATE
    MAIN -->|reconcile every 30 min| BROKER
    STATE --> DASH
    BROKER --> DASH
```

AlphaLive is a continuously running process, polling roughly every 30 seconds during market hours; this is process structure, not validated 24/7 availability. Railway is one possible place to run it and is omitted from the diagram.

---

## Execution Lifecycle and Reliability

Each loop iteration checks the market and the dashboard's pause file, then runs whichever strategy checks are due: `1Day`/`1Week` after ~09:35 ET (a per-ticker "checked today" date, persisted so a restart does not re-evaluate), `1Hour` hourly, `15Min` every 15 minutes, and exits every 5 minutes. A signal check that ends without a result (failed data, account or position request, an error in the strategy, too little history, a timeout) is repeated after 2, 4, 8 and 8 minutes; a `1Day`/`1Week` check only until 09:59 ET. A BUY that was already handed to the broker is never repeated this way. A strategy's decision to SELL is kept in the state file until the position is gone: if the order is refused, lost, rejected or cancelled, the sell is sent again after 2, 4, 8 and then every 15 minutes while the market is open, with an alert. A new BUY signal cancels it. Bars that ended while no check could run (the bot was off, or every attempt failed) are judged at the next check, so an exit that fell on one of them is still carried out; a missed entry is not. The loop never exits on an unhandled error; a catch-all sleeps 60 seconds and continues.

**Risk checks run in a fixed order:** kill switch (`TRADING_PAUSED` / Telegram `/pause`), trade-frequency limit, API budget, degraded-mode status, daily loss limit, consecutive-loss breaker, position caps, cooldown. Every check gates entries only: a SELL is never blocked by a risk check (including the global daily-loss halt), sizes only from held broker quantity, and are blocked with no open position, so AlphaLive never shorts.

**The AlphaSignal sentiment gate is optional and applies to entries only:** negative sentiment can block a BUY; SELLs and protective exits are never gated. When sentiment can't be evaluated - timeout, unavailable, no data, stale evidence (nothing inside AlphaSignal's freshness window), malformed responses, full degradation, or unusable partial degradation - `ALPHASIGNAL_FAIL_POLICY` decides: `open` (default) allows the entry, `closed` blocks it, each with a distinct, logged reason. **Under the default `open` policy sentiment is not a safeguard:** an unavailable, slow (over `ALPHASIGNAL_TIMEOUT_SECONDS`, default 6 s), stale or empty sentiment service lets every entry through; only an evaluated score strictly below the threshold blocks one (`latest_score` is on [-1.0, 1.0]; `ALPHASIGNAL_SENTIMENT_THRESHOLD` defaults to -0.3 and must lie in [-1.0, 0.0]; a BUY is blocked iff `score < threshold`). Use `closed` if missing sentiment should stop entries. That policy covers genuine unavailability only. `ALPHASIGNAL_URL` has no default, and the service at that address must identify itself (`/health` reports `service: "alphasignal"` and a supported contract). An unset URL, or a different service that answers (HTTP 200 included), stops startup before any broker call; if it is only discovered later, entries are blocked as a configuration error whatever the policy. A structurally valid partial degradation (at least one reliable chunk, a non-null score) is evaluated through the normal threshold instead, tagged distinctly from an undegraded result. The gate covers only strategy-generated BUY/SELL signals, never protective exits, and never bypasses the independent risk, pause, or reconciliation checks evaluated elsewhere.

**Position reconciliation** compares live positions against the persisted ledger, not order history: once at startup (adopting/removing drift with a Telegram notice, not a halt) and again every 30 minutes (where disagreement halts trading). A greater than 20% overnight move skips the check and alerts via Telegram rather than trading a split-distorted bar.

**Weekly scheduling for `1Week` strategies** evaluates once per ISO calendar week, on the first open session that week, gated by a persisted per-ticker week key so a same-week restart never re-evaluates, and excludes the current, incomplete weekly bar. A week whose Friday is a regular exchange holiday is complete with its Thursday session. Completeness is judged against the regular 16:00 ET close and does not model exchange early-close calendars.

---

## Durable Submission Intents and Restart Reconciliation

Every BUY/SELL/CLOSE decision creates a **submission intent**, `{intent_id, client_order_id, ticker, side, qty, status}`, written to the state file before any broker call. The `client_order_id` is a fresh UUID, so distinct decisions never collide and one decision keeps its ID across every retry, timeout, and restart until terminal (`prepared -> submitting -> submitted/partially_filled/filled | rejected | cancelled | expired`, plus quarantine state `uncertain` and terminal `reconciled`). Recovery queries the broker by that ID rather than assuming an outcome; a failed or unrecognized lookup quarantines the intent instead of guessing.

```mermaid
sequenceDiagram
    participant Main as Main loop / startup
    participant OM as Order manager
    participant State as State file (intents)
    participant Alpaca as Alpaca broker

    Main->>OM: execute approved signal
    OM->>State: get_open_intent(ticker, side)
    alt open intent exists
        OM->>Alpaca: get_order_by_client_id(id)
        alt broker confirms filled/submitted
            Alpaca-->>OM: order status
            OM-->>Main: recovered, no resubmit
        else no record, was prepared
            OM->>State: reuse client_order_id
            OM->>Alpaca: submit order
        else lookup fails or unrecognized
            OM->>State: mark uncertain
            OM-->>Main: blocked, no new order
        end
    else no open intent
        OM->>State: create intent, status=prepared
        OM->>State: mark submitting
        OM->>Alpaca: submit order
        Alpaca-->>OM: result or ambiguous failure
        OM->>State: mark filled/rejected/uncertain
    end
```

**On boot**, `_reconcile_open_submission_intents()` walks every non-terminal intent left by a crash and reconciles it before the loop starts; an `uncertain` result alerts via Telegram and blocks new orders for that (ticker, side) until resolved. A crash between intent creation and submission, or between broker acceptance and local recording, reuses the same `client_order_id` next attempt, so Alpaca's own idempotency determines the outcome rather than the process guessing. This is **duplicate-resistant recovery within Alpaca's API semantics, not mathematically guaranteed exactly-once execution**: an unavailable lookup is quarantined, not resubmitted or declared failed, clearing only through later reconciliation or operator action (`tests/test_order_intent_lifecycle.py` covers the scenarios).

**CLOSE orders use the same durable path.** `close_position()` submits an ordinary market SELL through the same mechanism, sized from a fresh position read rather than Alpaca's close-position endpoint (no idempotency key there). An open or partially filled prior close is reconciled, never resubmitted; a cancelled/expired order produces a new one only when the expected remainder matches the current position. A full fill the position endpoint then shows as nonzero, a sign reversal, or any contradiction is quarantined rather than auto-corrected, so repeated `/close_all` calls reuse or reconcile the existing intent instead of duplicating exposure.

---

## AlphaLab Compatibility and Measured Parity

AlphaLab and AlphaLive each independently implement every strategy's signal logic, since importing AlphaLab's code would make a parity test meaningless. Two non-comparable sources of evidence exist and should not be combined into one figure.

**`tests/test_multi_ticker_parity.py`** is pytest-collected, CI-enforced across all 7 daily/intraday strategies on real SPY/MSFT data (500 bars each), and passes with zero decision-bar mismatches for all 7 strategies (the suite no longer carries an `xfail` for the earlier `rsi_mean_reversion`/MSFT ATR residual; 956 passed, 0 xfailed on 2026-10-21).

**`tests/test_signal_parity.py`** is a standalone, non-CI diagnostic writing dated reports to the gitignored `tests/reports/` directory, with fixtures from AlphaLive's own engine (not AlphaLab), so it detects drift against a prior run of this codebase, not an AlphaLab discrepancy. Current output: 4 `ma_crossover` mismatches (unresolved), 43 `rsi_mean_reversion` mismatches (a stale fixture predating a switch to Wilder RSI), 2 `vwap_reversion` mismatches (unresolved), zero for the other two. None of it is independent AlphaLab ground truth, and no aggregate percentage is published.

---

## Dashboard and Operational Interfaces

A separate FastAPI dashboard reads the bot's state file and Alpaca account directly. It is read-only with respect to trading and cannot place or cancel orders. Its two controls are pause/resume (a pause-file sidecar read fresh each loop iteration, independent of Telegram `/pause` and `TRADING_PAUSED`) and a Railway redeploy endpoint (in code, not exercised against a real deployment). It pushes account, position, order, and risk data over a WebSocket every 5 seconds, reflecting reality only when it shares the bot's `STATE_FILE` path. The page itself is a single `dashboard/index.html` (Alpine.js and Chart.js from a pinned CDN, hand-written CSS, no build step) that follows AlphaLab's visual design; run it with `uvicorn dashboard.server:app --port 8888`.

Telegram, where configured, supports `/status`, `/pause`, `/resume`, `/close_all` (requires `/confirm_close`), `/config [TICKER]`, `/performance [TICKER]`, and `/help`. In multi-strategy mode every command spans all registered strategies: `/pause`/`/resume` gate all of them via a shared, persisted risk-control object; `/status` gives an aggregate plus per-strategy summary; `/close_all` closes each position through its owning strategy and reports failures or uncertain outcomes; `/config`/`/performance` summarize per-strategy unless given an explicit ticker.

**Reading fills after restart.** Dashboard order rows use the cumulative quantity and value already booked for the matching order when a broker snapshot falls behind. A genuinely newer broker fill can appear before the bot reconciles it. An order row’s matched P&L uses the fills visible in the dashboard’s order window. The risk panel reports the bot’s booked daily P&L.

Telegram `/performance` reports the strategy’s realized P&L for the current Eastern trading day, including booked commissions. Its trade count and win rate use individual fills. An entry and two partial exit fills count as three observations for one round trip. After a restart, the report restores same-day fill detail from state. With an older snapshot that only contains the daily total, it shows that P&L and identifies the unavailable per-fill statistics.

---

## Supported Strategies

| Strategy | Timeframe | Entry | Exit |
|---|---|---|---|
| `ma_crossover` | Daily/intraday | Fast SMA crosses above slow SMA | Opposite cross |
| `rsi_mean_reversion` | Daily/intraday | RSI below oversold | RSI above overbought / ATR stop / maximum holding time |
| `momentum_breakout` | Daily/intraday | N-day high breakout + volume surge | ATR stop / ATR trailing stop / N-day low breakdown |
| `bollinger_breakout` | Daily/intraday | Close above BB upper band + volume | Close below BB middle |
| `vwap_reversion` | Daily/intraday | Price deviates from VWAP by N std devs + RSI | Returns to VWAP |
| `bollinger_rsi_combo` | Daily/intraday | Price at/below BB lower AND RSI oversold | Price at/above BB middle OR RSI overbought |
| `trend_adaptive_rsi` | Daily/intraday | RSI below regime-adjusted buy threshold | RSI above regime-adjusted sell threshold |
| `greenblatt_weekly` | 1Week | Weekly RSI oversold OR 10w/50w golden cross | 20% trailing stop from peak (always on); optional RSI/SMA exits off by default; min hold 52 weeks |

AlphaLive implements execution logic rather than claiming profitable performance. AlphaLab holds the research/backtesting workflow, whose documented walk-forward coverage is limited (three strategies, two SPY windows, output not committed) and doesn't establish persistent alpha across every strategy above. `vwap_reversion` is parity-tested but not currently exported from AlphaLab as a deployable config.

---

## Quick Start

**Prerequisites:** Python 3.11+, an Alpaca paper trading account (free), optionally a Telegram bot.

```bash
git clone https://github.com/bernardoguterres/alphalive.git
cd alphalive
pip install -r requirements.txt
cp .env.example .env   # add ALPACA_API_KEY / ALPACA_SECRET_KEY
```

```bash
python run.py --validate-only --config configs/example_strategy.json   # offline config check: no credentials, broker or network
python run.py --dry-run --config configs/example_strategy.json    # signals logged, nothing submitted
python run.py --config configs/example_strategy.json              # paper account (unvalidated against a real funded account)
```

---

## Deployment Configuration

AlphaLive can run as a long-lived process or a container (`Dockerfile`, `Dockerfile.dashboard`, `railway.toml`); no actual Railway deployment has been exercised.

**`STATE_FILE` now defaults to an OS-appropriate persistent data directory** (e.g. `~/Library/Application Support/AlphaLive/` on macOS, XDG-style on Linux) rather than `/tmp`, via `default_state_file_path()`, a better local/dev default, not proof of durable hosted storage, since a container filesystem is ephemeral regardless. Hosted execution still needs a mounted Railway Volume, `STATE_FILE` pointed at it, and `PERSISTENT_STORAGE=true`; an ephemeral-looking hosted path triggers a startup warning, and trailing-stop strategies refuse to start without `PERSISTENT_STORAGE=true`.

Key environment variables:

| Variable | Required | Notes |
|---|---|---|
| `ALPACA_API_KEY`, `ALPACA_SECRET_KEY` | Yes | Alpaca credentials |
| `STRATEGY_CONFIG` / `STRATEGY_CONFIG_DIR` | Yes (one of) | Single strategy or multi-strategy dir |
| `ALPACA_PAPER` | No, `true` | `false` for live trading |
| `STATE_FILE` | No, OS-appropriate data dir | Must be a mounted volume for hosted durability |
| `PERSISTENT_STORAGE` | No, `false` | Required for trailing stops |
| `DRY_RUN` | No, `false` | Logs signals, places no orders |
| `TRADING_PAUSED` | No, `false` | Env-level kill switch |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | No | Notifications and commands |
| `ALPHASIGNAL_URL`, `ALPHASIGNAL_ENABLED` | URL required while the gate is enabled (default); no default address | Sentiment gate; the URL must identify as AlphaSignal at startup |

Multi-strategy mode (`STRATEGY_CONFIG_DIR`) enforces one strategy per ticker at startup, since Alpaca holds one merged position per symbol.

---

## Verification

```bash
pytest tests/ -v
pytest tests/test_multi_ticker_parity.py      # CI-enforced parity checks
python run.py --validate-only --config <file>  # offline: no credentials, broker or network
```

CI runs the suite on pull requests and pushes to `main` using dummy credentials. Some lifecycle tests need a loopback socket for the broker simulator. The merge that fixed restart reporting passed 1,243 tests with zero skips on December 10, 2026. [Main CI at `57d60bf`](https://github.com/bernardoguterres/alphalive/actions/runs/48672789156)

`run.py --validate-only` checks a strategy config offline without broker credentials. The standalone `tests/test_signal_parity.py` script writes diagnostic reports when run explicitly. The pytest suite exercises cross-system signal parity through `tests/test_multi_ticker_parity.py`.

### Cross-repository regression workflow

With `AlphaLab`, `AlphaLive`, and `AlphaSignal` checked out side by side, run these from `AlphaLive`. Use a Python environment with the three suites' test dependencies and Black installed, and install AlphaLab's frontend dependencies before running the checks. Use disposable checkouts without local credentials or operational data. Run under a network policy that permits only the loopback simulator. Preload the public tokenizer vocabulary and pass its local directory as `TIKTOKEN_CACHE_DIR` when running AlphaSignal's full suite offline.

```bash
python3 scripts/verify_ecosystem.py quick
python3 scripts/verify_ecosystem.py full
```

The **quick** profile targets backtest API and strategy regressions, export schema and re-entry parity, sentiment and broker-gate contracts, and the frontend suite. The **full** profile runs all three Python suites and adds frontend lint, type checking, and a production build. Both run AlphaLab's Black check and two offline smoke checks. A synthetic weekly backtest goes through AlphaLab's Flask export endpoint and AlphaLive's strategy loader, which must preserve the timeframe and non-default settings. The real AlphaSignal ASGI app runs in-process with an isolated SQLite corpus and stubbed model. AlphaLive's client checks service identity, refuses an invalid API key, and applies the gate to ticker-specific evidence, missing evidence, and stale data. The gate smoke check also reloads persisted scores, verifies 32 concurrent requests without new model calls, and simulates an outage under both failure policies. The smoke checks stop before broker execution.

Each run produces a `summary.json` and a log per check in a new temporary directory. Use `--reports-dir <directory>` to retain reports together. The verifier validates the Git checkout roots and records revisions, worktree status, commands, and outcomes. Python checks record actual project import paths, the frontend test report identifies the files Vitest ran, and smoke checks record scenario evidence. Child processes use an isolated home, temporary directory, and explicitly selected environment settings. Treat a run with missing fixtures, required cases, reports, or import evidence as incomplete. An empty or skipped suite cannot pass even when its test process exits successfully. Failed or incomplete checks make the run exit nonzero while the runner collects independent results.

1. **Reproduce.** Record the input, observed behavior, expected behavior, affected boundary, and revisions in the bug tracker. Prefer a small fixture over production state.
2. **Prove the regression.** Run the new test against the unfixed code and save the expected failure. For a cross-service defect, exercise the actual caller and response contract with external dependencies stubbed.
3. **Fix and validate.** Run the focused test, then the quick profile during iteration. Run the full profile before merging a change that spans repositories or modifies a shared contract.
4. **Close with evidence.** Require CI to pass on the PR head before merging. Record the regression, result, and merge commit in the tracker. Describe any runtime condition still unverified, such as real model quality or corpus freshness.

### Local AlphaSignal data readiness

```bash
python3 scripts/verify_signal_readiness.py AAPL MSFT JPM NVDA
```

This check opens the configured AlphaSignal SQLite database in read-only mode. It reports each ticker's latest eligible document, its age, and whether the data is fresh, stale, or absent. It exits with code 1 when a requested ticker lacks fresh evidence and code 2 when the inputs or database cannot be checked. Omit tickers to check the entire configured universe. Use `--as-of YYYY-MM-DD` for a historical check or `--database` to inspect a specific local snapshot.

Record readiness separately from code verification. This check establishes evidence availability and freshness for the specified database and date.

### Read-only paper check (`scripts/paper_readonly_check.py`)

A bounded, read-only session against the Alpaca **paper** account through the normal `run.py` entry point. It runs twice: once across the 09:35–09:59 ET daily decision, and again as a same-day restart. It also runs a market-data probe and prints a redacted summary.

**Safety controls:**
- **Paper only:** only a paper key (prefix `PK`) is accepted, and the run is pinned to `https://paper-api.alpaca.markets`.
- **Read-only:** `DRY_RUN=true` and `--dry-run` are set, and the transport refuses every non-GET request before it is sent.
- **Isolated:** a fresh run directory with no `.env`, a disposable `STATE_FILE`, and Telegram variables removed.
- **Bounded:** each session has a hard time limit, after which it is sent SIGTERM and then SIGKILL.

The output lists:
- Alpaca requests by method and path;
- refused mutation attempts, kept separate from "no attempt";
- the decision lines;
- the last completed bar against the latest trade.

It hides amounts, quantities, IDs and keys.

The summary includes each session's exit code and whether the deadline stopped it,
plus the probe outcome. The command exits with status 1 if a session exits with an
unexpected nonzero code, or if the probe fails, times out or cannot start. A deadline
stop by SIGTERM or SIGKILL is intentional and does not itself fail the check; this
does not assert graceful shutdown. Status 0 reports process execution only, not
successful scheduling, restart suppression or trading validation. Inspect the logged
decision evidence separately.

```bash
cd AlphaLive
python3 scripts/paper_readonly_check.py        # start at ~09:33 ET on a trading day; exits on its own (~10 min)
```

**Credentials:** `ALPACA_API_KEY`/`ALPACA_SECRET_KEY` from the shell, otherwise from `AlphaLive/.env` (`--env-file` to override). Only those two variables and the sentiment/feed settings are read.

**Options:**
- `--first-seconds` (default 480) and `--restart-seconds` (default 120) set the session lengths; each is capped at 1800.
- `--out-dir` sets where logs go (default: the system temp directory).

**Sentiment:** settings pass through unchanged. With sentiment enabled, `ALPHASIGNAL_URL` must be set, either in the env file or with `--alphasignal-url`; otherwise the run aborts before contacting Alpaca. At startup AlphaLive confirms that the URL identifies as AlphaSignal, and it exits on a different service before any broker call.

**Simulator mode** checks the mechanics with no credentials:
- `--simulator http://127.0.0.1:8765` runs the check against `tests/broker_sim/alpaca_sim.py`.
- Adding `--simulate-mutation-attempt` sets `DRY_RUN=false` with the guard still on, so an entry is attempted and refused. It is only allowed with `--simulator`.

---

## Known Limitations

- **No exercised paper-account runtime, Railway deployment, or long-duration unattended runtime; no real-money trading has ever been performed.** All reliability mechanisms are tested only against a mocked broker.
- **Submission intents are duplicate-resistant, not exactly-once.** An unavailable/unrecognized broker lookup quarantines the intent as `uncertain`, clearing only via reconciliation or operator action ([details](#durable-submission-intents-and-restart-reconciliation)).
- **Hosted persistence still requires a mounted volume**, `STATE_FILE` pointed at it, and `PERSISTENT_STORAGE=true`; the local default only helps local/dev, and an ephemeral hosted path triggers a startup warning.
- **A single in-process lock serializes `BotState` mutations**, not across processes; the dashboard only interacts through the shared state file.
- **No early-close-calendar awareness** in weekly scheduling, and **parity is incomplete**, not represented by an aggregate percentage ([details](#alphalab-compatibility-and-measured-parity)).
- **The dashboard cannot place orders** and is only as current as the shared state file and account it reads.
- **PDT rule is not tracked** (sub-$25k accounts must monitor Alpaca's own counter); **`configs/production/`** is a historical name, not a claim of production readiness.

---

## License

All rights reserved. Proprietary, original work; no license is granted for use, copying, or redistribution.

---

## Disclaimer

**Trading involves substantial risk of loss. Past performance does not guarantee future results.**

AlphaLive is provided "as is," without warranty of any kind. Nothing here claims production readiness, validated live trading, or continuous uptime. Test on paper before real funds, and monitor any deployment regularly.

**Use at your own risk.**
