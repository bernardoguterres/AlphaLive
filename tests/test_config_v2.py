"""
Test Configuration Loading and Validation (v2)

Tests for the new Pydantic-based config system with multi-strategy support.
"""

import json
import os
import pytest
from pathlib import Path
from unittest.mock import Mock, patch

from alphalive.config import (
    BrokerConfig,
    TelegramConfig,
    load_strategy,
    load_strategies,
    load_env,
)
from alphalive.broker.base_broker import Account


def test_telegram_config_auto_enable():
    """Test TelegramConfig auto-enablement."""
    # With both token and chat_id
    config = TelegramConfig(bot_token="123456:ABC-DEF", chat_id="987654321")
    assert config.enabled is True

    # With only token
    config = TelegramConfig(bot_token="123456:ABC-DEF")
    assert config.enabled is False

    # With neither
    config = TelegramConfig()
    assert config.enabled is False


def test_load_env_with_required_vars(monkeypatch):
    """Test load_env with required environment variables."""
    from unittest.mock import Mock

    # Mock load_dotenv to prevent loading from .env file
    mock_load_dotenv = Mock(return_value=None)
    monkeypatch.setattr("alphalive.config.load_dotenv", mock_load_dotenv)

    # Clear all env vars first
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.delenv("ALPACA_PAPER", raising=False)
    monkeypatch.delenv("LOG_LEVEL", raising=False)
    monkeypatch.delenv("ALPACA_API_KEY", raising=False)
    monkeypatch.delenv("ALPACA_SECRET_KEY", raising=False)

    # Set required env vars
    monkeypatch.setenv("ALPACA_API_KEY", "test_key_123")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "test_secret_456")

    app_config = load_env()

    assert app_config.broker.api_key == "test_key_123"
    assert app_config.broker.secret_key == "test_secret_456"
    assert app_config.broker.paper is True  # Default
    assert app_config.telegram.enabled is False  # No telegram vars


def test_load_env_missing_required_vars(monkeypatch):
    """Test load_env fails without required variables."""
    from unittest.mock import Mock

    # Mock load_dotenv to prevent loading from .env file
    mock_load_dotenv = Mock(return_value=None)
    monkeypatch.setattr("alphalive.config.load_dotenv", mock_load_dotenv)

    # Clear all env vars (including from .env file)
    monkeypatch.delenv("ALPACA_API_KEY", raising=False)
    monkeypatch.delenv("ALPACA_SECRET_KEY", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)

    with pytest.raises(ValueError, match="Missing required environment variables"):
        load_env()


def test_load_strategy_nonexistent():
    """Test loading non-existent strategy file."""
    with pytest.raises(FileNotFoundError):
        load_strategy("nonexistent.json")
