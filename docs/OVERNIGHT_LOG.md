# Overnight test log, 24 December 2026

- **Start:** 2026-12-24 01:42 UTC
- **Stop:** 2026-12-24 11:42 UTC
- **Status:** finished at 11:35 UTC (cut off by the usage limit from 04:45 to 05:42 and from 09:37 to 10:42 UTC)
- **Next:** nothing is half done. To go on: compare a week on the paper account with AlphaLab, decide the points under "Needs Bernardo", finish the mutation run of `order_manager.py` from line 1,328.

## Final report

**Is it safe on a paper account? Yes for the daily and weekly strategies.** The fixes below were merged into `main` on 24 December. In the last full runs against the local simulator, with hard kills and outages, there was no double order, no short position and no lasting difference between the bot's books and the broker's. Not yet for real money, for three reasons:

- Nothing has run against Alpaca itself, only against the simulator. The paper account is the test that is missing.
- Every independent review still found faults, up to the last hours. Some were in fixes made the same night (items 50, 51, 58, 74, 84, 93, 107 to 111 and 114). They are fixed, but rare ones are probably left. The last two fixes (114 and 115) were checked with the reviewer's own examples and new tests, not by another review.
- The hourly and 15-minute configs need one check first: whether Alpaca's bars contain pre-market trades (see "Not verified").

### Fixed, by money and risk

1. **Double or unrecorded orders** when Alpaca's answer was lost, late or misleading, or two parts of the bot acted at once: 1, 6, 7, 15, 33, 48.
2. **Stops that were not watched**: one odd or unpriced holding, a restart at the open, one stock without prices, or AlphaSignal being offline switched them off, mostly for every position at once: 10, 35, 57, 83, 100, 102, 106.
3. **Exits that never happened** after one failed request, a day offline or an entry still open: 9, 16, 34, 72, 73, 94, 95, 96, 101, 114.
4. **Wrong entries**: buying back too early after a restart, deciding on an old bar, and the bear market filter, which did nothing in five strategies: 8, 47, 56, 104.
5. **Live orders labelled PAPER**, if the live address or `ALPACA_PAPER=false` was set without `--live`: 2.
6. **Telegram control**: `/close_all` left a buy open, hours-old commands were carried out after a restart, `/pause` could be refused: 40, 41, 43, 59.
7. **State and accounting**: loss of the state file in a power cut, daily loss counters, splits, a broken price: 74, 88, 91, 92, 107, 115.
8. **AlphaSignal** missed every filing published after its start, and could hang: 64, 65, 85.
9. **AlphaLab and the screens**: unchecked parameters, settings that never trade, the price cache, wrong labels: 19, 20, 46, 62, 63, 68.

### Decisions for you

Eight, under "Needs Bernardo". Most important: the daily loss limit ignores open losses (1), a move of more than 20% also skips sells (2), and live skips entries in a bear market that the backtest takes (5).

### Tests

| Suite | Baseline | End of the night | After removing duplicates |
|---|---|---|---|
| AlphaLab backend | 824 | 993 passed | 558 passed |
| AlphaLab frontend | 100 | 103 passed; lint, typecheck and build pass | unchanged |
| AlphaLive | 1247 | 1760 passed | 998 passed |
| AlphaSignal | 500 | 530 passed | 336 passed |

No test is skipped. `verify_ecosystem.py quick` passes all 7 parts. Author and committer of every commit is Bernardo Guterres.

**How the duplicates were found.** For every test, the lines and branches it runs were recorded, and the smallest set with the same coverage was chosen. Then 5,258 deliberate errors were planted, and 1,352 pieces of earlier source changes were undone one at a time. Where only a removed test noticed, it was kept. About 100 more were kept by hand, because they stand for a whole situation that one changed line does not imitate: a crash between an order and its answer, a pause that must not stop sells, prices from the future. Coverage inside functions is unchanged. In AlphaLive and AlphaLab the deliberate errors were a random sample, so a few removed tests may still have caught something that no other test does. Some tests named below were removed as duplicates.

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

15. **A live order disowned after an unrelated answer** (high, money). When the first answer to an order was lost and a retry got a 401 or 404, the order was booked as rejected although it was live at the broker. A 408 had the same effect. Now such an order stays "unknown" and is looked up. Test: `test_lost_order_is_recovered_whatever_the_answers_in_between`. Commit `4f0250c`.
16. **A sell decision could still be lost** (high, money). My first version of the retry (item 9) gave up after four attempts, never repeated a SELL that was accepted and then cancelled, and could skip the next bar. A sell decision is now saved with the state and carried out until the position is gone, with alerts at the first and fourth attempt. Tests: `test_signal_check_retry.py`. Commit `7f9e61d`.
17. **A stale re-entry block without a position** (low). A state file written by an older version could block entries of a stateful strategy. Commit `f8c41ee`.
18. **A test that depended on machine speed** (tests only). With worker threads delayed by 30 ms, 21 tests in `test_main_helpers.py` failed. Commit `eed8acc`.

AlphaLab:

19. **Strategy parameters were not checked** (medium). Strings, NaN, negative windows and booleans gave a 500 or, worse, a normal-looking result. 57 parameters × 13 bad values: no 500 and no silent acceptance left. Commit `dd222eb`.
20. **A parameter that did nothing** (medium). `rsi_simple` ignored its RSI period, so every "optimised" period was the 14-day one. `trend_adaptive_rsi` refused most trend windows. Commit `ae33d1d`.
21. **Tickers, dates and capital unchecked on some endpoints** (low). Includes tracker B23: `BRK-B` and `^GSPC` are now accepted. Commit `0ebd67a`.
22. **Open position missing from the trade figures** (tracker B8). Win rate and profit factor cover closed trades only; the number of open positions and their result are now reported next to them. Commit `ce2ef84`.
23. **No warning for a run that is too short** (tracker B5, remainder). MA 50/200 on 65 bars returned 0 trades and 0% as if tested. Commit `dcb0105`.
24. **Missing prices scored as 100% quality** (low). Commit `0b2e2a3`.
25. **Backtest results kept in memory without limit** (tracker B22). Now the 100 most recent. Commit `0dfc3ad`.
26. **A test read the developer's Alpaca keys** (tests only). Commit `cfb528c`.

27. **Deleting saved runs** (tracker B16). Fifteen ten-year runs fill the browser's storage and there was no way to remove one. AlphaLab `9b480b3`.
28. **Changed switches missing from the parameter summary** (tracker B26, low). AlphaLab `cd642a6`.

AlphaSignal:

29. **Silent ingestion failures** (tracker S9, medium). An unreachable feed or an SEC 403 looked like "no news". They are now reported per source. `8cc9d57`.
30. **The service did not start while the SEC was unreachable** (medium). `d447611`.
31. **500 instead of 401 for a key with non-ASCII characters**, and for two malformed model answers (low). `36bea22`.
32. **nDCG rewarded returning fewer results** (tracker S12, low). `9321502`.

AlphaLive, after the third review and section B:

33. **Two sell orders at once** (high, money). A SELL whose answer was lost was not looked up before the stop-loss sent its own; a resting limit SELL kept a stop-loss waiting. The first order is now found, cancelled and replaced. Also: a position that lags behind a cancelled close no longer locks the ticker, and a failing exit alerts once an hour instead of every five minutes. `b4bff21`.
34. **A sell decided while the entry was still open was lost** (high, money). So was one given while a stop order was working that then died. `9d12a3d`.
35. **A holding the Alpaca SDK cannot parse switched off every stop** (high, money). `82a85a7`.
36. **Limit prices with too many decimals** (medium). Alpaca refuses them. `4a326dd`.
37. **A slow or repeated check could swallow the next one** (medium). `533db0f`.
38. **The backup of a state file from a newer build was accepted** (low). `ef97f2e`.
39. **Sentiment requests without a total time limit, and impossible scores accepted** (medium). `01d38b8`.
40. **`/close_all` left a buy order open** (high, money). It reported nothing to close, or everything closed, while a resting BUY could still fill. Such orders are now listed and cancelled first. `d6d3957`.
41. **Hours-old `/close_all` and `/resume` carried out after a restart** (high, money). Telegram keeps messages for a day. Requests older than five minutes are now refused with a message; `/pause` always counts. `bb099d7`.
42. **`/status` said "Trading Paused: No" while trading was stopped** (medium) by `TRADING_PAUSED`, a circuit breaker, degraded mode or the daily loss limit. `/resume` said "Trading Resumed" with the dashboard kill switch on. `ce4a926`.
43. **`/pause` could be refused by the command rate limit** (medium), and was unknown when sent in a group as `/pause@botname`. `1ff6b81`.
44. **Fractional positions shown as 0 shares** (tracker L6, low). `8b414ba`.
45. **Helper scripts** (tracker L14, L15, low). `live_signal_monitor.py` used other bars and other rules than the bot; it now asks the bot's own engine. `analyze_logs.py` never found a trade and counted HOLD twice. `7c756a5`, `fe3e3d9`, `7c8240d`.
46. **Dashboard pause and halt labels** (tracker, medium). It said "active" while the daily loss halt, the circuit breaker, the environment pause or the Telegram pause stopped trading, and "No open positions" when Alpaca did not answer. `553032a`, `d2e307a`. Tests: `tests/test_dashboard_risk_panel.py`.
47. **The bear market filter never worked for five strategies** (high, signals). It is documented as on by default, but it needs 221 bars and every live check loaded 200. Only the MA crossover loaded more. In simulated markets it now takes away 6 to 19 of the 28 to 49 entries each strategy made before. Strategies with long periods (trend SMA 200, breakout 200, RSI 50 and more) never warmed up or saw other values than the backtest: 10 of 12 such settings differed, now none. See "Needs Bernardo" 5. `ac403ff`. Tests: `tests/test_signal_history.py`.
48. **The same shares could be sold twice** (high, money). After a strategy's sell filled, the stop-loss or `/close_all` took its size from Alpaca's position, which can still show the old quantity: 38 of 250 runs with two threads sent such an order, now 0 of 416. On an account that allows it this opens a short position. Also: `/close_all` during a limit sell that was still being sent, and in the moment between a cancelled close and its confirmed rest. `313a23e`, `8ebcc48`.
49. **A position that could not be sold was not reported** (high). With a close that Alpaca no longer knew, or one in the status `suspended`, `stopped` or `done_for_day`, the price was below the stop for two hours without an order or a message. It is now reported after 3 minutes and then hourly. The alert for a failed close is repeated for a new position or another error, and the text about a locked ticker names the step that really ends the lock. `8ebcc48`.
50. **An hourly or 15-minute bar could be checked twice** (medium, caused by `533db0f` tonight), 12 of 186 hourly bars in the test, and a check could buy back right after a stop-loss. A bar missed because the loop was busy is now checked late instead of never: with 12 hourly strategies the last ones got 0 of 6 checks, now 6 of 6. `4fae45d`.
51. **A stored sell could sell other shares** (medium, caused by `9d12a3d` tonight). The entry never filled, 500 shares bought by hand were sold. A dry run also deleted the stored sell of a live run. `4fae45d`.
52. **Minimum hold forgotten after a stop** (low). `greenblatt_weekly` with an optional exit bought again earlier than its backtest. `bbc163f`.
53. **Damaged state files** (low). A `schema_version` that is not a number ended the start with a TypeError instead of using the backup. `305cec8`.
54. **Position answers with absent fields** (low) made every position unreadable, and with it every stop. `7aa17b7`.
55. **Replay mode** (medium, no orders). It fed daily bars to weekly strategies, used prices that were not adjusted for splits, bought back at the price of a stop, kept positions it never got, and counted open trades as losses. `d4376c4`. Tests: `tests/test_replay_live_rules.py`.
56. **Signals decided on yesterday's or the last hour's bar** (high, money). When Alpaca delivers the newest bar a few seconds late, or a cached answer was still valid, the check used the bar before it and the newest one was never looked at. Daily, hourly and 15-minute checks now wait for the expected bar and, if it never comes, decide on the older one (with an alert for daily strategies). With bars 5 or 15 seconds late, 38 and 118 of 240 checks used the wrong bar before; now 0. A start in the five minutes before a bar ended missed its SELL in 12 of 12 cases; now 0. Tests: `test_signal_check_retry.py`. `10c801e`.
57. **Stop-loss held up without a word** (medium, money). If an entry order was partly filled and could not be cancelled, the stop waited for it for hours and nobody was told. Test: `test_stop_loss_held_up_by_a_stuck_entry_order_is_reported`. `01dae9e`.
58. **Position without an average price** (medium, caused by `7aa17b7` tonight for the first point). It ended the process on every restart, the stop-loss was not checked although the entry was on record, and the drift halt failed while writing its own message. Tests: `test_startup_with_an_unknown_position_without_an_entry_price`, `test_stop_loss_uses_the_recorded_entry_when_the_broker_sends_none`, `test_drift_halts_when_the_position_has_no_entry_price`. `01dae9e`.
59. **`/close_all`** (medium). It said "Positions Closed" while shares bought a moment ago were held (Alpaca's list lagged). A request read more than a minute late asked for a confirmation it then refused (caused by `bb099d7` tonight). Ten queued `/status` messages blocked it. `0ba418d`, `9be1f84`.
60. **`/status` and `/resume` did not match what a BUY would meet** (low). "No" with the daily loss limit already reached or a ticker locked by an unclear order; "Yes" for a halt of the day before. A dry run was shown as paper trading. `addf05d`.
61. **Too little history for long holding limits** (low; the shipped configs are not affected). With a holding limit of 250 bars the SELL was missed. `82df874`.
62. **AlphaLab recommended settings that never trade** (medium). The optimizer ranks by Sharpe ratio, and 0 for no trades beat every losing setting. `e0815b5`.
63. **AlphaLab's price cache failed under parallel requests** (medium). Two requests writing its index at the same moment lost entries or raised errors; an interrupted save made the cache unreadable. `60f0f04`.
64. **AlphaSignal missed every filing published after it was started** (high). The SEC library fixes its end date when it is imported. A server that ran for weeks reported "completed" and never saw a new 10-Q. Skipped filings are now reported too. `1141cb1`.
65. **News dated in the future** (medium) counted as today's news on a later day. `b7d7f53`.
66. **Citations** (low). Only `[Source 1]` was understood. `[Source 1, 3]`, `[Sources 1 and 2]` or `(source 2)` kept the model's numbers while the list was numbered anew, so they led to another document. `ac9998a`.
67. **Nothing showed that the bot had stopped** (medium). With the process gone or its loop stuck, every stop-loss is off, yet the dashboard looked the same and the health endpoint always said `"status": "ok"`. The loop now leaves a sign of life on every pass; the dashboard shows "Bot not running?" after 10 minutes in market hours (45 otherwise) and the health endpoint says `stalled`. The page's "Morning check" was never filled in either. Tests: `test_a_bot_that_stopped_is_shown`, `test_every_pass_leaves_a_sign_of_life`. `7ada5b3`.
68. **Any website could clear the kill switch** (medium). The browser sends the saved dashboard password along by itself, so a page open in another tab could press "Resume trading" and read the account feed. Tests: `test_dashboard_ws_auth.py`. `1ebc5a1`.
69. **Daily summary** (low). A day whose only trade was a stop-loss said "Trades: 0", the win rate covered all days since the last restart, a restart forgot the trades of the day and sent the summary again, and a holiday showed "Start Equity: $0.00". Test: `test_daily_summary_counts_stops_and_survives_a_restart`. `27c5b6b`, `7ada5b3`.
70. **Example settings** (medium). `.env.example` put the bot's memory of positions and orders into `/tmp`, which is emptied at a reboot, and sent a comment as the AlphaSignal key. AlphaLab's documented command for loading its file stopped halfway. AlphaLab's images could contain a local `.env`. Test: `test_example_env_file_loads_as_intended`. AlphaLive `1aa0519`, AlphaLab `883f2eb`.
71. **axios** in AlphaLab's frontend updated for a published advisory. `9707570`.
72. **An exit that fell on a day the bot was off never came** (high, money). A daily strategy is judged once, between 09:35 and 09:59, and most strategies report an exit only on the bar it falls on. If the bot was down in that window, or every attempt failed, the position stayed open until the next complete trade. Measured on real prices of 8 shares with the default settings: 39 such exits in four strategies were made up for after a median of 118 to 359 trading days, 14 never within the data. The bars that were missed are now judged first, oldest to newest, and an exit among them is sold at the next check; all 36 repeated cases sell on the next bar. A missed buy is not made up for. Tests: `test_missed_bars.py`. `9c6c70a`.
73. **The holding limit of `rsi_mean_reversion` could fail to apply** (medium, money). With long limits the window of bars can tell another story than the real entry, and the limit's exit was lost (5 of 7 cases with 250 days; none with the default 40). It is now also counted from the real entry. `9c6c70a`.
74. **A healthy position could be sold after a split** (medium, money; introduced tonight by `01dae9e`, found in review). When Alpaca sends no entry price, the recorded one is now used only if the share count is unchanged. `c8c40de`.
75. **One slow pass could swallow the decision of the day** while the bot waited for a late price bar, without a message. `c8c40de`.
76. **`/status` said trading was on** although one strategy had reached its own daily loss limit. `c8c40de`.
77. **A close ordered in the evening was in no daily summary**; it now counts on the day it is filled. `c8c40de`.
78. **Dashboard behind a proxy** that changes the host name: pause and resume were refused after `1ebc5a1`. `c8c40de`.
79. **Nobody was told when AlphaSignal was down** (medium). A buy signal was dropped, or sent without the sentiment check, and only the log file said so. Each case now sends a message. `d2f9d71`.
80. **Messages about sales that did not happen** (low): "Closed" for a position sold by hand or in a dry run, a wrong waiting time, "below peak 0.00". `ba6099c`.
81. **AlphaLab left out the last requested day** (low), and refused good price bars because of rounding in the 15th digit. `7fea345`.
82. **AlphaLab counted days without a position as a losing streak** (low). `763532b`.
83. **A position without a strategy had no stop, and only the log file said so** (medium, money). Taking a ticker out of the configuration while its shares are held leaves them unguarded. The start now sends a message that names them. `a3e9fb5`.
84. **Faults in the new handling of missed bars** (medium to high, money; introduced tonight by `9c6c70a`, found by the seventh independent review). It could sell a position for a signal from before its purchase; sell a rising `greenblatt_weekly` position, because an old close was compared with today's high; buy more shares on top of a held position; forget a missed exit when the newest bar was a gap of more than 20%; and count the holding limit from an entry that was sold and bought again. One bar that always failed blocked every later sell. All of the reviewer's cases now end correctly, and in random outages over seven strategies nothing was sold wrongly and no position was kept that the undisturbed bot had sold. Tests: `test_missed_bars.py`. `3c2baa2`.
85. **A stuck connection to the model could block AlphaSignal for up to 90 minutes** (medium). The library waits ten minutes per attempt and tries three times, and the embedder has three attempts of its own. One attempt now ends after a minute. Test: `test_model_timeout.py`. AlphaSignal `fc6a0a8`.
86. **Dashboard controls**: a request the browser marks as coming from another site is refused even if the names match, and two proxies in a row work. `a1752cf`.
87. **Documentation**: the exits of three strategies were described wrongly in both repositories. AlphaLive `cb34191`, AlphaLab `5f4e607`.
88. **A power cut could lose or empty the state file** (medium, money). The record of an order counts as safe before the order is sent, but it was never forced to disk; after a power cut the order could be unknown and be bought again, or the bot could refuse to start. Now it is written to disk first, which takes 0.2 milliseconds. Tests: `test_state_is_on_disk_before_it_replaces_the_old_one`, `test_state_that_cannot_reach_the_disk_is_not_saved`. `98d6837`.
89. **A new strategy inherited the memory of the old one** (low). After a ticker was switched to another strategy, the new one could wait for the exit of a position it never had, and not buy, or use the old one's highest price. Tests: `test_new_strategy_does_not_inherit_the_wait_of_the_old_one`, `test_new_strategy_takes_over_a_held_position_from_the_ledger`. `f5a4c26`.
90. **The dashboard's buttons depended on another website** (medium). It loaded Chart.js and Alpine from jsdelivr; without that site the page had no Pause button, and a changed file there could have pressed it. Both files, in the same versions, now come from the dashboard itself. Checked in a browser without access to that site. Test: `test_dashboard_page_files.py`. `a8a24c6`.
91. **A broken price from the broker could sell a healthy position** (medium, money). A price of 0, below 0 or "not a number" in Alpaca's list of positions triggered the stop-loss, or switched it off. Such a price is now treated as missing: the live quote is used, or an alert is sent. Test: `test_unusable_price_from_the_broker_sells_nothing`. `5a514ea`.
92. **One broken price bar changed decisions for weeks** (medium, money). AlphaLive passed bars with a price of 0 to the strategies: in 2,800 comparisons 12 sells and 39 buys disappeared, and 7 buys were made up. In AlphaLab a low of 0 set off a stop-loss that never happened and moved a result by up to 3.5 percentage points, without a warning. AlphaLive now leaves the bar out, AlphaLab treats the price as missing and says so. Tests: `test_bar_with_an_impossible_price_is_left_out`, `test_impossible_price_is_treated_as_missing`. `dfd13a0`, AlphaLab `253f498`.
93. **A purchase booked late hid the sells before it** (high, money; my own mistake in `3c2baa2`, never on `main`). If the bot died between a BUY and its fill and was off for days, the position was dated on the day of its return, and the exits missed meanwhile were ignored. It now dates from the decision to buy. Test: `test_purchase_booked_after_an_outage_dates_from_its_decision`. `b0803b6`.
94. **Exits older than the loaded bars were lost without an alert** (high, money). A check loads 6 trading days of 15-minute bars, 24 of hourly and 221 of daily ones. After a longer outage with an open position, up to 500 missed bars are now loaded and judged; beyond that an alert is sent. Test: `test_exit_older_than_the_loaded_bars_is_found`. `e02b7d5`.
95. **Trouble with an old bar blocked every new decision** (medium, money). If judging a missed bar timed out, or the longer download failed, the newest bar was not judged either, day after day. On the last attempt of the morning it is now judged without the old ones, and an alert says which bars were not checked. Test: `test_trouble_with_missed_bars_does_not_block_the_newest_one`. `e02b7d5`.
96. **A short answer of the data feed lost a missed exit** (medium, money). The missed bars counted as done although there were too few bars to judge them. Now they are tried again. Test: `test_missed_bar_without_enough_history_is_repeated`. `e02b7d5`.
97. **A position was kept without the entry checks** (medium, money). With a missed exit and a new BUY on the newest bar the position is kept, but the sentiment gate, the pause and the loss limits were not asked. If they refuse the entry, the exit is now carried out. Test: `test_position_is_kept_only_if_the_new_entry_is_allowed`. `e02b7d5`.
98. **Three smaller gaps in the time held** (low). A split forgot that the strategy had sold and bought again, the minimum hold of `greenblatt_weekly` counted from the first entry, and a missed exit during a stop's sale was forgotten. Tests: `test_split_does_not_forget_that_the_strategy_bought_again`, `test_minimum_hold_counts_from_the_new_entry`, `test_missed_exit_during_the_sale_by_a_stop_is_remembered`. `b0803b6`, `e02b7d5`.
99. **A position without a strategy could not be closed properly** (medium). After `/close_all` had sold it, the ledger kept it and its order for ever, and every start asked to sell it again. Such orders are now followed up. Test: `test_sale_of_a_position_without_a_strategy_is_followed_up`. `4741288`.
100. **A restart at the open left the whole bot off until 10:00** (high, money). This concerns any bot with an hourly or 15-minute strategy. The night counted as delay, so until the first bar of the day had ended every start stopped with "Startup failed: stale data", and no stop of any position was watched. Six strategies, one crash at 09:31 a day: 37 refused starts in four days, now 0. Only trading time counts now, with the early closes of the exchange. Test: `test_last_bar_of_the_session_before_is_current_at_the_open`. `5fb5a1c`
101. **Signals on the last bar of the day were lost** (high, money, same cause). At 09:30 the 15-minute check refused yesterday's last bar, and the hourly check did not run at all. An exit came one bar late, a buy never, and every 15-minute strategy sent four false alerts each morning (160 in ten days). These bars are now judged at 09:35. Test: `test_last_bar_of_the_day_is_decided_on_at_the_next_open`. `5fb5a1c`, `3acaca6`
102. **One stock without new prices kept the bot from starting** (high, money). A trading halt of one stock during a restart left all other positions without their stops. With an open position the bot now starts and says so; that stock still gets no signal check until its data is current. Without positions it still refuses. Test: `test_stale_data_of_one_stock_does_not_leave_positions_without_stops`. `5fb5a1c`
103. **After a restart in the middle of a bar the finished bar waited for the next one** (medium). An exit came up to an hour late and a buy was lost. Test: `test_restart_in_the_middle_of_a_bar_checks_only_what_is_new`. `5fb5a1c`
104. **A bar could be decided on twice** (medium). If the newest bar never came, the one before it was used again although its signal had been carried out, so a stopped position could be bought back. Test: `test_bar_that_was_judged_before_is_not_judged_again`. `5fb5a1c`
105. **False "position drift" stopped all entries** (medium). When the last failed request of a broker outage was the lookup of a sell, the shares it had just sold counted as drift, and entries stayed off until `TRADING_PAUSED` was changed by hand. A recent order that could not be read now waits for the next pass; unexplained differences still halt at once. Test: `test_failed_order_lookup_is_no_position_drift`. `5bc132b`

`c8c40de` holds five fixes although its message names one: an earlier commit was refused, and its changes went along with the next one. I do not rewrite pushed history.

**Mistakes made tonight and undone:** (1) A test of the AlphaLab API overwrote your notification settings (`alphalab/backend/configs/app_settings.json`), and the file went out with `e0815b5`. `5fd9472` restores it exactly. No secret was involved. (2) From 07:08 to 07:29 UTC `/dev/null` of the test machine was an ordinary file, because I named it as the output of a tool that replaces its output file. Git then failed now and then, which showed up as one failing test. It is a device again, the three repositories are intact, and the affected tests pass. Only the test machine was concerned.
106. **Another answer at the AlphaSignal address kept the bot from starting** (high, money). While AlphaSignal is not deployed, its host answers with a 404 page. The bot took that for a wrong address and ended at every start, so open positions had no stops. With an open position it now starts, sends an alert and blocks every entry; without positions it still refuses to start. Test: `test_wrong_alphasignal_answer_does_not_leave_positions_without_stops`. `95fe229`
107. **Selling a ticker without a strategy replaced the risk counters of another one** (high, money, caused tonight by `4741288`). `/close_all` of such a position was booked over the first strategy: its daily loss of $50 became a gain of $5 and it could buy again, or the other way round. Test: `test_sale_without_a_strategy_leaves_the_counters_of_the_first_one`. `48eca6d`
108. **A damaged time in the state file switched off every stop** (high, very unlikely, caused tonight by `5fb5a1c`). An unreadable "last judged bar" raised on every pass of the main loop, before the stops were checked. Test: `test_damaged_time_of_the_last_bar_does_not_stop_the_checks`. `05af839`
109. **Intraday buys at 09:30 were sized on yesterday's price, and a restart after the open judged yesterday's last bar twice** (medium, money, caused tonight by `5fb5a1c`). A stock that opened 30% higher gave a position of 13% with a limit of 10%; without a cooldown a stopped position was bought back. The first check of the day is now at 09:35, as for daily strategies, and an intraday bar is judged once. Tests: `test_last_bar_of_the_day_is_decided_on_at_the_next_open`, `test_restart_after_the_open_does_not_judge_the_last_bar_again`. `3acaca6`
110. **A failed check could sell a position that should be kept** (medium, money, caused tonight by `b0803b6`). It had already moved the start of the time held, and the next attempt then missed the strategy's own exit and new entry (`greenblatt_weekly`). Test: `test_failed_attempt_does_not_move_the_start_of_the_time_held`. `c908cf5`
111. **A 15-minute strategy could stop deciding for good** (medium, caused tonight by `e02b7d5`). With missed bars that cannot be judged, each new bar began a new count and the last attempt, which leaves them out, never came. Test: `test_last_attempt_for_a_bar_is_the_last_before_the_next_one`. `1451942`
112. **A dry run used up the exits of the live bot** (medium). After one day with `DRY_RUN=true` on the same state file, the live bot kept a position the strategy had sold that day. Test: `test_dry_run_leaves_the_missed_bars_for_the_live_bot`. `b6f2d79`
113. **An old refused sell went out after the strategy had bought again** (low). Test: `test_kept_position_has_no_sell_waiting_any_more`. `56d3305`
114. **An intraday exit was given up after one failed request** (medium, money, partly caused tonight by `1451942`). This happened after a restart in the last two minutes before the next bar, and after waiting for a late price bar, because the waits counted as failed attempts. The very first check of an intraday strategy also skipped yesterday's last bar. Tests: `test_first_attempt_just_before_the_next_bar_keeps_a_missed_exit`, `test_waiting_for_a_late_bar_does_not_use_up_the_attempts`, `test_very_first_intraday_check_uses_the_last_bar_of_yesterday`. `040e741`
115. **Losses of a ticker without a strategy did not count towards the portfolio's daily loss limit** (medium). Test: `test_loss_without_a_strategy_counts_towards_the_portfolio_limit`. `3691590`

## Checked, no bug found

- **Cross-repo parity** (section D). Random bars and random valid settings through AlphaLab's real backtest and export, then through AlphaLive's engine, risk rules and rolling window, comparing date, side, size, price and reason of every trade: 212 runs with 2,929 trades over all seven exportable strategies, 195 runs (2,349 trades) with missing bars, 10–18% gaps and flat stretches, and 48 runs with long indicator periods. No difference with the bear market filter off (it exists only in AlphaLive).
- Independent review of the exit code: 804 sessions with crashes inside broker calls, 1,995 runs with order faults, 403 simulated days. Its findings are items 48 to 51, 53 and 54.
- `greenblatt_weekly` on daily bars is refused when the config is loaded (`alphalive/config.py`), whatever the file came from.
- Sentiment per ticker, evidence check, malformed answers and weighting (tracker S3–S6): rerun on the real app with a stubbed model. The aggregate equals the hand calculation.
- Two processes ingesting at once (tracker S10): 13 rounds with 4 processes and 21 kills, no difference between SQLite and the vectors.

- Order lifecycle under random faults (delays, lost responses, 4xx/5xx, garbled answers, partial fills, cancels, restarts): 818 runs, and 533 runs with a concurrent sync thread, without a violation.
- Splits 4:1, 1:10 and 3:2 on a held position: ledger, entry and trailing high are rescaled, no false exit.
- Damaged state file (empty, truncated, not an object): restored from the backup, or startup refused with `PERSISTENT_STORAGE=true` and no backup.
- Two daily-bar cases around holidays: the newest completed session is used.
- After the changes above: 1,425 more order-fault runs and 247 simulated trading sessions with faults and restarts, without a duplicate buy, a short, a ledger difference or an unsold position.
- AlphaLab single run, compare, batch and optimizer give identical returns and trade counts for all 9 strategies with the same settings (tracker B2, B6, B19).
- VWAP reversion opens no longs from "exit short" (B4), one failed Yahoo request does not blacklist a ticker (B14), settings refuse `text/plain` (B21), the data page reports the dates really covered (B25), bar interval reaches the request (B18).
- AlphaLab's tests make no outside connection (run behind a recording proxy).
- Minimum hold of `greenblatt_weekly` (tracker X3): already fixed, it counts calendar weeks.

- **Look-ahead in AlphaLab** (section E). Cutting off the future must not change the past: 566 runs with 2,264 cuts over all 9 strategies, from raw (also dirty) bars to trades, without a difference. A strategy with a deliberate look-ahead is detected by the same test.
- **Metrics by hand** (section E). Return, Sharpe, Sortino, Calmar, drawdown, win rate, profit factor, exposure, monthly returns, benchmark, beta and costs recomputed from the trades and prices in 624 runs. Only rounding differs.
- Walk-forward selection uses the training part only; prices are adjusted for splits and dividends throughout; cooldown after a protective exit is the same in both repositories.
- AlphaLab API: 4,300 random and malformed requests over 10 endpoints, no server error and no NaN or infinity in an answer.
- Fifth independent review (orders, exits, Telegram): 233 crash runs, 359 simulated days, 163 runs with parallel threads and 270 `/close_all` combinations without an oversell, a double buy or a deadlock. Its findings are items 56 to 61.

- **The three applications together** (section G). Real AlphaLab API, export of six strategies, real AlphaLive process on the simulator with a virtual clock, real AlphaSignal application with a stubbed model, synthetic prices; 15 calendar days each, with the 3 July early close and the 4 July holiday. The ledger equalled the broker at the end of every run, no order was left open and no invariant was broken.
  - Two undisturbed runs, and one with 58 hard kills at random moments: every trade equals AlphaLab's backtest except two. In those, AlphaLab was waiting after a stop-loss from before the start, which a fresh start cannot know (see known limits).
  - One with 61 broker outages of 1 to 15 minutes: same result, one such case.
  - One with AlphaSignal: three entries blocked, four allowed. All seven scores equal a recomputation from the news items. One stop was hit in the backtest only: slippage put its level 4 cents higher, and the day's low lay in between.
  - Four more runs with AlphaSignal: 29 hard kills, broker outages, and AlphaSignal itself down on four days with fail policy "closed" and with "open". No violation; every gate decision equals a recomputation, and the fail policy did what it says.
- **Real prices** (section D). Yahoo's daily prices 2015 to 2024 of 8 shares, fetched by AlphaLab's own code: 2,516 bars each. 59 runs with 1,479 trades are the same in AlphaLab and AlphaLive.
- **AlphaLab in a browser** (section H). Every screen, tab and button, with real prices: single run, export, batch, walk-forward, heatmap, compare, saved runs, data and settings. One run was recomputed by hand to the cent, the downloaded export loads in AlphaLive, and wrong input is refused with a readable message.
- **The bot off for the morning** (section G). The three applications together again, with the bot killed at the opening on 20 mornings and back at about 10:25. No invariant broken, ledger equal to the broker. A missed exit was sold at the next check. The remaining differences from AlphaLab are missed buys, which are not made up for, and exits that a later morning off, a take-profit or the end of the test came before.
- **Change of version with a position held** (section A). The bot on `main` was replaced by tonight's version in the middle of a simulated month, and the other way round, with 62 and 73 hard kills. Nothing was broken, and after the upgrade every trade equals AlphaLab's. After going back to `main` one of its fixed bugs returned (item 8), as expected.
- **Hourly and 15-minute strategies through the whole system** (sections D and G), six at once on synthetic prices, compared with AlphaLab's engine on the same bars. Ten calm days: 101 of 106 trades equal in bar and price, four blocked by the live circuit breaker, one a position AlphaLab held from before. With 44 and 46 hard kills in six days: no double order, no lost sell, ledger equal to the broker; the missing buys fall on kills that stopped the order on its way. These runs found items 100 to 105.
- **AlphaLab's engine and metrics recomputed**: whole simulations and the benchmark by hand (`test_engine_by_hand.py`), every reported metric a second time in plain Python on daily and weekly data (`test_metrics_recomputed.py`). All equal to the last printed digit. Before, 121 of 202 deliberate errors in `metrics.py` went unnoticed; what is left are rounding boundaries.
- **Clock changes** (section A). The three applications through the change in March 2024 (21 days, 72 hard kills) and in November 2024 (25 days, 83 kills). The daily check ran at 09:35 New York time on every trading day, not on Good Friday and Thanksgiving, and the early close was respected. Ledger equal to the broker, no order left open. Every trade equals AlphaLab's except buys lost in a crash between recording and sending, first entries after a fresh start, and one stop that slippage had moved by 3 cents, with the day's low in between.
- **Eighth independent review**, of the missed-bar and state changes: random outages over all strategies and time frames gave no wrong, lost or double order. Ten findings, items 93 to 99.
- **Fill accounting** (property-based). 2,500 random sequences of orders and fill reports, with repeated, late and unpriced reports and restarts in between, against a second bookkeeping in exact fractions: shares, entry price, profit, fees and losing streak agree. Ten deliberate errors in the accounting were all noticed. Test: `test_fill_accounting_properties.py`.
- **Mutation testing of `risk_manager.py`**: 269 small deliberate errors. The tests missed some that matter (resetting the daily loss on every order, a position size that adds what is held instead of subtracting it, counters lost at a restart); tests for these were added. The code itself was right.
- **Holding limit** compared with AlphaLab's own strategy, bar by bar: 1Day, 1Hour, 15Min and 1Week agree, except in the first bars of the comparison.
- **Dashboard with a position that has no price**: it shows dashes and stays usable.
- **Documentation and scripts** (section I). Every path, setting and address named in the documents of the three repositories was looked up in the code; every script starts. `verify_ecosystem.py quick`: all 7 parts pass.
- **Clean installs** (section I). Each service installs with its own requirements only, on the Python version of its Dockerfile, and every module can be imported.
- **Secrets in logs** (section I). Telegram, Alpaca and AlphaSignal clients made to fail in seven ways at DEBUG level: no token or key in the log.
- **Ninth, tenth and eleventh independent reviews**, of the changes since the eighth, the intraday start and the last fixes. 113 runs of orders, partial fills, lost answers, `/close_all` in a second thread and restarts, and 6,000 random moments between 2018 and 2028 for the age of the data: no double order, no short position, no lost exit. Restarts in every minute from 09:30 to 11:04 gave one decision each. Their findings are items 107 to 115; what was left is under known limits.
- **Mutation testing of `order_manager.py`**, lines 1 to 1,327 of about 2,460; the rest was not reached. The gaps that matter have tests now: late answers, a pause that cancels sells, a lost order that holds back a close, drift beside a failed lookup, the time an order has been missing. The code itself was right.
- **Daily strategies with AlphaSignal and 67 hard kills**, 25 days, on tonight's version: ledger equal to the broker, no open order left. The trades that differ from AlphaLab were blocked by the sentiment gate, or AlphaLab was waiting after a stop-loss from before the start.
- **Hourly and 15-minute strategies on the final version** (`040e741`). Five calm days: 46 of 47 trades equal, the other a position AlphaLab held from before. Four days with outages: all 36 equal, plus one trade AlphaLab did not take because it was still waiting after a stop-loss. Four days with 27 hard kills and AlphaSignal: no violation, ledger equal to the broker. Six more runs with hard kills, broker outages, tight stops, the clock changes, and the bot off at the open or for whole mornings, and one calm run with daily strategies: the same result.

## Needs Bernardo

1. **The daily loss limit counts realised losses only.** With an open loss of 7% and a 5% limit, new entries are still allowed. Options: (a) keep it, the stops cover open losses; (b) also block entries when the account is down by the limit since the morning. Recommendation: (b), because it only blocks entries.
2. **A move of more than 20% skips the signal check for the day, sells included.** Bars are already split-adjusted, so a real crash is the likelier cause, and a one-bar exit is lost. Stops still work. Options: (a) keep it; (b) skip entries only. Recommendation: (b).

3. **AlphaLab's sector rotation research ranks on a close and buys at the same close** (tracker B9, `PortfolioConstructor._run_dynamic`; used by `scripts/sector_rotation_research.py` only). An existing test expects this. Options: (a) keep it; (b) rank on the previous bar. Recommendation: (b); results so far are slightly optimistic.
4. **AlphaSignal identifies itself to the SEC as `research@alphasignal.com`.** The SEC asks for a real contact, and that domain is probably not yours. Recommendation: set your own address through the environment.
5. **The bear market filter now really works in all strategies, and AlphaLab does not know it.** Live will skip entries that the backtest took, above all in `rsi_mean_reversion` and `bollinger_rsi_combo`, which buy falling prices. Options: (a) keep it on, as `.env.example` documents, and accept fewer trades than the backtest; (b) set `ENABLE_BEAR_MARKET_FILTER=false` for the same trades as the backtest; (c) add the filter to AlphaLab. Recommendation: (a) now, because it only blocks entries, then (c), so that the exported results describe what runs.
6. **A share count that differs from Alpaca's can only be cleared by selling.** After such a difference the bot stops new entries, as it should. The alert says to set `TRADING_PAUSED=false`, but that restarts the bot, which finds the same difference and stops again. A missing or an unknown position is taken over at a restart; a different count is not. Options: (a) keep it; (b) take over Alpaca's count at a restart, with an alert. Recommendation: (b). Not changed, because it loosens a safety stop.
7. **"Test Alpaca" in AlphaLab checks the live account.** Your saved settings contain `"paper_trading": false`. The button only reads, but it will fail with paper keys.
8. **AlphaLab ranks by a Sharpe ratio that punishes idle cash.** It subtracts 4% a year, while uninvested cash earns 0% in the simulation. With positions of 10% nearly every result is far below zero, and the order can be misleading: in a batch run MSFT (+0.49%, Sharpe -22) came last and AAPL (-0.06%, Sharpe -13) first. The optimizer uses the same ratio. This is documented in the result, and `sharpe_ratio_zero_rf` is already computed. Options: (a) keep it; (b) rank by `sharpe_ratio_zero_rf`; (c) let cash earn the risk-free rate. Recommendation: (b).

## Known limits, not changed

- Finished orders are never removed from the state file. With 5,000 of them it has 4 MB and one save takes 0.12 seconds, which is years of trading at the present pace.
- If Alpaca sends no entry price and the share count differs from the ledger, the stop of that position is not checked. An error message is sent at once, and the difference stops new entries. Taking the recorded price could sell a healthy position after a split.
- A stop-loss that fills while Alpaca cannot be asked about its order looks like a difference to the 30-minute check, which then stops new entries until you clear it. Rare, and on the safe side.
- A position you open by hand after the bot's own one was stopped keeps the old entry date for the optional minimum hold of `greenblatt_weekly` (off in the shipped configs).
- News headlines in which a bank rates another company ("Morgan Stanley upgrades Nvidia") count as news about the bank too. The model is told to ignore other companies.
- AlphaLab's batch and compare tables still rank a run without trades by its Sharpe ratio of 0; the heatmap shows 0 for it.
- On its very first start the bot cannot know that a strategy is waiting after a stop-loss in AlphaLab's backtest, so its first trade can be one that the backtest does not have. It happened in 3 of 24 strategy starts.
- Published advisories that do not apply here: `curl-cffi` 0.13 (through yfinance; fetches Yahoo addresses only) and `react-router` 6 (needs links from strangers or server rendering; the fix is a new major version).

- A strategy's limit sell that does not fill rests until the end of the day without a message; the stop-loss replaces it. All shipped configs use market orders.
- If Alpaca keeps answering 404 for a close it confirmed before, the ticker stays locked. This is reported hourly, but `release_quarantine.py` does not cover it.
- A one-off exchange closure (day of mourning, storm) is not in the holiday calendar.

- A bot that starts after 10:00 makes up for that day's missed exit the next morning, not the same day.
- A crash in the second between recording a buy and sending it loses that buy: it is reported and not repeated that day, because the bot cannot know for 15 minutes whether Alpaca has it. Seen 5 times in 155 kills, part of which were aimed at that second.
- Whether the entry checks would have allowed a purchase in the middle of an outage is not known afterwards. If the strategy sold and bought again on missed bars, the position is kept.
- A new BUY signal clears a stored sell decision, also while paused: the strategy wants to hold what is held.
- After a stored sell is carried out, a re-entry still waits for the configured cooldown.
- Restoring the state file from its backup is logged, not alerted.
- AlphaLive waits 6 seconds for AlphaSignal, so a first, uncached request for a ticker may be judged "unavailable".

- Class shares (BRK.B) do not work end to end: Yahoo writes `BRK-B`, Alpaca `BRK.B`, and AlphaSignal accepts one to five letters only. No current config uses one.
- Refused SELL orders count towards `max_trades_per_day`. This is on the cautious side, because sells are never blocked by that limit.
- If a missed bar cannot be judged in any attempt of the day (time-outs), an exit found on another missed bar is lost as well. An alert asks you to check the position.
- Bars missed while the bot was off are judged without the entry cooldown: a position can be kept where the backtest would have waited.
- An hourly strategy buys at 09:35 on the last bar in the feed. If the feed contains pre-market bars, that is one of them.
- The alert about more than 500 missed bars is repeated with each attempt of a failing morning, up to five times.
- If Alpaca cannot be reached when the bot starts, it ends and is restarted until it can. No Telegram message says so.
- A dry run marks the day or week as done. If the bot goes live later in the same week, a weekly strategy acts on that week's exit a week late, and a daily one a day late.
- A refused sell that still waits is sent even if the strategy bought again on a bar that was missed and is not the newest one.
- A state file that is valid JSON but holds a field of the wrong type, for example after editing it by hand, is not repaired.
- AlphaLab refuses a backtest if the price table contains a row of zeros, although it would drop the row.

## Not verified

- Alpaca's real answer to a reused `client_order_id`. Third-party projects report 422; the fix handles 403, 409 and 422 alike.
- **Whether Alpaca's 15Min and 1Hour bars contain pre-market and after-hours trades.** Its documentation is blocked here. The code assumes 26 and 6 regular bars a day and does not filter. If they are included, RSI and Bollinger values of the three intraday production configs mix sessions. AlphaLab has no intraday interval, so these configs have no backtest from it either. Check with `scripts/paper_readonly_check.py` before using them.
- Known remainder in order recovery: if Alpaca keeps answering 404 for an order it accepted, for longer than the next decision takes, the ledger can end up wrong. The 30-minute reconciliation then stops trading. Seen only with injected false 404s.
- Anything at the real broker: fills, rejections, clock. Only the local simulator is used.
- Yahoo's ticker check, which needs a login token (its prices are verified), SEC filings (403 without a contact header) and the AlphaSignal reranker weights.
