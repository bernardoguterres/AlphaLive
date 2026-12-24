# Overnight test log, 24 December 2026

- **Start:** 2026-12-24 01:42 UTC
- **Stop:** 2026-12-24 11:42 UTC
- **Status:** running
- **Next:** section B, AlphaLab rows B2, B4, B5, B6, B8, B14 and B19: recheck each by running it against current `alphalab`. Then resolve the second review of the order changes `d7e54b7`..`02ba72c` (sections A and C are otherwise done).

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

4. **A refused order counted as an unknown outcome** (medium). A 403 (no buying power, account blocked) blocked the ticker for 15 minutes, also for its stop. It is now recorded as a refusal; sells and closes are retried first. Commit `d7e54b7`.
5. **Alerts that were never delivered** (medium). `RiskManager` had no notifier, so its limit and breaker alerts went nowhere. Text containing `<` or `&` was refused by Telegram and dropped. Messages queued at shutdown were lost. Tests: `test_telegram_notifier.py`, `test_main_loop.py`. Commit `467ad8e`.
6. **Order recovery gaps** (high, money). Two threads closing one position both sold. A BUY went out even when its record could not be saved, so a restart would not know about it. A failed close reported success. Commit `b6a049c`.
7. **The Alpaca SDK hid a 504** (high, money). It resends on 504 by itself, so an accepted order could be recorded as rejected. Found by random fault injection. Test: `test_504_after_acceptance_is_not_hidden_by_the_sdk`. Commit `366bb9b`.
8. **Early re-buy after a restart** (high, money). After a stop, `bollinger_rsi_combo`, `trend_adaptive_rsi` and `greenblatt_weekly` must wait for their own exit. A restart forgot that: on generated prices 33 of 40 runs re-entered earlier than without a restart, now 0. The tracker listed only VWAP, which was already fixed. Test: `test_protective_shadow_survives_flat_ledger_restart`. Commit `0e517d1`.
9. **Exits lost after one failed request** (high, money). One failed data, account or position request at 09:35, or one refused SELL, ended the check for the day. A bearish cross signals on one bar only, so the position stayed open. The check is now repeated after 2, 4, 8 and 8 minutes. Tests: `test_signal_check_retry.py`. Commit `02ba72c`.
10. **One unpriced holding switched off every stop** (high, money). Alpaca sends null prices for a holding it cannot price. That failed the whole position list, even for a stock the bot does not manage. An error on one ticker also skipped the others. A latest price of 0 sold a healthy position and NaN disabled its stop. Tests: `test_holding_without_a_price_does_not_disable_other_stops`, `test_error_on_one_position_does_not_disable_other_stops`, `test_get_current_price_rejects_unusable_price`. Commit `49a3ef9` (it also contains the 0/NaN price fix, which its message does not mention).
11. **No reason in the message of a late protective close** (low). Commit `526535c`.
12. **Weekly strategies a day late after a Friday holiday** (medium). Monday's check failed as "10.4 days old". It would have happened on 28 December 2026 and 4 January 2027. Tests: `test_monday_after_friday_holiday_uses_that_completed_week`. Commit `da896a3`.
13. **A lost state file meant a blank start** (medium). The backup next to it was ignored, which dropped the operator's pause, today's losses and trailing highs. Commit `b448878`.
14. **No alert when a daily loss limit stops trading** (medium). Commit `dbc6a48`.

## Checked, no bug found

- Order lifecycle under random faults (delays, lost responses, 4xx/5xx, garbled answers, partial fills, cancels, restarts): 818 runs, and 533 runs with a concurrent sync thread, without a violation.
- Splits 4:1, 1:10 and 3:2 on a held position: ledger, entry and trailing high are rescaled, no false exit.
- Damaged state file (empty, truncated, not an object): restored from the backup, or startup refused with `PERSISTENT_STORAGE=true` and no backup.
- Two daily-bar cases around holidays: the newest completed session is used.
- Minimum hold of `greenblatt_weekly` (tracker X3): already fixed, it counts calendar weeks.

## Needs Bernardo

1. **The daily loss limit counts realised losses only.** With an open loss of 7% and a 5% limit, new entries are still allowed. Options: (a) keep it, the stops cover open losses; (b) also block entries when the account is down by the limit since the morning. Recommendation: (b), because it only blocks entries.
2. **A move of more than 20% skips the signal check for the day, sells included.** Bars are already split-adjusted, so a real crash is the likelier cause, and a one-bar exit is lost. Stops still work. Options: (a) keep it; (b) skip entries only. Recommendation: (b).

## Not verified

- Alpaca's real answer to a reused `client_order_id`. Third-party projects report 422; the fix handles 403, 409 and 422 alike.
- **Whether Alpaca's 15Min and 1Hour bars contain pre-market and after-hours trades.** Its documentation is blocked here. The code assumes 26 and 6 regular bars a day and does not filter. If they are included, RSI and Bollinger values of the three intraday production configs mix sessions. AlphaLab has no intraday interval, so these configs have no backtest from it either. Check with `scripts/paper_readonly_check.py` before using them.
- Known remainder in order recovery: if Alpaca keeps answering 404 for an order it accepted, for longer than the next decision takes, the ledger can end up wrong. The 30-minute reconciliation then stops trading. Seen only with injected false 404s.
- Anything at the real broker: fills, rejections, clock. Only the local simulator is used.
- Real Yahoo prices (yfinance is blocked here), SEC filings (403 without a contact header) and the AlphaSignal reranker weights.
