# EchoTrade implementation roadmap

This roadmap turns the repository's most useful gaps into small, independently
shippable issues.

## Implemented

1. **Operations readiness (#4):** `/health/ready` checks PostgreSQL connectivity
   and reports queued/running jobs.
2. **Market context (#5):** symbol news is fetched from Yahoo RSS; sector
   exposure shows sourced quote valuations by currency and explicitly lists
   unpriced holdings.
3. **Post-trade reviews (#3):** paper-fill performance is recorded at 1, 7, and
   30 days, exposed in the Reviews page, and scheduled daily when automation is
   enabled.
4. **Automation incidents (#8):** stalled jobs become failed incidents and receive
   sanitized, deduplicated Discord delivery; readiness reports failed/pending
   incident counts.
5. **Exchange-aware scheduling (#9):** positions carry an exchange identifier and
   hourly/daily jobs use the matching exchange calendar, with XNYS as the
   migration default.

## Next autonomous improvements

1. Add exchange-aware monitoring schedules once positions carry an explicit
   exchange/market identifier.
2. Replace startup schema repairs with reviewed Alembic migrations.

Autonomous behavior remains opt-in and review-only: it does not approve or
execute trades.
