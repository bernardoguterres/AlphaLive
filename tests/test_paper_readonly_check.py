"""Safety properties of scripts/paper_readonly_check.py (no network)."""

import importlib.util
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "paper_readonly_check.py"
_spec = importlib.util.spec_from_file_location("paper_readonly_check", _PATH)
prc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(prc)

PAPER = {
    "ALPACA_API_KEY": "PKTESTKEY123",
    "ALPACA_SECRET_KEY": "s",
    "ALPHASIGNAL_URL": "http://127.0.0.1:8010",
}


@pytest.mark.parametrize(
    "settings",
    [
        {"ALPACA_API_KEY": "AKLIVEKEY123", "ALPACA_SECRET_KEY": "s"},
        {**PAPER, "ALPACA_PAPER": "false"},
        {**PAPER, "ALPACA_BASE_URL": "https://api.alpaca.markets"},
        {"ALPACA_API_KEY": "PKTESTKEY123"},
    ],
    ids=["live-key", "paper-false", "live-base-url", "no-secret"],
)
def test_refuses_anything_not_clearly_paper(settings, tmp_path, capsys):
    with pytest.raises(SystemExit) as exc:
        prc.build_env(settings, tmp_path, base_env={})
    assert exc.value.code == 2
    assert "ABORTED before contacting Alpaca" in capsys.readouterr().out


def test_mutation_attempt_mode_requires_the_simulator(tmp_path):
    with pytest.raises(SystemExit):
        prc.build_env(PAPER, tmp_path, mutation_attempt=True, base_env={})
    env = prc.build_env(
        PAPER, tmp_path, "http://127.0.0.1:1", mutation_attempt=True, base_env={}
    )
    assert env["DRY_RUN"] == "false"
    assert env["ALPHALIVE_BROKER_READ_ONLY"] == "true"  # the guard stays armed


def test_shell_credentials_take_precedence_and_only_named_keys_are_read(
    tmp_path, monkeypatch
):
    env_file = tmp_path / ".env"
    env_file.write_text("ALPACA_API_KEY=PKFROMFILE1\nALPACA_SECRET_KEY=f\nOTHER=x\n")
    monkeypatch.delenv("ALPACA_API_KEY", raising=False)
    monkeypatch.delenv("ALPACA_SECRET_KEY", raising=False)
    from_file = prc.read_settings(env_file, None)
    assert from_file["ALPACA_API_KEY"] == "PKFROMFILE1"
    assert "OTHER" not in from_file
    monkeypatch.setenv("ALPACA_API_KEY", "PKFROMSHELL1")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "sh")
    assert prc.read_settings(env_file, None)["ALPACA_API_KEY"] == "PKFROMSHELL1"


def test_summary_distinguishes_refused_attempts_from_no_attempt(tmp_path, capsys):
    blocked = tmp_path / "a.log"
    blocked.write_text(
        "x Broker request (read-only): GET 127.0.0.1/v2/account\n"
        "x BROKER MUTATION BLOCKED (read-only transport): POST 127.0.0.1/v2/orders\n"
    )
    none = tmp_path / "b.log"
    none.write_text("x Broker request (read-only): GET 127.0.0.1/v2/clock\n")
    assert sum(prc.summarize(blocked, "a")["refused"].values()) == 1
    assert sum(prc.summarize(none, "b")["refused"].values()) == 0
    out = capsys.readouterr().out
    assert "Mutation ATTEMPTED and refused" in out
    assert "Mutation attempts: none" in out


def test_sentiment_without_an_explicit_url_aborts(tmp_path, capsys):
    no_url = {k: v for k, v in PAPER.items() if k != "ALPHASIGNAL_URL"}
    with pytest.raises(SystemExit):
        prc.build_env(no_url, tmp_path, base_env={})
    assert "ALPHASIGNAL_URL is not set" in capsys.readouterr().out
    env = prc.build_env(
        no_url, tmp_path, base_env={}, alphasignal_url="http://127.0.0.1:8010"
    )
    assert env["ALPHASIGNAL_URL"] == "http://127.0.0.1:8010"
    off = prc.build_env(
        {**no_url, "ALPHASIGNAL_ENABLED": "false"}, tmp_path, base_env={}
    )
    assert "ALPHASIGNAL_URL" not in off
