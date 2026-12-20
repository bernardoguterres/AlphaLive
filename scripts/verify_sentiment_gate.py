"""Exercise the real sentiment HTTP contract offline with an isolated corpus."""

import asyncio
import json
import time
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

LIVE = Path(__file__).resolve().parents[1]
_SIGNAL = LIVE.parent / "AlphaSignal"
if not _SIGNAL.is_dir() and (LIVE.parent / "alphasignal").is_dir():
    _SIGNAL = LIVE.parent / "alphasignal"
sys.path[:0] = [str(LIVE), str(_SIGNAL)]

import httpx

from alphalive.services.alphasignal_client import (
    GATE_STATUS_AVAILABLE_BLOCK,
    GATE_STATUS_AVAILABLE_PASS,
    GATE_STATUS_ERROR_BYPASS,
    GATE_STATUS_NO_DATA_BYPASS,
    GATE_STATUS_FULL_DEGRADED_BYPASS,
    GATE_STATUS_STALE_BYPASS,
    GATE_STATUS_MISCONFIGURED_BLOCK,
    IDENTITY_VERIFIED,
    AlphaSignalClient,
    run_pre_execution_checks,
)
from alphasignal.api.app import app
from alphasignal.generation.sentiment import SentimentExtractor
from alphasignal.ingestion import Chunk
from alphasignal.monitoring.metrics import MetricsCollector
from alphasignal.store.metadata_store import MetadataStore
from verify_ecosystem import write_python_evidence
from verify_signal_readiness import check_readiness


def make_chunk(ticker, text, days_ago=0, *, section="item_2", attribution="filer"):
    return Chunk(
        chunk_id=f"{ticker}_example_0000",
        ticker=ticker,
        text=text,
        token_count=len(text.split()),
        doc_type="10-Q",
        source="SEC EDGAR",
        section=section,
        date=datetime.now(timezone.utc).date() - timedelta(days=days_ago),
        url=None,
        chunk_index=0,
        total_chunks=1,
        source_id=f"{ticker}_example",
        attribution=attribution,
    )


def model_response(*, messages, **_):
    instructions = messages[1]["content"].split("<excerpt>", 1)[0]
    score, positives, negatives = {
        "AAPL": (-0.8, [], ["Apple sales fell"]),
        "MSFT": (0.8, ["Microsoft sales grew"], []),
        "JPM": (0.8, [], []),
    }[next(ticker for ticker in ("AAPL", "MSFT", "JPM") if ticker in instructions)]
    payload = {
        "score": score,
        "confidence": 0.9,
        "key_positive": positives,
        "key_negative": negatives,
        "summary": "Synthetic example",
    }
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))]
    )


async def verify(directory):
    database = directory / "metadata.db"
    metadata = MetadataStore(str(database))
    excerpt = "Microsoft sales grew. Apple sales fell."
    metadata.add_chunks(
        [
            make_chunk("AAPL", excerpt),
            make_chunk("MSFT", excerpt),
            make_chunk("JPM", "An unsupported prediction."),
            make_chunk("NVDA", "A historical disclosure.", days_ago=60),
            make_chunk("AMD", "A future disclosure.", days_ago=-1),
            make_chunk("TSLA", "A financial table.", section="item_2_table"),
            make_chunk(
                "META", "An unrelated article mentions META.", attribution="news_body"
            ),
            make_chunk("GOOG", "At the freshness cutoff.", days_ago=30),
        ]
    )
    readiness = check_readiness(
        database,
        ("AAPL", "MSFT", "JPM", "NVDA", "AMD", "TSLA", "META", "GOOG"),
        datetime.now(timezone.utc).date(),
        30,
    )
    actual = {ticker: entry["status"] for ticker, entry in readiness.items()}
    expected = {
        "AAPL": "fresh",
        "MSFT": "fresh",
        "JPM": "fresh",
        "NVDA": "stale",
        "AMD": "no_data",
        "TSLA": "no_data",
        "META": "no_data",
        "GOOG": "fresh",
    }
    if actual != expected:
        raise AssertionError(f"Unexpected fixture readiness: {actual}")
    extractor_config = {
        "sentiment": {
            "cache_path": str(directory / "scores.json"),
            "freshness_days": 30,
        }
    }
    with patch("alphasignal.generation.sentiment.OpenAI") as openai:
        model = openai.return_value.chat.completions.create
        model.side_effect = model_response
        extractor = SentimentExtractor(extractor_config)

    app.state.app_state = SimpleNamespace(
        start_time=time.time(),
        retriever=SimpleNamespace(vector_store=None, metadata_store=metadata),
        pipeline=SimpleNamespace(metadata_store=metadata),
        sentiment_extractor=extractor,
        metrics_collector=MetricsCollector(),
        config={"tickers": ["AAPL", "MSFT", "JPM", "NVDA", "AMD", "TSLA", "META"]},
    )
    client_type = httpx.AsyncClient
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    scenarios = [
        ("AAPL", "open", False, GATE_STATUS_AVAILABLE_BLOCK, -0.8),
        ("MSFT", "closed", True, GATE_STATUS_AVAILABLE_PASS, 0.8),
        ("JPM", "open", True, GATE_STATUS_FULL_DEGRADED_BYPASS, None),
        ("JPM", "closed", False, GATE_STATUS_FULL_DEGRADED_BYPASS, None),
        ("NVDA", "closed", False, GATE_STATUS_STALE_BYPASS, None),
        ("AMD", "open", True, GATE_STATUS_NO_DATA_BYPASS, None),
        ("TSLA", "closed", False, GATE_STATUS_NO_DATA_BYPASS, None),
        ("META", "closed", False, GATE_STATUS_NO_DATA_BYPASS, None),
    ]

    async def check(ticker, policy, should_allow, status, score):
        gate = AlphaSignalClient(
            "http://alpha.test",
            api_key="smoke-test-key",
            fail_policy=policy,
            verify_identity=True,
        )
        allowed, result = await run_pre_execution_checks(
            gate, ticker, signal_direction=2
        )
        if gate.identity != IDENTITY_VERIFIED:
            raise AssertionError(
                f"AlphaSignal identity check failed: {gate.identity_detail}"
            )
        actual = allowed, result.get("gate_status"), result.get("sentiment_score")
        expected = should_allow, status, score
        if actual != expected:
            raise AssertionError(
                f"{ticker} fail-{policy}: expected {expected}, got {actual}"
            )
        return f"{ticker} fail-{policy}: {status}, allowed={allowed}, score={score}"

    with patch(
        "alphalive.services.alphasignal_client.httpx.AsyncClient",
        side_effect=lambda **kwargs: client_type(transport=transport, **kwargs),
    ), patch.dict("os.environ", {"ALPHASIGNAL_API_KEY": "smoke-test-key"}):
        for scenario in scenarios:
            print(await check(*scenario))
        if model.call_count != 3:
            raise AssertionError(f"Expected three model calls, got {model.call_count}")

        # Reload the on-disk cache and forbid new model calls. Concurrent
        # requests still traverse the routes and save the shared cache.
        with patch("alphasignal.generation.sentiment.OpenAI") as restarted_openai:
            restarted_model = restarted_openai.return_value.chat.completions.create
            restarted_model.side_effect = RuntimeError("Expected a persisted score")
            app.state.app_state.sentiment_extractor = SentimentExtractor(
                extractor_config
            )
        concurrent = await asyncio.gather(
            *(check(*scenario) for scenario in scenarios * 4)
        )
        restarted_model.assert_not_called()
        persisted = json.loads((directory / "scores.json").read_text(encoding="utf-8"))
        if len(persisted) != 3:
            raise AssertionError(
                f"Expected three persisted results, got {len(persisted)}"
            )
        print("32 concurrent requests matched expected decisions after cache restart")
        rejected = AlphaSignalClient(
            "http://alpha.test",
            api_key="wrong-key",
            fail_policy="open",
            verify_identity=True,
        )
        allowed, result = await run_pre_execution_checks(
            rejected, "MSFT", signal_direction=2
        )
        invalid_key_blocked = (
            allowed is False
            and result.get("gate_status") == GATE_STATUS_MISCONFIGURED_BLOCK
        )
        if not invalid_key_blocked:
            raise AssertionError(f"Invalid API key failed to block entry: {result}")
        print("Invalid API key: entry blocked under fail-open")

    def unavailable(request):
        raise httpx.ConnectError("simulated outage", request=request)

    outage_allowed = {}
    with patch(
        "alphalive.services.alphasignal_client.httpx.AsyncClient",
        side_effect=lambda **kwargs: client_type(
            transport=httpx.MockTransport(unavailable), **kwargs
        ),
    ):
        for policy in ("open", "closed"):
            gate = AlphaSignalClient(
                "http://alpha.test", fail_policy=policy, verify_identity=True
            )
            allowed, result = await run_pre_execution_checks(
                gate, "AAPL", signal_direction=2
            )
            if (allowed, result.get("gate_status")) != (
                policy == "open",
                GATE_STATUS_ERROR_BYPASS,
            ):
                raise AssertionError(f"Outage fail-{policy}: {allowed}, {result}")
            outage_allowed[policy] = allowed
            print(f"Outage fail-{policy}: allowed={allowed}")
    return {
        "initial_requests": len(scenarios),
        "concurrent_requests": len(concurrent),
        "model_calls": model.call_count,
        "restart_model_calls": restarted_model.call_count,
        "persisted_scores": len(persisted),
        "invalid_key_blocked": invalid_key_blocked,
        "outage_allowed": outage_allowed,
    }


if __name__ == "__main__":
    evidence = sys.argv[1] if len(sys.argv) > 1 else None
    write_python_evidence("sentiment-gate", evidence)
    with TemporaryDirectory(prefix="alpha-sentiment-") as directory:
        result = asyncio.run(verify(Path(directory)))
    write_python_evidence("sentiment-gate", evidence, **result)
