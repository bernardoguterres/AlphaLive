# Overnight test log, 24 December 2026

- **Start:** 2026-12-24 01:42 UTC
- **Stop:** 2026-12-24 11:42 UTC
- **Status:** running
- **Next:** section A: check that `RiskManager` alerts reach Telegram (main.py builds it without a notifier), then a real 403 on a protective close, then state-save failures before a BUY.

Starting revisions: AlphaLab `ccd5e72`, AlphaLive `14c3862`, AlphaSignal `dcddc0b`.

## Baseline

| Suite | Result |
|---|---|
| AlphaLab backend | 824 passed |
| AlphaLab frontend | 100 passed; lint, typecheck and build pass |
| AlphaLive | 1247 passed |
| AlphaSignal | 500 passed |

## Fixed

1. **Duplicate live order after a lost response** (high, money). Alpaca accepts an order, the response is lost, and the retry with the same `client_order_id` is refused with 422. The bot recorded a rejection: the ledger showed 0 shares while the broker held 100, no stop loss covered them, and the next decision bought 100 more. A protective close could be sent twice the same way. Now any 403, 409 or 422 is checked against the broker by `client_order_id` first. Tests: `test_timeout_after_broker_accepts_yields_exactly_one_order`, `test_close_timeout_after_broker_accepts_sells_once`, `test_rejected_retry_does_not_disown_an_accepted_first_attempt`, `test_duplicate_refusal_with_failed_lookup_is_quarantined`. Commit `74ce67e`.
2. **PAPER label on the live endpoint** (high, money). `ALPACA_PAPER=false` without `--live` (via `python -m alphalive.main`), or a leftover live `ALPACA_BASE_URL`, reported PAPER while trading at `api.alpaca.markets`. Startup is now refused. `scripts/monthly_dca.py` treated `on`, an empty value and typos in `ALPACA_PAPER` as live, so it could have bought with real money. The dashboard ignored `ALPACA_BASE_URL`. Tests: `tests/test_broker_mode.py`. Commit `f5319c5`.
3. **Tests reached Telegram and Alpaca** (section C). The guard allowed loopback, where an environment proxy listens; child processes had no guard. Tests: `tests/test_network_guard.py`. Commit `9683faa`.

## Checked, no bug found

## Needs Bernardo

## Not verified

- Alpaca's real answer to a reused `client_order_id`. Third-party projects report 422; the fix handles 403, 409 and 422 alike.
- Anything at the real broker: fills, rejections, clock. Only the local simulator is used.
- Real Yahoo prices (yfinance is blocked here), SEC filings (403 without a contact header) and the AlphaSignal reranker weights.
