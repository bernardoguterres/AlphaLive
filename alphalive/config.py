"""
Configuration Loading and Validation

Loads strategy JSON files exported from AlphaLab and validates against
the StrategySchema using migrations for backward compatibility.

Supports multi-strategy mode with global risk management.
"""

import json
import logging
import os
from pathlib import Path
from typing import Literal, List, Optional
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, field_validator, ValidationError
from dotenv import load_dotenv

from alphalive.migrations import migrate_schema
from alphalive.strategy_schema import StrategySchema
from alphalive.portfolio_schema import PortfolioStrategySchema, all_portfolio_tickers
from alphalive.utils.env_bool import read_bool_env
from alphalive.state import default_state_file_path, is_hosted_execution

logger = logging.getLogger(__name__)


# =============================================================================
# Pydantic Configuration Models
# =============================================================================


class BrokerConfig(BaseModel):
    """Broker API configuration."""

    api_key: str = Field(..., description="Alpaca API key")
    secret_key: str = Field(..., description="Alpaca secret key")
    paper: bool = Field(default=True, description="Use paper trading")
    base_url: Optional[str] = Field(
        default=None,
        description="Custom base URL (auto-set based on paper flag if None)",
    )

    @field_validator("base_url")
    @classmethod
    def strip_api_version(cls, v: Optional[str]) -> Optional[str]:
        """Accept the endpoint as Alpaca's dashboard shows it.

        The dashboard lists ``https://paper-api.alpaca.markets/v2``; alpaca-py
        appends ``/v2`` itself, so that value made every request go to
        ``/v2/v2/...`` and fail with 404 Not Found at startup."""
        if v is None:
            return v
        v = v.strip().rstrip("/")
        if v.endswith("/v2"):
            v = v[: -len("/v2")]
        return v or None

    def model_post_init(self, __context):
        """Set base_url based on paper flag if not provided."""
        if self.base_url is None:
            self.base_url = (
                "https://paper-api.alpaca.markets"
                if self.paper
                else "https://api.alpaca.markets"
            )

    @field_validator("api_key", "secret_key")
    @classmethod
    def validate_not_empty(cls, v: str) -> str:
        """Ensure API keys are not empty."""
        if not v or v.strip() == "":
            raise ValueError("API key cannot be empty")
        return v

    @staticmethod
    def _mask_key(value: str) -> str:
        return "****" if len(value) <= 4 else f"****{value[-4:]}"

    def mask_api_key(self) -> str:
        """Return masked API key for logging."""
        return self._mask_key(self.api_key)

    def mask_secret_key(self) -> str:
        """Return masked secret key for logging."""
        return self._mask_key(self.secret_key)


class TelegramConfig(BaseModel):
    """Telegram notification configuration."""

    bot_token: Optional[str] = Field(default=None, description="Telegram bot token")
    chat_id: Optional[str] = Field(default=None, description="Telegram chat ID")
    enabled: bool = Field(default=False, description="Enable notifications")

    def model_post_init(self, __context):
        """Auto-enable if both token and chat_id are provided."""
        if self.bot_token and self.chat_id:
            self.enabled = True
        else:
            self.enabled = False


class AlphaSignalConfig(BaseModel):
    """Configuration for the AlphaSignal sentiment service client.

    Env-var equivalents (loaded by load_env):
        ALPHASIGNAL_URL - base URL of AlphaSignal service
        ALPHASIGNAL_API_KEY - auth key (empty = no auth)
        ALPHASIGNAL_TIMEOUT_SECONDS - per-request timeout
        ALPHASIGNAL_SENTIMENT_THRESHOLD - blocking threshold (negative float)
        ALPHASIGNAL_ENABLED - set false to skip sentiment gating
    """

    # No default: a guessed localhost:8000 reached an unrelated local app
    # on the developer machine (2026-10). Required when enabled.
    url: str = Field(
        default="",
        description="AlphaSignal service base URL (required when enabled)",
    )
    api_key: str = Field(
        default="",
        description="API key (empty string = no auth required)",
    )
    timeout_seconds: float = Field(
        default=3.0,
        ge=0.1,
        description="Per-request timeout in seconds",
    )
    sentiment_threshold: float = Field(
        default=-0.3,
        ge=-1.0,
        le=0.0,
        description=(
            "Sentiment score below which long execution is suppressed. "
            "Must be in [-1.0, 0.0]. Strong positives (> -threshold) suppress shorts."
        ),
    )
    enabled: bool = Field(
        default=True,
        description="Set false to bypass sentiment gating entirely",
    )
    # What an ENTRY does when sentiment cannot be evaluated (timeout, error,
    # no data, stale evidence, degraded/invalid response): "open" allows it
    # (default), "closed" blocks it. Exits are never sentiment-gated.
    # Env: ALPHASIGNAL_FAIL_POLICY.
    fail_policy: Literal["open", "closed"] = "open"


class AppConfig(BaseModel):
    """Application-level configuration."""

    broker: BrokerConfig = Field(..., description="Broker configuration")
    telegram: TelegramConfig = Field(..., description="Telegram configuration")
    alphasignal: AlphaSignalConfig = Field(
        default_factory=AlphaSignalConfig,
        description="AlphaSignal sentiment service configuration",
    )
    log_level: str = Field(default="INFO", description="Logging level")
    dry_run: bool = Field(default=False, description="Dry run mode (no real trades)")
    trading_paused: bool = Field(default=False, description="Pause all trading")
    state_file: str = Field(
        default_factory=default_state_file_path,
        description="State persistence file path",
    )
    health_port: int = Field(default=8080, description="Health check HTTP port")
    health_secret: str = Field(default="", description="Health check secret token")
    persistent_storage: bool = Field(
        default=False, description="Enable persistent storage (Railway volumes)"
    )

    @field_validator("log_level")
    @classmethod
    def validate_log_level(cls, v: str) -> str:
        """Validate log level."""
        valid_levels = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
        v = v.upper()
        if v not in valid_levels:
            raise ValueError(f"Invalid log level: {v}. Must be one of {valid_levels}")
        return v


# =============================================================================
# Strategy Loading Functions
# =============================================================================


def load_strategy(path: str) -> StrategySchema:
    """
    Load and validate a single strategy configuration from JSON file.

    Applies schema migrations for backward compatibility before validation.

    Args:
        path: Path to strategy JSON file

    Returns:
        Validated StrategySchema instance

    Raises:
        FileNotFoundError: If config file doesn't exist
        ValueError: If JSON is invalid
        ValidationError: If schema validation fails

    Example:
        >>> config = load_strategy("configs/ma_crossover.json")
        >>> print(config.strategy.name)
        "ma_crossover"
    """
    config_path = Path(path)

    if not config_path.exists():
        raise FileNotFoundError(f"Strategy config not found: {config_path}")

    logger.info(f"Loading strategy configuration from {config_path}")

    try:
        # Load JSON
        with open(config_path, "r") as f:
            config_dict = json.load(f)

        logger.debug(
            f"Loaded JSON with schema version: {config_dict.get('schema_version', 'unknown')}"
        )

        # Apply migrations (backward compatibility)
        migrated_config = migrate_schema(config_dict)

        # Validate with Pydantic
        strategy_config = StrategySchema(**migrated_config)
        if (
            strategy_config.strategy.name == "greenblatt_weekly"
            and strategy_config.timeframe != "1Week"
        ):
            raise ValueError("Greenblatt Weekly requires 1Week bars")

        logger.info(
            f"Strategy loaded: {strategy_config.strategy.name} on "
            f"{strategy_config.ticker} @ {strategy_config.timeframe} | "
            f"Sharpe: {strategy_config.metadata.performance.sharpe_ratio:.2f}"
        )

        return strategy_config

    except json.JSONDecodeError as e:
        logger.error(f"Invalid JSON in {config_path}: {e}")
        raise ValueError(f"Invalid JSON in {config_path}: {e}")
    except ValidationError as e:
        logger.error(f"Schema validation failed for {config_path}")
        # Log detailed validation errors
        for error in e.errors():
            field = " -> ".join(str(loc) for loc in error["loc"])
            logger.error(f"{field}: {error['msg']}")
        raise
    except Exception as e:
        logger.error(f"Failed to load config from {config_path}: {e}")
        raise


def load_strategies(config_dir: str) -> List[StrategySchema]:
    """
    Load all strategy configurations from a directory.

    Supports multi-strategy mode where multiple strategies run simultaneously.

    Args:
        config_dir: Directory containing strategy JSON files

    Returns:
        List of validated StrategySchema instances

    Raises:
        ValueError: If no valid strategy files found

    Example:
        >>> strategies = load_strategies("configs/")
        >>> print(f"Loaded {len(strategies)} strategies")
    """
    config_path = Path(config_dir)

    if not config_path.exists():
        raise FileNotFoundError(f"Config directory not found: {config_dir}")

    if not config_path.is_dir():
        raise ValueError(f"Path is not a directory: {config_dir}")

    # Find all JSON files
    json_files = list(config_path.glob("*.json"))

    if not json_files:
        raise ValueError(f"No JSON files found in {config_dir}")

    logger.info(f"Found {len(json_files)} strategy files in {config_dir}")

    strategies = []
    errors = []

    for json_file in json_files:
        try:
            strategy = load_strategy(str(json_file))
            strategies.append(strategy)
        except Exception as e:
            error_msg = f"{json_file.name}: {str(e)}"
            errors.append(error_msg)
            logger.warning(f"Skipping {json_file.name}: {e}")

    if not strategies:
        logger.error("No valid strategies loaded")
        if errors:
            logger.error("Errors encountered:")
            for error in errors:
                logger.error(f"  - {error}")
        raise ValueError("No valid strategies could be loaded from directory")

    logger.info(f"Successfully loaded {len(strategies)} strategies")

    if errors:
        logger.warning(f"Failed to load {len(errors)} strategies:")
        for error in errors:
            logger.warning(f"  - {error}")

    return strategies


def load_config_path(path: str) -> List[StrategySchema]:
    """
    Load strategy configuration(s) from a file or directory.

    Supports both single-strategy and multi-strategy modes:
    - If path is a file: Load single strategy, return as list with 1 element
    - If path is a directory: Load all JSON files, return list of strategies

    Args:
        path: Path to strategy JSON file or directory

    Returns:
        List of validated StrategySchema instances

    Raises:
        FileNotFoundError: If path doesn't exist
        ValueError: If invalid file/directory or no strategies found

    Example:
        >>> # Single strategy
        >>> strategies = load_config_path("configs/ma_crossover.json")
        >>> print(len(strategies))  # 1

        >>> # Multi-strategy
        >>> strategies = load_config_path("configs/strategies/")
        >>> print(len(strategies))  # 3
    """
    config_path = Path(path)

    if not config_path.exists():
        raise FileNotFoundError(f"Config path not found: {path}")

    if config_path.is_dir():
        # Multi-strategy mode: load all JSON files from directory
        logger.info(f"Loading strategies from directory: {path}")
        return load_strategies(path)
    elif config_path.is_file():
        # Single strategy mode: load one file, return as list
        logger.info(f"Loading single strategy from file: {path}")
        strategy = load_strategy(path)
        return [strategy]
    else:
        raise ValueError(f"Path is neither file nor directory: {path}")


# =============================================================================
# Environment Variable Loading
# =============================================================================


def load_env() -> AppConfig:
    """
    Load application configuration from environment variables.

    Priority:
    1. OS environment variables (set by Railway in production)
    2. .env file (for local development only)

    Returns:
        Validated AppConfig instance

    Raises:
        ValueError: If required variables are missing or invalid

    Environment Variables:
        Required:
        - ALPACA_API_KEY: Alpaca API key
        - ALPACA_SECRET_KEY: Alpaca secret key

        Optional:
        - TELEGRAM_BOT_TOKEN: Telegram bot token
        - TELEGRAM_CHAT_ID: Telegram chat ID
        - ALPACA_PAPER: Use paper trading (default: true)
        - ALPACA_BASE_URL: Custom base URL (optional)
        - LOG_LEVEL: Logging level (default: INFO)
        - DRY_RUN: Dry run mode (default: false)
        - TRADING_PAUSED: Pause trading (default: false)
        - STATE_FILE: State file path (default: see default_state_file_path())
        - HEALTH_PORT: Health check port (default: 8080)
        - HEALTH_SECRET: Health check secret (default: "")
        - PERSISTENT_STORAGE: Enable persistent storage (default: false)

    Example:
        >>> app_config = load_env()
        >>> print(f"Broker: Alpaca {'Paper' if app_config.broker.paper else 'Live'}")
    """
    # Try to load .env file (for local development)
    # In production (Railway), env vars are already set in the environment
    dotenv_path = Path(".env")
    if dotenv_path.exists():
        logger.debug("Loading .env file for local development")
        load_dotenv(dotenv_path)
    else:
        logger.debug("No .env file found, using environment variables only")

    # Validate required variables
    required_vars = ["ALPACA_API_KEY", "ALPACA_SECRET_KEY"]
    missing_vars = [var for var in required_vars if not os.getenv(var)]

    if missing_vars:
        raise ValueError(
            f"Missing required environment variables: {', '.join(missing_vars)}. "
            f"Set these in Railway dashboard or .env file for local dev."
        )

    # Build broker config
    broker_config = BrokerConfig(
        api_key=os.getenv("ALPACA_API_KEY"),
        secret_key=os.getenv("ALPACA_SECRET_KEY"),
        paper=read_bool_env("ALPACA_PAPER", default=True),
        base_url=os.getenv("ALPACA_BASE_URL"),  # None if not set
    )

    # Build telegram config
    telegram_config = TelegramConfig(
        bot_token=os.getenv("TELEGRAM_BOT_TOKEN"), chat_id=os.getenv("TELEGRAM_CHAT_ID")
    )

    # Build AlphaSignal config
    alphasignal_config = AlphaSignalConfig(
        url=os.getenv("ALPHASIGNAL_URL", "").strip(),
        api_key=os.getenv("ALPHASIGNAL_API_KEY", ""),
        timeout_seconds=float(os.getenv("ALPHASIGNAL_TIMEOUT_SECONDS", "6.0")),
        sentiment_threshold=float(os.getenv("ALPHASIGNAL_SENTIMENT_THRESHOLD", "-0.3")),
        enabled=read_bool_env("ALPHASIGNAL_ENABLED", default=True),
        fail_policy=os.getenv("ALPHASIGNAL_FAIL_POLICY", "open").strip().lower(),
    )

    # Build app config
    app_config = AppConfig(
        broker=broker_config,
        telegram=telegram_config,
        alphasignal=alphasignal_config,
        log_level=os.getenv("LOG_LEVEL", "INFO"),
        dry_run=read_bool_env("DRY_RUN", default=False),
        trading_paused=read_bool_env("TRADING_PAUSED", default=False),
        state_file=os.getenv("STATE_FILE", default_state_file_path()),
        health_port=int(os.getenv("HEALTH_PORT", "8080")),
        health_secret=os.getenv("HEALTH_SECRET", ""),
        persistent_storage=read_bool_env("PERSISTENT_STORAGE", default=False),
    )

    # Log configuration (with masked API keys)
    logger.info("Application configuration loaded")
    logger.debug(f"  Broker API Key: {broker_config.mask_api_key()}")
    logger.debug(f"  Broker Secret Key: {broker_config.mask_secret_key()}")
    logger.debug(
        f"  Broker Mode: {'Paper Trading' if broker_config.paper else 'Live Trading'}"
    )
    logger.debug(f"  Telegram: {'Enabled' if telegram_config.enabled else 'Disabled'}")
    logger.debug(f"  Log Level: {app_config.log_level}")
    logger.debug(f"  Dry Run: {app_config.dry_run}")
    logger.debug(f"  Trading Paused: {app_config.trading_paused}")
    logger.debug(
        f"  AlphaSignal: {'Enabled' if alphasignal_config.enabled else 'Disabled'} "
        f"({alphasignal_config.url}, threshold={alphasignal_config.sentiment_threshold})"
    )

    _warn_if_ephemeral_state_path(app_config)

    return app_config


def _warn_if_ephemeral_state_path(app_config: "AppConfig") -> None:
    """Loudly warn when running under hosted execution (Railway) with a
    STATE_FILE that lives under a known-ephemeral directory and no
    persistent storage configured.

    Does not halt startup by itself - unlike trailing-stop's hard refusal
    (state.check_trailing_stop_requirements), a strategy with no trailing
    stop and no in-position stateful engine can tolerate losing state
    across a redeploy. But it's never safe to assume Railway provides
    persistence without an explicitly-mounted Volume, so this is a loud,
    unmissable warning rather than silence.
    """
    ephemeral_prefixes = ("/tmp/", "/tmp")
    path = app_config.state_file
    looks_ephemeral = path.startswith(ephemeral_prefixes) or path == "/tmp"

    if is_hosted_execution() and looks_ephemeral and not app_config.persistent_storage:
        logger.warning(
            "STATE_FILE (%s) is under an ephemeral directory and this looks like a "
            "hosted (Railway) deploy with PERSISTENT_STORAGE not set to true. State "
            "(position ledger, engine state, submission intents, trailing-stop highs) "
            "will NOT survive a redeploy or container replacement. Mount a Railway "
            "Volume, set STATE_FILE to a path on it, and set PERSISTENT_STORAGE=true "
            "unless this is intentional (e.g. a disposable test deploy).",
            path,
        )


# =============================================================================
# Validation and Summary
# =============================================================================


def position_budget_issue(strategies: List[StrategySchema]) -> Optional[str]:
    """Message when the strategies' max_position_size_pct add up to more than
    100% of equity, else None. Each strategy sizes against total equity, so
    four 30% configs can submit $120k of BUYs on a $100k account - borrowing
    on margin without anything saying so (Nov 2026 audit, L11)."""
    total = sum(float(s.risk.max_position_size_pct) for s in strategies)
    if total <= 100.0 + 1e-9:
        return None
    parts = ", ".join(
        f"{s.ticker} {s.risk.max_position_size_pct:g}%" for s in strategies
    )
    return (
        f"position sizes add up to {total:g}% of equity ({parts}): if every "
        f"strategy is long at once the account is over 100% invested (margin)"
    )


def validate_strategies(
    strategies: List[StrategySchema],
    portfolio_strategies: Optional[List[PortfolioStrategySchema]] = None,
) -> List[str]:
    """Strategy-level checks that need no credentials, broker or network
    (shared by validate_all and the offline ``run.py --validate-only``).

    Returns:
        List of error messages (empty = valid)
    """
    portfolio_strategies = portfolio_strategies or []
    errors: List[str] = []

    logger.info(f"\nSTRATEGIES ({len(strategies)} loaded):")
    for i, strategy in enumerate(strategies, 1):
        try:
            sharpe = strategy.metadata.performance.sharpe_ratio
            total_return = strategy.metadata.performance.total_return_pct
            logger.info(
                f"[{i}] {strategy.strategy.name} on {strategy.ticker} @ {strategy.timeframe} | "
                f"Sharpe: {sharpe:.2f} | Return: {total_return:.1f}%"
            )
        except Exception as e:
            logger.error(f"[{i}] Invalid strategy: {e}")
            errors.append(f"Strategy {i}: {e}")

    # Validate portfolio (multi-ticker) strategies, if any.
    if portfolio_strategies:
        logger.info(f"\nPORTFOLIO STRATEGIES ({len(portfolio_strategies)} loaded):")
        for i, ps in enumerate(portfolio_strategies, 1):
            logger.info(
                f"[{i}] {ps.strategy.name} | universe={len(ps.tickers)} tickers, "
                f"top_n={ps.strategy.top_n}, rebalance={ps.strategy.rebalance_weeks}w"
            )

    # Reject duplicate tickers across strategies (single-ticker AND
    # portfolio). Alpaca merges all fills for a symbol into ONE
    # account-level position (single qty, single avg entry), so two
    # strategies claiming the same ticker cannot be attributed, exits from
    # one would liquidate the other's shares, and the per-ticker engine/risk/
    # order-manager maps in main.py would silently clobber each other. A
    # portfolio strategy's whole `tickers` universe is claimed, not just
    # whichever names are in its current top_n ranking - the ranking can
    # change at each rebalance, and an unranked-today name could be selected
    # next time (see portfolio_schema.py's all_portfolio_tickers docstring).
    seen_tickers: dict = {}
    for strategy in strategies:
        prior = seen_tickers.get(strategy.ticker)
        if prior is not None:
            msg = (
                f"Duplicate ticker {strategy.ticker}: '{prior}' and "
                f"'{strategy.strategy.name}' both trade it. Alpaca holds one "
                f"merged position per symbol, so only ONE strategy per ticker "
                f"per deployment is supported. Remove one config from the "
                f"directory, or run it as a separate deployment/account."
            )
            logger.error(msg)
            errors.append(msg)
        else:
            seen_tickers[strategy.ticker] = strategy.strategy.name

    portfolio_claims = all_portfolio_tickers(portfolio_strategies)
    for ticker, owner in portfolio_claims.items():
        prior = seen_tickers.get(ticker)
        if prior is not None and prior != owner:
            msg = (
                f"Duplicate ticker {ticker}: single-ticker strategy '{prior}' and "
                f"portfolio strategy '{owner}' both claim it. Alpaca holds one "
                f"merged position per symbol - remove the overlap before deploying."
            )
            logger.error(msg)
            errors.append(msg)
        else:
            seen_tickers[ticker] = owner

    # Also reject overlap between two portfolio strategies' universes.
    # NOTE: PortfolioStrategyName is currently a single-value Literal
    # ("greenblatt_portfolio"), so every portfolio strategy shares the same
    # .strategy.name - comparing by name would silently treat two distinct
    # portfolio strategies as "the same one" and miss real overlaps. Use
    # each strategy's list position (a stable per-call identity) instead.
    seen_by_portfolio: dict = {}
    for i, ps in enumerate(portfolio_strategies):
        label = ps.strategy.description or f"{ps.strategy.name} #{i + 1}"
        for t in ps.tickers:
            prior_i, prior_label = seen_by_portfolio.get(t, (None, None))
            if prior_i is not None and prior_i != i:
                msg = (
                    f"Duplicate ticker {t}: portfolio strategies '{prior_label}' and "
                    f"'{label}' both include it in their universe. "
                    f"Remove the overlap before deploying."
                )
                logger.error(msg)
                errors.append(msg)
            else:
                seen_by_portfolio[t] = (i, label)

    return errors


def broker_mode_issue(broker: BrokerConfig) -> Optional[str]:
    """Return why the paper/live mode contradicts the endpoint, or None.

    The mode comes from ALPACA_PAPER or --live and the endpoint from
    ALPACA_BASE_URL, so they can disagree: the bot then reports PAPER while
    sending real orders, or LIVE while trading paper. Other hosts (the local
    simulator) carry no mode of their own.
    """
    host = (urlsplit(broker.base_url or "").hostname or "").lower()
    endpoint_is_paper = {
        "paper-api.alpaca.markets": True,
        "api.alpaca.markets": False,
    }.get(host)
    if endpoint_is_paper is None or endpoint_is_paper == broker.paper:
        return None
    return (
        f"Broker mode is {'PAPER' if broker.paper else 'LIVE'} but the endpoint "
        f"{host} is {'paper' if endpoint_is_paper else 'LIVE (real money)'}. "
        f"Make ALPACA_PAPER, ALPACA_BASE_URL and --live agree."
    )


def validate_all(
    strategies: List[StrategySchema],
    app_config: AppConfig,
    portfolio_strategies: Optional[List[PortfolioStrategySchema]] = None,
) -> bool:
    """
    Validate all configurations and print summary.

    Args:
        strategies: List of single-ticker strategy configurations
        app_config: Application configuration
        portfolio_strategies: Optional list of multi-ticker portfolio
            strategy configurations (see portfolio_schema.py). Defaults to
            none, so existing single-ticker-only deployments are unaffected.

    Returns:
        True if all valid, False otherwise

    Displays:
        Summary table with configuration status for each component
    """
    portfolio_strategies = portfolio_strategies or []
    logger.info("=" * 80)
    logger.info("ALPHALIVE CONFIGURATION SUMMARY")
    logger.info("=" * 80)

    errors = validate_strategies(strategies, portfolio_strategies)
    all_valid = not errors

    # Validate broker
    logger.info(f"\nBROKER:")
    try:
        mode = "Paper Trading" if app_config.broker.paper else "Live Trading"
        logger.info(f"Alpaca {mode}")
        logger.info(f"     API Key: {app_config.broker.mask_api_key()}")
        logger.info(f"     Base URL: {app_config.broker.base_url}")
        mode_issue = broker_mode_issue(app_config.broker)
        if mode_issue:
            logger.error(mode_issue)
            all_valid = False
            errors.append(mode_issue)
    except Exception as e:
        logger.error(f"Broker configuration invalid: {e}")
        all_valid = False
        errors.append(f"Broker: {e}")

    # Validate telegram
    logger.info(f"\nNOTIFICATIONS:")
    if app_config.telegram.enabled:
        chat_id_masked = (
            f"...{app_config.telegram.chat_id[-4:]}"
            if app_config.telegram.chat_id
            else "None"
        )
        logger.info(f"Telegram: Configured (chat: {chat_id_masked})")
    else:
        logger.warning(f"Telegram: Disabled (no bot_token or chat_id)")

    # Validate risk settings (show first strategy as example)
    if strategies:
        logger.info(f"\nRISK MANAGEMENT (example from first strategy):")
        risk = strategies[0].risk
        logger.info(f"Stop Loss: {risk.stop_loss_pct}%")
        logger.info(f"Take Profit: {risk.take_profit_pct}%")
        logger.info(f"Max Position Size: {risk.max_position_size_pct}%")
        logger.info(
            f"Max Daily Loss: {risk.max_daily_loss_pct}% (GLOBAL across all strategies)"
        )
        logger.info(f"Max Open Positions: {risk.max_open_positions} (PER STRATEGY)")
        logger.info(f"Portfolio Max Positions: {risk.portfolio_max_positions} (GLOBAL)")

    # AlphaSignal
    logger.info(f"\nALPHASIGNAL SENTIMENT FILTER:")
    as_cfg = app_config.alphasignal
    if as_cfg.enabled:
        logger.info(f"Enabled | URL: {as_cfg.url}")
        logger.info(
            f"     Threshold: {as_cfg.sentiment_threshold} | Timeout: {as_cfg.timeout_seconds}s"
        )
    else:
        logger.info(f"Disabled (ALPHASIGNAL_ENABLED=false)")

    # Application settings
    logger.info(f"\nAPPLICATION SETTINGS:")
    logger.info(f"  Log Level: {app_config.log_level}")
    logger.info(
        f"  Dry Run: {'YES (trades will be logged but not executed)' if app_config.dry_run else 'NO'}"
    )
    logger.info(f"  Trading Paused: {'YES' if app_config.trading_paused else 'NO'}")
    logger.info(f"  State File: {app_config.state_file}")

    # Multi-strategy risk scope clarification
    if len(strategies) > 1:
        logger.info(f"\nMULTI-STRATEGY RISK SCOPE:")
        logger.info(
            f"  • max_open_positions: PER STRATEGY (each strategy can have up to N positions)"
        )
        logger.info(
            f"  • max_daily_loss_pct: GLOBAL (all strategies halted if total account loss exceeds limit)"
        )
        logger.info(
            f"  • max_position_size_pct: PER STRATEGY (% of total account equity)"
        )
        logger.info(
            f"  • portfolio_max_positions: GLOBAL (total positions across all strategies)"
        )

        total_max_positions = sum(s.risk.max_open_positions for s in strategies)
        portfolio_limit = strategies[0].risk.portfolio_max_positions
        logger.info(
            f"  Total potential positions: {total_max_positions} (capped by portfolio limit: {portfolio_limit})"
        )

    # Summary
    logger.info("\n" + "=" * 80)
    if all_valid:
        logger.info("ALL CONFIGURATIONS VALID - Ready to trade!")
    else:
        logger.error("CONFIGURATION ERRORS FOUND:")
        for error in errors:
            logger.error(f"  - {error}")
        logger.error("\nPlease fix the errors above before starting AlphaLive.")
    logger.info("=" * 80 + "\n")

    return all_valid
