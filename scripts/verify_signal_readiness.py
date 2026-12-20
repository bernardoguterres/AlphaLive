"""Check local AlphaSignal evidence freshness without starting either service."""

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path

import yaml

SIGNAL_ROOT = Path(__file__).resolve().parents[2] / "AlphaSignal"
if not SIGNAL_ROOT.is_dir() and SIGNAL_ROOT.with_name("alphasignal").is_dir():
    SIGNAL_ROOT = SIGNAL_ROOT.with_name("alphasignal")


def check_readiness(database, tickers, as_of, freshness_days):
    # Match AlphaSignal's sentiment eligibility: attributed narrative, dated
    # on or before the request date. Fresh evidence does not imply a valid score.
    utc_date = as_of.isoformat()
    uri = database.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        rows = dict(
            connection.execute(
                """
                SELECT ticker, MAX(date)
                FROM chunks
                WHERE date <= ?
                  AND attribution IN ('filer', 'news_title')
                  AND substr(coalesce(section, ''), -6) <> '_table'
                GROUP BY ticker
                """,
                (utc_date,),
            )
        )

    results = {}
    for ticker in tickers:
        last_date = rows.get(ticker)
        age_days = (as_of - date.fromisoformat(last_date)).days if last_date else None
        if age_days is None:
            status = "no_data"
        elif age_days > freshness_days:
            status = "stale"
        else:
            status = "fresh"
        results[ticker] = {
            "status": status,
            "last_document_date": last_date,
            "age_days": age_days,
        }
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tickers", nargs="*", help="defaults to all configured tickers")
    parser.add_argument("--config", type=Path, default=SIGNAL_ROOT / "config.yaml")
    parser.add_argument(
        "--database", type=Path, help="override the configured SQLite path"
    )
    parser.add_argument(
        "--as-of", type=date.fromisoformat, default=datetime.now(timezone.utc).date()
    )
    args = parser.parse_args()

    try:
        config_path = args.config.resolve()
        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        configured = tuple(dict.fromkeys(config["tickers"]))
        tickers = (
            tuple(dict.fromkeys(ticker.upper() for ticker in args.tickers))
            or configured
        )
        unknown = set(tickers) - set(configured)
        if unknown:
            parser.error(
                f"ticker missing from AlphaSignal config: {', '.join(sorted(unknown))}"
            )
        if not tickers:
            parser.error("AlphaSignal config has no tickers")
        freshness_days = int(config.get("sentiment", {}).get("freshness_days", 30))
        if freshness_days < 0:
            parser.error("freshness_days must be nonnegative")
        database = (
            args.database
            or config_path.parent
            / config.get("storage", {}).get("sqlite_db_path", "data/metadata.db")
        ).resolve()
        results = check_readiness(database, tickers, args.as_of, freshness_days)
    except (
        OSError,
        sqlite3.Error,
        yaml.YAMLError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
    ) as exc:
        print(f"Could not verify local AlphaSignal evidence: {exc}", file=sys.stderr)
        return 2

    ready = all(entry["status"] == "fresh" for entry in results.values())
    print(
        json.dumps(
            {
                "status": "ready" if ready else "not_ready",
                "database": str(database),
                "as_of": args.as_of.isoformat(),
                "freshness_days": freshness_days,
                "tickers": results,
            },
            indent=2,
        )
    )
    return 0 if ready else 1


if __name__ == "__main__":
    sys.exit(main())
