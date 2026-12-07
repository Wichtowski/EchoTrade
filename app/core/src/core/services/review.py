from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from libdb.models import (
    ExecutedTrade,
    InvestmentPlan,
    InvestmentPlanTarget,
    ManualTrade,
    MarketQuote,
    OpportunityScan,
    PortfolioSnapshot,
    Position,
    PostTradeReview,
    WeeklyReview,
)
from libshared.schemas import (
    BrowserCaptureProvider,
    OpportunityCandidateOut,
    OpportunityScanOut,
    OpportunityScanRunRequest,
    PostTradeReviewOut,
    TradeAction,
    WeeklyReviewOut,
    WeeklyReviewPositionInsight,
    WeeklyReviewRunRequest,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.services.browser_capture import (
    extract_latest_capture_close,
    get_latest_capture_document,
)
from core.services.market_data import fetch_yahoo_daily_bars
from core.services.paper import quote_is_fresh, utc
from core.services.portfolio import build_snapshot_payload, latest_quote_map


def _as_float(value: Decimal | float | int | None) -> float:
    if value is None:
        return 0.0
    return float(value)


def _bar_time(bar: Any) -> datetime:
    value = bar.bar_time if hasattr(bar, "bar_time") else bar["bar_time"]
    return utc(value)


def _bar_close(bar: Any) -> float:
    value = bar.close_price if hasattr(bar, "close_price") else bar["close_price"]
    return float(value)


def _horizon_close(
    bars: list[Any],
    *,
    executed_at: datetime,
    days: int,
    now: datetime,
) -> float | None:
    target = utc(executed_at) + timedelta(days=days)
    if utc(now) < target:
        return None
    latest_acceptable = target + timedelta(days=7)
    eligible = [
        bar
        for bar in bars
        if target.date() <= _bar_time(bar).date() <= latest_acceptable.date()
    ]
    if not eligible:
        return None
    return _bar_close(min(eligible, key=_bar_time))


def _due_missing_horizons(
    *,
    executed_at: datetime,
    now: datetime,
    prices: dict[int, float | None],
) -> list[int]:
    return [
        horizon
        for horizon, price in prices.items()
        if price is None and utc(now) >= utc(executed_at) + timedelta(days=horizon)
    ]


def trade_review_assessment(
    *,
    action: str,
    entry_price: float,
    prices: dict[int, float | None],
) -> tuple[str | None, bool | None, dict[int, float]]:
    measured_returns: dict[int, float] = {}
    for horizon, price in prices.items():
        if price is None or entry_price <= 0:
            continue
        raw_return = price / entry_price - 1
        measured_returns[horizon] = raw_return if action == TradeAction.BUY.value else -raw_return
    if not measured_returns:
        return None, None, {}
    latest_return = measured_returns[max(measured_returns)]
    if abs(latest_return) < 0.001:
        return "neutral", None, measured_returns
    if latest_return > 0:
        return "positive", True, measured_returns
    return "negative", False, measured_returns


def serialize_post_trade_review(
    review: PostTradeReview, trade: ExecutedTrade
) -> PostTradeReviewOut:
    prices = {
        1: None if review.price_after_1d is None else _as_float(review.price_after_1d),
        7: None if review.price_after_7d is None else _as_float(review.price_after_7d),
        30: None if review.price_after_30d is None else _as_float(review.price_after_30d),
    }
    _, _, measured_returns = trade_review_assessment(
        action=trade.action,
        entry_price=_as_float(trade.price),
        prices=prices,
    )
    return PostTradeReviewOut(
        id=review.id,
        trade_id=trade.id,
        ticker=trade.ticker,
        action=TradeAction(trade.action),
        executed_at=utc(trade.executed_at),
        quantity=_as_float(trade.quantity),
        entry_price=_as_float(trade.price),
        review_date=utc(review.review_date),
        price_after_1d=prices[1],
        price_after_7d=prices[7],
        price_after_30d=prices[30],
        return_after_1d_pct=None if 1 not in measured_returns else round(measured_returns[1] * 100, 4),
        return_after_7d_pct=None if 7 not in measured_returns else round(measured_returns[7] * 100, 4),
        return_after_30d_pct=None if 30 not in measured_returns else round(measured_returns[30] * 100, 4),
        assessment=review.assessment,
        was_decision_good=review.was_decision_good,
        notes=review.notes,
    )


async def _apply_trade_review(
    session: AsyncSession,
    trade: ExecutedTrade,
    bars: list[Any],
    *,
    now: datetime,
    commit: bool,
) -> PostTradeReview:
    review = await session.scalar(
        select(PostTradeReview)
        .where(PostTradeReview.trade_id == trade.id)
        .order_by(PostTradeReview.created_at.desc())
        .limit(1)
    )
    if review is None:
        review = PostTradeReview(
            user_id=trade.user_id,
            trade_id=trade.id,
            review_date=utc(now).replace(tzinfo=None),
        )
        session.add(review)

    updated = False
    for horizon, field in (
        (1, "price_after_1d"),
        (7, "price_after_7d"),
        (30, "price_after_30d"),
    ):
        if getattr(review, field) is not None:
            continue
        price = _horizon_close(bars, executed_at=trade.executed_at, days=horizon, now=now)
        if price is not None:
            setattr(review, field, price)
            updated = True

    prices = {
        1: None if review.price_after_1d is None else _as_float(review.price_after_1d),
        7: None if review.price_after_7d is None else _as_float(review.price_after_7d),
        30: None if review.price_after_30d is None else _as_float(review.price_after_30d),
    }
    assessment, was_good, returns = trade_review_assessment(
        action=trade.action,
        entry_price=_as_float(trade.price),
        prices=prices,
    )
    review.assessment = assessment
    review.was_decision_good = was_good
    review.mistake_type = None
    note_parts = (
        [
            "Paper-trade outcome by elapsed horizon: "
            + ", ".join(
                f"{horizon}d {value * 100:+.2f}%" for horizon, value in sorted(returns.items())
            )
        ]
        if returns
        else []
    )
    missing_horizons = _due_missing_horizons(
        executed_at=trade.executed_at,
        now=now,
        prices=prices,
    )
    if missing_horizons:
        note_parts.append(
            "No daily close available yet for elapsed "
            + ", ".join(f"{horizon}d" for horizon in missing_horizons)
            + " horizon(s)."
        )
    if not note_parts:
        note_parts.append("Waiting for the first available post-trade daily close.")
    review.notes = " ".join(note_parts)
    if updated:
        review.review_date = utc(now).replace(tzinfo=None)
    if commit:
        await session.commit()
        await session.refresh(review)
    else:
        await session.flush()
    return review


async def run_trade_review(
    session: AsyncSession,
    trade_id: UUID,
    *,
    user_id: UUID,
    now: datetime | None = None,
    commit: bool = True,
) -> PostTradeReview:
    trade = await session.scalar(
        select(ExecutedTrade)
        .where(
            ExecutedTrade.id == trade_id,
            ExecutedTrade.user_id == user_id,
            ExecutedTrade.paper_account_id.is_not(None),
            ExecutedTrade.status == "paper_filled",
        )
        .with_for_update()
    )
    if trade is None:
        raise ValueError(f"Paper trade {trade_id} not found")
    existing = await session.scalar(
        select(PostTradeReview)
        .where(PostTradeReview.trade_id == trade.id)
        .order_by(PostTradeReview.created_at.desc())
        .limit(1)
    )
    if (
        existing is not None
        and existing.price_after_1d is not None
        and existing.price_after_7d is not None
        and existing.price_after_30d is not None
    ):
        return existing
    now = now or datetime.now(UTC)
    start = utc(trade.executed_at) - timedelta(days=1)
    end = min(utc(now), utc(trade.executed_at) + timedelta(days=38))
    bars = await fetch_yahoo_daily_bars(trade.ticker, start, end)
    return await _apply_trade_review(session, trade, bars, now=now, commit=commit)


async def run_recent_trade_reviews(
    session: AsyncSession,
    user_id: UUID,
    *,
    now: datetime | None = None,
) -> int:
    now = now or datetime.now(UTC)
    start = utc(now) - timedelta(days=45)
    trades = list(
        (
            await session.scalars(
                select(ExecutedTrade)
                .where(
                    ExecutedTrade.user_id == user_id,
                    ExecutedTrade.paper_account_id.is_not(None),
                    ExecutedTrade.status == "paper_filled",
                    ExecutedTrade.executed_at >= start.replace(tzinfo=None),
                    ExecutedTrade.executed_at <= utc(now).replace(tzinfo=None),
                )
                .order_by(ExecutedTrade.executed_at.asc())
            )
        ).all()
    )
    reviews = list(
        (
            await session.scalars(
                select(PostTradeReview)
                .where(PostTradeReview.trade_id.in_([trade.id for trade in trades]))
                .order_by(PostTradeReview.created_at.desc())
            )
        ).all()
    ) if trades else []
    latest_reviews: dict[UUID, PostTradeReview] = {}
    for review in reviews:
        latest_reviews.setdefault(review.trade_id, review)
    trades = [
        trade
        for trade in trades
        if (
            (review := latest_reviews.get(trade.id)) is None
            or review.price_after_1d is None
            or review.price_after_7d is None
            or review.price_after_30d is None
        )
    ]
    await session.commit()
    bars_by_symbol: dict[str, list[Any]] = {}
    for trade in trades:
        if trade.ticker not in bars_by_symbol:
            bars_by_symbol[trade.ticker] = await fetch_yahoo_daily_bars(
                trade.ticker,
                start,
                utc(now),
            )
    reviewed_count = 0
    for trade in trades:
        locked_trade = await session.scalar(
            select(ExecutedTrade)
            .where(
                ExecutedTrade.id == trade.id,
                ExecutedTrade.user_id == user_id,
                ExecutedTrade.paper_account_id.is_not(None),
                ExecutedTrade.status == "paper_filled",
            )
            .with_for_update()
        )
        if locked_trade is None:
            continue
        existing = await session.scalar(
            select(PostTradeReview)
            .where(PostTradeReview.trade_id == locked_trade.id)
            .order_by(PostTradeReview.created_at.desc())
            .limit(1)
        )
        if (
            existing is not None
            and existing.price_after_1d is not None
            and existing.price_after_7d is not None
            and existing.price_after_30d is not None
        ):
            continue
        await _apply_trade_review(
            session,
            locked_trade,
            bars_by_symbol[locked_trade.ticker],
            now=now,
            commit=False,
        )
        reviewed_count += 1
    await session.commit()
    return reviewed_count


async def _build_quote_map_with_capture_fallback(
    positions: list[Position],
    session: AsyncSession,
) -> dict[str, MarketQuote]:
    quote_result = await session.execute(select(MarketQuote))
    quote_map = latest_quote_map(list(quote_result.scalars().all()))

    missing_positions = [position for position in positions if position.ticker not in quote_map]
    for position in missing_positions:
        document = await get_latest_capture_document(BrowserCaptureProvider.CNBC, position.ticker)
        if document is None:
            continue
        latest_close = extract_latest_capture_close(document.document)
        if latest_close is None:
            continue
        quote_map[position.ticker] = MarketQuote(
            symbol=position.ticker,
            price=latest_close,
            currency=position.currency,
            source="cnbc_capture",
            source_timestamp=None,
            received_at=datetime.now(UTC),
            delay_seconds=None,
            confidence="medium",
            warnings=None,
        )
    return quote_map


def summarize_weekly_review(
    *,
    positions_payload: dict[str, dict[str, Any]],
    current_allocation: dict[str, float],
    current_warnings: list[str],
    previous_total_value: float | None,
    previous_allocation: dict[str, float] | None,
    recent_trades: list[ManualTrade],
    period_start: datetime,
    period_end: datetime,
) -> dict[str, Any]:
    buy_count = sum(1 for trade in recent_trades if trade.action == "BUY")
    sell_count = sum(1 for trade in recent_trades if trade.action == "SELL")
    due_review_tickers = sorted(
        {
            trade.ticker
            for trade in recent_trades
            if trade.review_date is not None and utc(trade.review_date) <= utc(period_end)
        }
    )

    insights: list[dict[str, Any]] = []
    for ticker, payload in positions_payload.items():
        market_value = float(payload.get("market_value", 0.0) or 0.0)
        pnl = float(payload.get("pnl", 0.0) or 0.0)
        current_pct = float(current_allocation.get(ticker, 0.0))
        previous_pct = (
            float((previous_allocation or {}).get(ticker, 0.0))
            if previous_allocation is not None
            else None
        )
        allocation_change = None if previous_pct is None else round(current_pct - previous_pct, 2)
        insights.append(
            {
                "ticker": ticker,
                "market_value": round(market_value, 2),
                "pnl": round(pnl, 2),
                "allocation_pct": round(current_pct, 2),
                "allocation_change_pct": allocation_change,
                "sector": payload.get("sector"),
            }
        )

    top_winners = sorted(insights, key=lambda item: item["pnl"], reverse=True)[:3]
    top_losers = sorted(insights, key=lambda item: item["pnl"])[:3]

    concentration_changes: dict[str, float] = {}
    for ticker in sorted(set(current_allocation) | set(previous_allocation or {})):
        previous_pct = float((previous_allocation or {}).get(ticker, 0.0))
        current_pct = float(current_allocation.get(ticker, 0.0))
        concentration_changes[ticker] = round(current_pct - previous_pct, 2)

    summary_parts = [
        f"Weekly review for {period_start.date()} to {period_end.date()}",
        f"{len(recent_trades)} trades",
    ]
    total_value = round(sum(float(payload.get("market_value", 0.0) or 0.0) for payload in positions_payload.values()), 2)
    if previous_total_value is not None:
        change = round(total_value - previous_total_value, 2)
        direction = "up" if change >= 0 else "down"
        summary_parts.append(f"portfolio value {direction} {abs(change):.2f}")
    summary = ", ".join(summary_parts) + "."

    insight_lines: list[str] = []
    if top_winners:
        winner = top_winners[0]
        insight_lines.append(
            f"Best holding this week: {winner['ticker']} with P/L {winner['pnl']:.2f}."
        )
    if top_losers:
        loser = top_losers[0]
        insight_lines.append(
            f"Weakest holding this week: {loser['ticker']} with P/L {loser['pnl']:.2f}."
        )
    if concentration_changes:
        drift_ticker = max(concentration_changes, key=lambda ticker: abs(concentration_changes[ticker]))
        drift_value = concentration_changes[drift_ticker]
        if drift_value != 0:
            insight_lines.append(
                f"Largest allocation drift: {drift_ticker} moved {drift_value:+.2f} percentage points."
            )
    if due_review_tickers:
        insight_lines.append(
            f"Review follow-up due for: {', '.join(due_review_tickers)}."
        )
    if previous_total_value is None:
        insight_lines.append("No prior comparable snapshot was available for week-over-week comparison.")

    return {
        "buy_count": buy_count,
        "sell_count": sell_count,
        "top_winners": top_winners,
        "top_losers": top_losers,
        "concentration_changes": concentration_changes,
        "due_review_tickers": due_review_tickers,
        "warnings": current_warnings,
        "summary": summary,
        "insights": insight_lines,
        "total_value": total_value,
        "total_value_change": None if previous_total_value is None else round(total_value - previous_total_value, 2),
    }


def rank_opportunity_candidates(
    *,
    tickers: list[str],
    positions_by_ticker: dict[str, Position],
    target_payloads: dict[str, dict[str, Any]],
    quote_payloads: dict[str, dict[str, Any]],
    chart_payloads: dict[str, dict[str, Any] | None],
    due_review_tickers: set[str],
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for ticker in tickers:
        position = positions_by_ticker.get(ticker)
        target = target_payloads.get(ticker)
        quote = quote_payloads.get(ticker)
        chart_document = chart_payloads.get(ticker)
        has_chart = chart_document is not None
        latest_price = None
        has_fresh_quote = quote is not None and bool(quote.get("fresh", False))
        if quote is not None:
            latest_price = quote["price"]
        elif chart_document is not None:
            latest_price = chart_document.get("latest_close")

        held = position is not None
        target_weight_pct = None if target is None else target.get("weight_pct")
        currency = None
        sector = None
        if quote is not None:
            currency = quote.get("currency")
        elif position is not None:
            currency = position.currency
        elif target is not None:
            currency = target.get("currency")
        if position is not None and position.sector:
            sector = position.sector
        elif target is not None:
            sector = target.get("sector")

        notes: list[str] = []
        score = 0.0
        if target is not None:
            notes.append("Tracked in an investment plan target list.")
            score += 20
        if held:
            notes.append("Already held in the portfolio.")
            score += 6
        else:
            notes.append("Not currently held.")
            score += 12
        if has_fresh_quote:
            notes.append("Fresh market quote available.")
            score += 10
        else:
            notes.append("Fresh quote missing; using research context only.")
            score -= 8
        if has_chart:
            notes.append("Browser chart context available.")
            score += 6
        if ticker in due_review_tickers:
            notes.append("Follow-up review date is due or overdue.")
            score += 4

        market_value = None
        if held and latest_price is not None:
            market_value = round(_as_float(position.quantity) * float(latest_price), 2)

        source = "manual_input"
        if target is not None:
            source = "plan_target"
        elif held:
            source = "held_position"

        candidates.append(
            {
                "ticker": ticker,
                "sector": sector,
                "currency": currency,
                "source": source,
                "held": held,
                "has_fresh_quote": has_fresh_quote,
                "has_chart": has_chart,
                "latest_price": None if latest_price is None else round(float(latest_price), 4),
                "market_value": market_value,
                "target_weight_pct": None if target_weight_pct is None else round(float(target_weight_pct), 2),
                "thesis_due": ticker in due_review_tickers,
                "score": round(score, 2),
                "notes": notes,
            }
        )

    return sorted(candidates, key=lambda item: (-item["score"], item["ticker"]))


async def create_weekly_review(
    session: AsyncSession,
    data: WeeklyReviewRunRequest,
    *,
    user_id: UUID,
    commit: bool = True,
) -> WeeklyReview:
    now = datetime.now(UTC)
    period_end = now
    period_start = now - timedelta(days=data.period_days)

    positions_result = await session.execute(
        select(Position).where(Position.account_type == data.account_type.value, Position.user_id == user_id)
    )
    trades_result = await session.execute(
        select(ManualTrade)
        .where(ManualTrade.account_type == data.account_type.value, ManualTrade.user_id == user_id)
        .order_by(ManualTrade.executed_at.asc())
    )
    positions = list(positions_result.scalars().all())
    trades = list(trades_result.scalars().all())
    quote_map = await _build_quote_map_with_capture_fallback(positions, session)
    _, positions_payload, allocation, risk = await build_snapshot_payload(
        positions,
        quote_map,
        trades=trades,
        reporting_currency=data.reporting_currency,
    )

    previous_snapshot_result = await session.execute(
        select(PortfolioSnapshot)
        .where(
            PortfolioSnapshot.account_type == data.account_type.value,
            PortfolioSnapshot.user_id == user_id,
            PortfolioSnapshot.currency == risk.currency,
            PortfolioSnapshot.created_at < period_start.replace(tzinfo=None),
        )
        .order_by(PortfolioSnapshot.created_at.desc())
        .limit(1)
    )
    previous_snapshot = previous_snapshot_result.scalar_one_or_none()
    recent_trades = [trade for trade in trades if period_start <= utc(trade.executed_at) <= period_end]

    details = summarize_weekly_review(
        positions_payload=positions_payload,
        current_allocation=risk.ticker_allocation,
        current_warnings=risk.warnings,
        previous_total_value=_as_float(previous_snapshot.total_value) if previous_snapshot else None,
        previous_allocation=previous_snapshot.allocation if previous_snapshot else None,
        recent_trades=recent_trades,
        period_start=period_start,
        period_end=period_end,
    )

    review = WeeklyReview(
        user_id=user_id,
        account_type=data.account_type.value,
        period_start=period_start.replace(tzinfo=None),
        period_end=period_end.replace(tzinfo=None),
        reporting_currency=risk.currency,
        total_value=details["total_value"],
        total_value_change=details["total_value_change"],
        trade_count=len(recent_trades),
        summary=details["summary"],
        insights={
            "buy_count": details["buy_count"],
            "sell_count": details["sell_count"],
            "top_winners": details["top_winners"],
            "top_losers": details["top_losers"],
            "concentration_changes": details["concentration_changes"],
            "due_review_tickers": details["due_review_tickers"],
            "insights": details["insights"],
        },
        warnings=details["warnings"],
    )
    session.add(review)
    if commit:
        await session.commit()
    else:
        await session.flush()
    await session.refresh(review)
    return review


def serialize_weekly_review(review: WeeklyReview) -> WeeklyReviewOut:
    insights = review.insights or {}
    return WeeklyReviewOut(
        id=review.id,
        created_at=review.created_at,
        account_type=review.account_type,
        period_start=review.period_start,
        period_end=review.period_end,
        reporting_currency=review.reporting_currency,
        total_value=_as_float(review.total_value),
        total_value_change=None if review.total_value_change is None else _as_float(review.total_value_change),
        trade_count=review.trade_count,
        buy_count=int(insights.get("buy_count", 0)),
        sell_count=int(insights.get("sell_count", 0)),
        top_winners=[WeeklyReviewPositionInsight.model_validate(item) for item in insights.get("top_winners", [])],
        top_losers=[WeeklyReviewPositionInsight.model_validate(item) for item in insights.get("top_losers", [])],
        concentration_changes={
            key: float(value) for key, value in dict(insights.get("concentration_changes", {})).items()
        },
        due_review_tickers=list(insights.get("due_review_tickers", [])),
        warnings=list(review.warnings or []),
        summary=review.summary,
        insights=list(insights.get("insights", [])),
    )


async def create_opportunity_scan(
    session: AsyncSession,
    data: OpportunityScanRunRequest,
    *,
    user_id: UUID,
    commit: bool = True,
) -> OpportunityScan:
    if data.plan_id is not None:
        plan = await session.get(InvestmentPlan, data.plan_id)
        if plan is None or plan.user_id != user_id:
            raise ValueError("Investment plan not found")

    positions_result = await session.execute(
        select(Position).where(Position.account_type == data.account_type.value, Position.user_id == user_id)
    )
    trades_result = await session.execute(
        select(ManualTrade)
        .where(ManualTrade.account_type == data.account_type.value, ManualTrade.user_id == user_id)
        .order_by(ManualTrade.executed_at.desc())
    )
    targets_query = (
        select(InvestmentPlanTarget)
        .join(InvestmentPlan, InvestmentPlan.id == InvestmentPlanTarget.plan_id)
        .where(InvestmentPlan.user_id == user_id)
    )
    if data.plan_id is not None:
        targets_query = targets_query.where(InvestmentPlanTarget.plan_id == data.plan_id)
    targets_result = await session.execute(targets_query)

    positions = list(positions_result.scalars().all())
    trades = list(trades_result.scalars().all())
    targets = list(targets_result.scalars().all())
    positions_by_ticker = {position.ticker: position for position in positions}

    tickers: list[str] = []
    warnings: list[str] = []
    if data.tickers:
        tickers = sorted({ticker.strip().upper() for ticker in data.tickers if ticker.strip()})
    elif targets:
        tickers = sorted({target.ticker.strip().upper() for target in targets})
    else:
        tickers = sorted({position.ticker.strip().upper() for position in positions})
        warnings.append("No explicit tickers or plan targets were provided; scanning current holdings instead.")

    quote_result = await session.execute(select(MarketQuote))
    latest_quotes = latest_quote_map(list(quote_result.scalars().all()))
    target_payloads = {
        target.ticker.upper(): {
            "weight_pct": _as_float(target.weight_pct),
            "sector": target.sector,
            "currency": target.currency,
        }
        for target in targets
    }
    quote_payloads = {
        symbol.upper(): {
            "price": _as_float(quote.price),
            "currency": quote.currency,
            "source": quote.source,
            "fresh": quote_is_fresh(quote, datetime.now(UTC)),
        }
        for symbol, quote in latest_quotes.items()
    }
    due_review_tickers = {
        trade.ticker
        for trade in trades
        if trade.review_date is not None and utc(trade.review_date) <= datetime.now(UTC)
    }

    chart_payloads: dict[str, dict[str, Any] | None] = {}
    for ticker in tickers:
        document = await get_latest_capture_document(BrowserCaptureProvider.CNBC, ticker)
        if document is None:
            chart_payloads[ticker] = None
            continue
        chart_payloads[ticker] = {
            "latest_close": extract_latest_capture_close(document.document),
            "document_id": document.document_id,
        }

    candidates = rank_opportunity_candidates(
        tickers=tickers,
        positions_by_ticker=positions_by_ticker,
        target_payloads=target_payloads,
        quote_payloads=quote_payloads,
        chart_payloads=chart_payloads,
        due_review_tickers=due_review_tickers,
    )[: data.limit]

    if not candidates:
        warnings.append("No candidates were available for the requested scan inputs.")
    if any(not candidate["has_fresh_quote"] for candidate in candidates):
        warnings.append("Some candidates are missing fresh quotes and rely on supporting context only.")

    scan = OpportunityScan(
        user_id=user_id,
        account_type=data.account_type.value,
        cadence=data.cadence,
        plan_id=data.plan_id,
        summary=f"Opportunity scan reviewed {len(tickers)} tickers and returned {len(candidates)} candidates.",
        tickers=tickers,
        candidates=candidates,
        warnings=warnings,
    )
    session.add(scan)
    if commit:
        await session.commit()
    else:
        await session.flush()
    await session.refresh(scan)
    return scan


def serialize_opportunity_scan(scan: OpportunityScan) -> OpportunityScanOut:
    return OpportunityScanOut(
        id=scan.id,
        created_at=scan.created_at,
        account_type=scan.account_type,
        cadence=scan.cadence,
        plan_id=scan.plan_id,
        candidate_count=len(scan.candidates or []),
        summary=scan.summary,
        warnings=list(scan.warnings or []),
        tickers=list(scan.tickers or []),
        candidates=[OpportunityCandidateOut.model_validate(item) for item in (scan.candidates or [])],
    )
