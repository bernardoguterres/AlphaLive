"""Random orders and fill reports against a second, simple bookkeeping.

Reports repeat, arrive late or without a price, and the bot restarts in between.
Shares, entry price, profit and losing streak must still be right."""

import tempfile
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("hypothesis")

from hypothesis import given, settings, strategies as st  # noqa: E402

from alphalive.execution.order_manager import OrderManager  # noqa: E402
from alphalive.execution.risk_manager import RiskManager  # noqa: E402
from alphalive.state import BotState  # noqa: E402
from tests.test_engine_ledger_sync import _make_strategy_config  # noqa: E402

T = "AAPL"
FEE = 0.35

part = st.tuples(st.integers(1, 4000), st.integers(500, 60_000))  # 1/1000 share, cents
noise = st.lists(
    st.sampled_from(["again", "stale", "no price", "restart"]), max_size=3
)
order = st.tuples(
    st.booleans(),  # BUY?
    st.booleans(),  # a SELL sells everything?
    st.lists(st.tuples(part, noise), min_size=1, max_size=4),
)


@dataclass
class Book:
    """Average cost in exact fractions."""

    qty: Fraction = Fraction(0)
    cost: Fraction = Fraction(0)
    trip: Fraction = Fraction(0)
    day: Fraction = Fraction(0)
    streak: int = 0

    def fill(self, buy, qty, price, fee):
        gain = -fee
        if buy:
            self.cost += qty * price
            self.qty += qty
        else:
            gain += qty * price - self.cost * qty / self.qty
            self.cost -= self.cost * qty / self.qty
            self.qty -= qty
        self.day += gain
        self.trip += gain
        if not buy and self.qty == 0:
            self.streak = self.streak + 1 if self.trip < 0 else 0
            self.trip = Fraction(0)


def start(path):
    config = _make_strategy_config("bollinger_rsi_combo", {}, T)
    config.risk.commission_per_trade = FEE
    state = BotState(path)
    risk = RiskManager(config.risk, config.execution, "t", config.safety_limits)
    risk.attach_state(state, T)
    return OrderManager(SimpleNamespace(), risk, config, state=state)


@settings(max_examples=120, deadline=None)
@given(st.lists(order, min_size=1, max_size=6))
def test_ledger_agrees_with_a_second_bookkeeping(orders):
    with tempfile.TemporaryDirectory() as folder:
        path = str(Path(folder) / "state.json")
        bot, book = start(path), Book()
        for buy, everything, parts in orders:
            buy = buy or book.qty == 0
            intent = bot.state.create_submission_intent(
                T, "BUY" if buy else "SELL", 1.0, "market"
            )
            done, value, fee, last = Fraction(0), Fraction(0), Fraction(FEE), None
            for n, ((thousandths, cents), extra) in enumerate(parts):
                qty, price = Fraction(thousandths, 1000), Fraction(cents, 100)
                if not buy:
                    whole = everything and n == len(parts) - 1
                    qty = book.qty if whole else min(qty, book.qty)
                    if qty == 0:
                        break
                book.fill(buy, qty, price, fee)
                done, value, fee = done + qty, value + qty * price, Fraction(0)
                report = SimpleNamespace(
                    filled_qty=float(done), filled_avg_price=float(value / done)
                )
                if "no price" in extra:
                    early = SimpleNamespace(
                        filled_qty=float(done), filled_avg_price=None
                    )
                    assert bot._apply_order_progress(intent, early) is None
                assert bot._apply_order_progress(intent, report)
                for what in extra:
                    if what == "restart":
                        bot = start(path)
                    elif what == "again" or last is not None:
                        old = report if what == "again" else last
                        assert bot._apply_order_progress(intent, old) is None
                last = report

            held = bot.state.get_open_positions().get(T)
            if book.qty == 0:
                assert held is None
            else:
                assert held["qty"] == pytest.approx(float(book.qty), abs=1e-6)
                entry = float(book.cost / book.qty)
                assert held["entry_price"] == pytest.approx(entry, rel=1e-6)
            assert bot.risk.daily_pnl == pytest.approx(float(book.day), abs=1e-4)
            assert bot.state.state["daily_pnl"] == pytest.approx(
                float(book.day), abs=1e-4
            )
            if abs(book.trip) > 1e-4:
                assert bot.risk.consecutive_losses == book.streak
