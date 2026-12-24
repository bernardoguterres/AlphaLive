"""Paper/live mode must match the Alpaca endpoint that is actually used.

The mode label (startup banner, Telegram, dashboard) and the trading endpoint
come from separate settings: ALPACA_PAPER or --live, and ALPACA_BASE_URL. When
they disagree the bot could report PAPER while sending real orders.
"""

import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from alphalive.config import BrokerConfig, broker_mode_issue
from alphalive.main import main

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
import monthly_dca  # noqa: E402

PAPER_URL = "https://paper-api.alpaca.markets"
LIVE_URL = "https://api.alpaca.markets"


@pytest.mark.parametrize(
    "paper,base_url,ok",
    [
        (True, None, True),
        (False, None, True),
        (True, PAPER_URL + "/v2", True),
        (False, LIVE_URL + "/v2", True),
        (True, "http://127.0.0.1:8765", True),  # local simulator
        (True, LIVE_URL, False),
        (True, "https://API.alpaca.markets/v2", False),
        (False, PAPER_URL, False),
    ],
)
def test_mode_and_endpoint_must_agree(paper, base_url, ok):
    broker = BrokerConfig(api_key="k", secret_key="s", paper=paper, base_url=base_url)
    assert (broker_mode_issue(broker) is None) is ok


@pytest.mark.parametrize(
    "env_paper,env_url,paper_arg",
    [
        ("false", None, True),  # python -m alphalive.main without --live
        ("true", LIVE_URL, True),  # leftover live ALPACA_BASE_URL
        ("true", None, False),  # --live while ALPACA_PAPER still says paper
    ],
)
def test_main_refuses_to_start_when_mode_and_endpoint_disagree(
    env_paper, env_url, paper_arg, sample_strategy_config, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)  # no .env
    monkeypatch.setenv("ALPACA_API_KEY", "k")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "s")
    monkeypatch.setenv("ALPACA_PAPER", env_paper)
    monkeypatch.setenv("ALPHASIGNAL_ENABLED", "false")
    monkeypatch.setenv("STATE_FILE", str(tmp_path / "state.json"))
    if env_url:
        monkeypatch.setenv("ALPACA_BASE_URL", env_url)
    else:
        monkeypatch.delenv("ALPACA_BASE_URL", raising=False)
    with (
        patch(
            "alphalive.main.load_config_path", return_value=[sample_strategy_config]
        ),
        patch("alphalive.main.AlpacaBroker") as broker_cls,
        patch("alphalive.health.create_health_server"),
    ):
        broker_cls.return_value.connect.return_value = False
        with pytest.raises(SystemExit) as exc_info:
            main(config_path="unused.json", paper=paper_arg)
        assert exc_info.value.code == 1
        broker_cls.assert_not_called()


def test_dashboard_uses_the_configured_endpoint(monkeypatch):
    from dashboard import server

    monkeypatch.setattr(server, "_broker", None)
    monkeypatch.setenv("ALPACA_API_KEY", "k")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "s")
    monkeypatch.setenv("ALPACA_PAPER", "true")
    monkeypatch.setenv("ALPACA_BASE_URL", "http://127.0.0.1:8765/v2")
    with patch.object(server, "AlpacaBroker") as broker_cls:
        server._get_broker()
    assert broker_cls.call_args.kwargs["base_url"] == "http://127.0.0.1:8765"
    assert broker_cls.call_args.kwargs["paper"] is True


def test_dashboard_refuses_a_contradictory_endpoint(monkeypatch):
    from dashboard import server

    monkeypatch.setattr(server, "_broker", None)
    monkeypatch.setenv("ALPACA_API_KEY", "k")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "s")
    monkeypatch.setenv("ALPACA_PAPER", "true")
    monkeypatch.setenv("ALPACA_BASE_URL", LIVE_URL)
    with patch.object(server, "AlpacaBroker") as broker_cls:
        with pytest.raises(server._BrokerUnavailable, match="ALPACA_PAPER"):
            server._get_broker()
    broker_cls.assert_not_called()


@pytest.mark.parametrize("value", ["on", " TRUE ", ""])
def test_monthly_dca_reads_paper_like_the_bot(value, monkeypatch):
    monkeypatch.setenv("ALPACA_API_KEY", "k")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "s")
    monkeypatch.setenv("ALPACA_PAPER", value)
    trading = Mock()
    trading.get_clock.return_value = Mock(is_open=False, next_open="tomorrow")
    with patch("alpaca.trading.client.TradingClient", return_value=trading) as client:
        assert monthly_dca.run(force=True) == 0
    assert client.call_args.kwargs["paper"] is True


def test_monthly_dca_malformed_paper_flag_never_trades_live(monkeypatch):
    monkeypatch.setenv("ALPACA_API_KEY", "k")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "s")
    monkeypatch.setenv("ALPACA_PAPER", "ture")
    with patch("alpaca.trading.client.TradingClient") as client:
        assert monthly_dca.run(force=True) == 1
    client.assert_not_called()


@pytest.mark.parametrize(
    "value,expected", [("on", True), ("", True), ("false", False), ("ture", False)]
)
def test_dashboard_paper_label(value, expected, monkeypatch):
    from dashboard import server

    monkeypatch.setenv("ALPACA_PAPER", value)
    assert server._paper_flag() is expected
