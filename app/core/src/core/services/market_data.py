"""Market data fetching and storage helpers."""

from __future__ import annotations

import asyncio
import re
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import TypedDict
from urllib.parse import urlparse

import httpx
from libdb.models import ManualTrade, MarketHistoryBar, MarketQuote, Position
from libshared.schemas import MarketHistoryBarOut, MarketQuoteIngest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
YAHOO_NEWS_RSS_URL = "https://feeds.finance.yahoo.com/rss/2.0/headline"
FRANKFURTER_RATE_URL = "https://api.frankfurter.dev/v2/rate/{base}/{quote}"


class _SectorSummary(TypedDict):
    position_count: int
    tickers: list[str]
    quantity: float
    currencies: set[str]
    market_value_by_currency: dict[str, float]
    unpriced_tickers: list[str]


def parse_yahoo_news_feed(payload: bytes, *, limit: int = 10) -> list[dict[str, str | None]]:
    root = ET.fromstring(payload)
    articles: list[dict[str, str | None]] = []
    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        if not title or urlparse(link).scheme not in {"http", "https"}:
            continue
        source_node = item.find("source")
        publisher = (source_node.text or "").strip() if source_node is not None else None
        pub_date = (item.findtext("pubDate") or "").strip()
        published_at: str | None = None
        if pub_date:
            try:
                published_at = parsedate_to_datetime(pub_date).astimezone(UTC).isoformat()
            except (TypeError, ValueError, OverflowError):
                published_at = None
        articles.append(
            {
                "title": title,
                "url": link,
                "publisher": publisher or None,
                "published_at": published_at,
            }
        )
        if len(articles) >= limit:
            break
    return articles


async def fetch_yahoo_news(
    symbol: str,
    *,
    limit: int = 10,
    client: httpx.AsyncClient | None = None,
) -> list[dict[str, str | None]]:
    normalized_symbol = symbol.strip().upper()
    if not re.fullmatch(r"[A-Z0-9.^=-]{1,20}", normalized_symbol):
        raise ValueError("A valid symbol is required")
    params = {"s": normalized_symbol, "region": "US", "lang": "en-US"}
    if client is None:
        async with httpx.AsyncClient(timeout=10.0) as managed_client:
            response = await managed_client.get(YAHOO_NEWS_RSS_URL, params=params)
            response.raise_for_status()
            payload = response.content
    else:
        response = await client.get(YAHOO_NEWS_RSS_URL, params=params)
        response.raise_for_status()
        payload = response.content
    return parse_yahoo_news_feed(payload, limit=limit)


def summarize_sector_positions(
    positions: Iterable[Position],
    latest_quotes: dict[str, MarketQuote] | None = None,
) -> dict[str, dict[str, object]]:
    sectors: dict[str, _SectorSummary] = {}
    for position in positions:
        sector = position.sector or "unclassified"
        entry = sectors.setdefault(
            sector,
            {
                "position_count": 0,
                "tickers": [],
                "quantity": 0.0,
                "currencies": set(),
                "market_value_by_currency": {},
                "unpriced_tickers": [],
            },
        )
        entry["position_count"] += 1
        if position.ticker not in entry["tickers"]:
            entry["tickers"].append(position.ticker)
        entry["quantity"] += float(position.quantity)
        quote = (latest_quotes or {}).get(position.ticker)
        currency = quote.currency if quote is not None else position.currency
        entry["currencies"].add(currency)
        if quote is None:
            if position.ticker not in entry["unpriced_tickers"]:
                entry["unpriced_tickers"].append(position.ticker)
        else:
            entry["market_value_by_currency"][currency] = (
                entry["market_value_by_currency"].get(currency, 0.0)
                + float(position.quantity) * float(quote.price)
            )
    serialized: dict[str, dict[str, object]] = {}
    for sector, entry in sectors.items():
        serialized[sector] = {
            "position_count": entry["position_count"],
            "tickers": sorted(entry["tickers"]),
            "quantity": entry["quantity"],
            "currencies": sorted(entry["currencies"]),
            "unpriced_tickers": sorted(entry["unpriced_tickers"]),
            "market_value_by_currency": {
                currency: round(value, 2)
                for currency, value in sorted(entry["market_value_by_currency"].items())
            },
        }
    return dict(sorted(serialized.items()))


def _to_naive_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


def _to_unix_utc(value: datetime) -> int:
    normalized = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return int(normalized.timestamp())


def build_market_quote(data: MarketQuoteIngest) -> MarketQuote:
    return MarketQuote(
        symbol=data.symbol.upper(),
        price=data.price,
        currency=data.currency,
        source=data.source,
        source_timestamp=_to_naive_utc(data.source_timestamp),
        delay_seconds=data.delay_seconds,
        confidence=data.confidence,
        warnings=data.warnings,
    )


async def fetch_yahoo_quote(
    symbol: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> MarketQuoteIngest:
    normalized_symbol = symbol.strip().upper()
    if client is None:
        async with httpx.AsyncClient(timeout=10.0) as managed_client:
            response = await managed_client.get(
                YAHOO_CHART_URL.format(symbol=normalized_symbol),
                params={"range": "5d", "interval": "1d", "includePrePost": "false"},
            )
            response.raise_for_status()
            payload = response.json()
    else:
        response = await client.get(
            YAHOO_CHART_URL.format(symbol=normalized_symbol),
            params={"range": "5d", "interval": "1d", "includePrePost": "false"},
        )
        response.raise_for_status()
        payload = response.json()

    result = _extract_yahoo_result(payload, normalized_symbol)
    meta = result.get("meta")
    if not isinstance(meta, dict):
        raise RuntimeError(f"Yahoo response meta missing for {normalized_symbol}")

    current_price = meta.get("regularMarketPrice") or meta.get("previousClose")
    timestamp = meta.get("regularMarketTime")
    currency = meta.get("currency")
    if not current_price:
        raise RuntimeError(f"No current price returned for {normalized_symbol}")

    source_timestamp = (
        datetime.fromtimestamp(timestamp, tz=UTC) if isinstance(timestamp, int | float) and timestamp > 0 else None
    )
    warnings: list[str] = []
    if source_timestamp is None:
        warnings.append("Source timestamp missing from Yahoo response")

    return MarketQuoteIngest(
        symbol=normalized_symbol,
        price=float(current_price),
        currency=str(currency).upper() if isinstance(currency, str) and currency else "USD",
        source="yahoo",
        source_timestamp=source_timestamp,
        confidence="high",
        warnings=warnings or None,
    )


async def fetch_yahoo_quotes(
    symbols: list[str],
    *,
    delay_seconds: float = 0.0,
) -> tuple[list[MarketQuoteIngest], list[str]]:
    normalized_symbols = [symbol.strip().upper() for symbol in symbols if symbol.strip()]
    stored_quotes: list[MarketQuoteIngest] = []
    failed_symbols: list[str] = []

    async with httpx.AsyncClient(timeout=10.0) as client:
        for index, symbol in enumerate(normalized_symbols):
            if index > 0 and delay_seconds > 0:
                await asyncio.sleep(delay_seconds)
            try:
                quote = await fetch_yahoo_quote(symbol, client=client)
            except Exception as exc:  # pragma: no cover - external dependency path
                failed_symbols.append(f"{symbol}: {exc}")
                continue
            stored_quotes.append(quote)

    return stored_quotes, failed_symbols


async def fetch_frankfurter_rate(
    base_currency: str,
    quote_currency: str,
    *,
    on_date: datetime | None = None,
) -> float:
    normalized_base = base_currency.strip().upper()
    normalized_quote = quote_currency.strip().upper()
    if normalized_base == normalized_quote:
        return 1.0

    params: dict[str, str] = {}
    if on_date is not None:
        params["date"] = on_date.date().isoformat()

    async with httpx.AsyncClient(timeout=10.0) as client:
        response = await client.get(
            FRANKFURTER_RATE_URL.format(base=normalized_base, quote=normalized_quote),
            params=params,
        )
        response.raise_for_status()
        payload = response.json()

    rate = payload.get("rate")
    if not isinstance(rate, int | float):
        raise RuntimeError(f"No Frankfurter FX rate returned for {normalized_base}/{normalized_quote}")
    return float(rate)


def build_weekly_checkpoint_bar(quote: MarketQuoteIngest) -> MarketHistoryBarOut:
    if quote.source_timestamp is None:
        bar_anchor = datetime.now(UTC)
    elif quote.source_timestamp.tzinfo is None:
        bar_anchor = quote.source_timestamp.replace(tzinfo=UTC)
    else:
        bar_anchor = quote.source_timestamp.astimezone(UTC)
    week_start = (bar_anchor - timedelta(days=bar_anchor.weekday())).replace(
        hour=0,
        minute=0,
        second=0,
        microsecond=0,
    )
    captured_at = datetime.now(UTC).replace(tzinfo=None)
    price = float(quote.price)
    return MarketHistoryBarOut(
        symbol=quote.symbol.upper(),
        resolution="W",
        bar_time=week_start.replace(tzinfo=None),
        open_price=price,
        high_price=price,
        low_price=price,
        close_price=price,
        volume=None,
        source=f"{quote.source}_checkpoint",
        captured_at=captured_at,
    )


async def resolve_history_start(session: AsyncSession, symbol: str) -> datetime:
    normalized_symbol = symbol.strip().upper()
    trade_result = await session.execute(
        select(ManualTrade.executed_at)
        .where(ManualTrade.ticker == normalized_symbol)
        .where(ManualTrade.action == "BUY")
        .order_by(ManualTrade.executed_at.asc())
        .limit(1)
    )
    first_trade = trade_result.scalar_one_or_none()
    if first_trade is not None:
        return first_trade

    position_result = await session.execute(
        select(Position.opened_at)
        .where(Position.ticker == normalized_symbol)
        .where(Position.opened_at.is_not(None))
        .order_by(Position.opened_at.asc())
        .limit(1)
    )
    first_position_open = position_result.scalar_one_or_none()
    if first_position_open is not None:
        return first_position_open

    raise RuntimeError(f"No first buy or opened position found for {normalized_symbol}")


async def fetch_yahoo_weekly_bars(
    symbol: str,
    started_at: datetime,
    ended_at: datetime | None = None,
) -> list[MarketHistoryBarOut]:
    ended_at = ended_at or datetime.now(UTC)
    from_unix = _to_unix_utc(started_at)
    to_unix = _to_unix_utc(ended_at)
    normalized_symbol = symbol.strip().upper()

    async with httpx.AsyncClient(timeout=15.0) as client:
        response = await client.get(
            YAHOO_CHART_URL.format(symbol=normalized_symbol),
            params={
                "period1": str(from_unix),
                "period2": str(to_unix),
                "interval": "1wk",
                "includePrePost": "false",
                "events": "div,splits",
            },
        )
        response.raise_for_status()
        payload = response.json()

    return _build_yahoo_history_bars_from_payload(symbol=normalized_symbol, resolution="W", payload=payload)


async def fetch_yahoo_daily_bars(
    symbol: str,
    started_at: datetime,
    ended_at: datetime | None = None,
) -> list[MarketHistoryBarOut]:
    ended_at = ended_at or datetime.now(UTC)
    from_unix = _to_unix_utc(started_at)
    to_unix = _to_unix_utc(ended_at)
    normalized_symbol = symbol.strip().upper()

    async with httpx.AsyncClient(timeout=15.0) as client:
        response = await client.get(
            YAHOO_CHART_URL.format(symbol=normalized_symbol),
            params={
                "period1": str(from_unix),
                "period2": str(to_unix),
                "interval": "1d",
                "includePrePost": "false",
                "events": "div,splits",
            },
        )
        response.raise_for_status()
        payload = response.json()

    return _build_yahoo_history_bars_from_payload(symbol=normalized_symbol, resolution="D", payload=payload)


def _build_history_bars_from_payload(
    symbol: str,
    resolution: str,
    payload: dict[str, object],
) -> list[MarketHistoryBarOut]:
    timestamps = payload.get("t")
    opens = payload.get("o")
    highs = payload.get("h")
    lows = payload.get("l")
    closes = payload.get("c")
    volumes = payload.get("v")

    if not all(isinstance(series, list) for series in [timestamps, opens, highs, lows, closes]):
        raise RuntimeError(f"Incomplete candle payload returned for {symbol}")

    volume_series: Iterable[object | None]
    if isinstance(volumes, list):
        volume_series = volumes
    else:
        volume_series = [None] * len(timestamps)

    captured_at = datetime.now(UTC).replace(tzinfo=None)
    bars: list[MarketHistoryBarOut] = []
    for timestamp, open_price, high_price, low_price, close_price, volume in zip(
        timestamps,
        opens,
        highs,
        lows,
        closes,
        volume_series,
        strict=False,
    ):
        if not isinstance(timestamp, int | float):
            continue
        bars.append(
            MarketHistoryBarOut(
                symbol=symbol.upper(),
                resolution=resolution,
                bar_time=datetime.fromtimestamp(timestamp, tz=UTC).replace(tzinfo=None),
                open_price=float(open_price),
                high_price=float(high_price),
                low_price=float(low_price),
                close_price=float(close_price),
                volume=float(volume) if isinstance(volume, int | float) else None,
                source="market_api",
                captured_at=captured_at,
            )
        )
    return bars


def _extract_yahoo_result(payload: dict[str, object], symbol: str) -> dict[str, object]:
    chart = payload.get("chart")
    if not isinstance(chart, dict):
        raise RuntimeError(f"Yahoo chart payload missing for {symbol}")

    error = chart.get("error")
    if error:
        raise RuntimeError(f"Yahoo returned an error for {symbol}: {error}")

    results = chart.get("result")
    if not isinstance(results, list) or not results or not isinstance(results[0], dict):
        raise RuntimeError(f"No Yahoo chart result returned for {symbol}")
    return results[0]


def _build_yahoo_history_bars_from_payload(
    symbol: str,
    resolution: str,
    payload: dict[str, object],
) -> list[MarketHistoryBarOut]:
    result = _extract_yahoo_result(payload, symbol)
    timestamps = result.get("timestamp")
    indicators = result.get("indicators")
    if not isinstance(timestamps, list) or not isinstance(indicators, dict):
        raise RuntimeError(f"Incomplete Yahoo candle payload returned for {symbol}")

    quote_list = indicators.get("quote")
    if not isinstance(quote_list, list) or not quote_list or not isinstance(quote_list[0], dict):
        raise RuntimeError(f"Yahoo quote indicators missing for {symbol}")

    quote = quote_list[0]
    opens = quote.get("open")
    highs = quote.get("high")
    lows = quote.get("low")
    closes = quote.get("close")
    volumes = quote.get("volume")

    if not all(isinstance(series, list) for series in [opens, highs, lows, closes]):
        raise RuntimeError(f"Incomplete Yahoo OHLC payload returned for {symbol}")

    volume_series: Iterable[object | None]
    if isinstance(volumes, list):
        volume_series = volumes
    else:
        volume_series = [None] * len(timestamps)

    captured_at = datetime.now(UTC).replace(tzinfo=None)
    bars: list[MarketHistoryBarOut] = []
    for timestamp, open_price, high_price, low_price, close_price, volume in zip(
        timestamps,
        opens,
        highs,
        lows,
        closes,
        volume_series,
        strict=False,
    ):
        if not isinstance(timestamp, int | float):
            continue
        if not all(isinstance(value, int | float) for value in [open_price, high_price, low_price, close_price]):
            continue
        bars.append(
            MarketHistoryBarOut(
                symbol=symbol.upper(),
                resolution=resolution,
                bar_time=datetime.fromtimestamp(timestamp, tz=UTC).replace(tzinfo=None),
                open_price=float(open_price),
                high_price=float(high_price),
                low_price=float(low_price),
                close_price=float(close_price),
                volume=float(volume) if isinstance(volume, int | float) else None,
                source="yahoo",
                captured_at=captured_at,
            )
        )
    if not bars:
        raise RuntimeError(f"No usable Yahoo weekly history returned for {symbol}")
    return bars


async def upsert_history_bars(
    session: AsyncSession,
    bars: list[MarketHistoryBarOut],
) -> list[MarketHistoryBar]:
    stored: list[MarketHistoryBar] = []
    for bar in bars:
        result = await session.execute(
            select(MarketHistoryBar)
            .where(MarketHistoryBar.symbol == bar.symbol)
            .where(MarketHistoryBar.resolution == bar.resolution)
            .where(MarketHistoryBar.bar_time == bar.bar_time)
            .limit(1)
        )
        existing = result.scalar_one_or_none()
        record = existing or MarketHistoryBar(
            symbol=bar.symbol,
            resolution=bar.resolution,
            bar_time=bar.bar_time,
            open_price=bar.open_price,
            high_price=bar.high_price,
            low_price=bar.low_price,
            close_price=bar.close_price,
            volume=bar.volume,
            source=bar.source,
            captured_at=bar.captured_at,
        )
        record.open_price = bar.open_price
        record.high_price = bar.high_price
        record.low_price = bar.low_price
        record.close_price = bar.close_price
        record.volume = bar.volume
        record.source = bar.source
        record.captured_at = bar.captured_at
        session.add(record)
        stored.append(record)
    await session.commit()
    for record in stored:
        await session.refresh(record)
    return stored
