from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from core.app import readiness
from core.services.jobs import sanitize_incident_error
from core.services.market_data import (
    _build_yahoo_history_bars_from_payload,
    fetch_yahoo_news,
    parse_yahoo_news_feed,
    summarize_sector_positions,
)
from core.services.review import _horizon_close, trade_review_assessment
from fastapi import HTTPException
from libdb.models import Position


def _rss() -> bytes:
    return b"""<?xml version="1.0" encoding="UTF-8"?>
<rss><channel>
<item>
<title>AMD expands its AI roadmap</title>
<link>https://example.com/amd-ai</link>
<source url="https://example.com">Example News</source>
<pubDate>Tue, 07 Dec 2026 20:30:00 GMT</pubDate>
</item>
</channel></rss>"""


def test_parse_yahoo_news_feed_returns_sourced_articles() -> None:
    articles = parse_yahoo_news_feed(_rss())

    assert articles == [
        {
            "title": "AMD expands its AI roadmap",
            "url": "https://example.com/amd-ai",
            "publisher": "Example News",
            "published_at": "2026-12-07T20:30:00+00:00",
        }
    ]


def test_yahoo_daily_history_parser_preserves_close_and_resolution() -> None:
    payload = {
        "chart": {
            "result": [
                {
                    "timestamp": [1798893000],
                    "indicators": {
                        "quote": [
                            {
                                "open": [100],
                                "high": [112],
                                "low": [98],
                                "close": [110],
                                "volume": [12345],
                            }
                        ]
                    },
                }
            ],
            "error": None,
        }
    }

    bars = _build_yahoo_history_bars_from_payload(
        symbol="AMD",
        resolution="D",
        payload=payload,
    )

    assert len(bars) == 1
    assert bars[0].resolution == "D"
    assert bars[0].close_price == 110
    assert bars[0].source == "yahoo"


@pytest.mark.asyncio
async def test_fetch_yahoo_news_rejects_malformed_symbols() -> None:
    with pytest.raises(ValueError, match="valid symbol"):
        await fetch_yahoo_news("AMD,https://example.com")


def test_summarize_sector_positions_groups_holdings() -> None:
    positions = [
        Position(
            id=uuid4(),
            account_type="personal",
            ticker="AMD",
            quantity=2,
            average_price=100,
            broker="XTB",
            currency="USD",
            sector="semis",
            opened_at=datetime.now(UTC),
        ),
        Position(
            id=uuid4(),
            account_type="personal",
            ticker="ASML",
            quantity=1,
            average_price=500,
            broker="XTB",
            currency="EUR",
            sector="semis",
            opened_at=datetime.now(UTC),
        ),
    ]

    summary = summarize_sector_positions(positions)

    assert summary["semis"]["position_count"] == 2
    assert summary["semis"]["tickers"] == ["AMD", "ASML"]
    assert summary["semis"]["quantity"] == 3
    assert summary["semis"]["currencies"] == ["EUR", "USD"]
    assert summary["semis"]["market_value_by_currency"] == {}
    assert summary["semis"]["unpriced_tickers"] == ["AMD", "ASML"]


def test_summarize_sector_positions_uses_quotes_without_mixing_currencies() -> None:
    position = Position(
        id=uuid4(),
        account_type="personal",
        ticker="ASML",
        quantity=2,
        average_price=500,
        broker="XTB",
        currency="EUR",
        sector="semis",
    )
    quote = type("Quote", (), {"currency": "USD", "price": 600})()

    summary = summarize_sector_positions([position], {"ASML": quote})

    assert summary["semis"]["market_value_by_currency"] == {"USD": 1200.0}
    assert summary["semis"]["unpriced_tickers"] == []


def test_horizon_close_uses_first_available_close_after_target_date() -> None:
    executed_at = datetime(2026, 12, 1, 21, tzinfo=UTC)
    bars = [
        {"bar_time": datetime(2026, 12, 2, 14, 30, tzinfo=UTC), "close_price": 105},
        {"bar_time": datetime(2026, 12, 3, 14, 30, tzinfo=UTC), "close_price": 108},
    ]

    close = _horizon_close(
        bars,
        executed_at=executed_at,
        days=1,
        now=datetime(2026, 12, 4, tzinfo=UTC),
    )

    assert close == 105


@pytest.mark.parametrize(
    ("action", "price", "assessment", "was_good"),
    [
        ("BUY", 110, "positive", True),
        ("BUY", 90, "negative", False),
        ("SELL", 90, "positive", True),
        ("SELL", 110, "negative", False),
        ("BUY", 100.05, "neutral", None),
    ],
)
def test_trade_review_assessment_is_directional(action, price, assessment, was_good) -> None:
    result = trade_review_assessment(
        action=action,
        entry_price=100,
        prices={1: price},
    )

    assert result[:2] == (assessment, was_good)


class ReadySession:
    def __init__(self) -> None:
        self.values = [3, 2, 1, 1]

    async def execute(self, _statement):
        return object()

    async def scalar(self, _statement):
        return self.values.pop(0)


class FailingSession:
    async def execute(self, _statement):
        raise RuntimeError("database offline")


@pytest.mark.asyncio
async def test_readiness_reports_database_and_job_counts() -> None:
    session = ReadySession()

    result = await readiness(session)

    assert result["status"] == "ready"
    assert result["database"] == "connected"
    assert result["jobs"]["queued"] == 3
    assert result["jobs"]["running"] == 2
    assert result["jobs"]["failed"] == 1
    assert result["jobs"]["failed_alerts_pending"] == 1


@pytest.mark.asyncio
async def test_readiness_returns_503_when_database_is_unavailable() -> None:
    with pytest.raises(HTTPException) as exc:
        await readiness(FailingSession())

    assert exc.value.status_code == 503


def test_sanitize_incident_error_redacts_urls_and_secrets() -> None:
    error = "request failed https://example.com token=top-secret password: hunter2"

    summary = sanitize_incident_error(error)

    assert "https://" not in summary
    assert "top-secret" not in summary
    assert "hunter2" not in summary
