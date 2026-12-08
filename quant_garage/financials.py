"""Quarterly fundamentals from Massive's v1 statement endpoints.

Replaces `/vX/reference/financials`, which Massive deprecated and which now
returns 404. v1 splits income statement, balance sheet and cash flow into
three endpoints with flat rows. This module joins them by period end and
returns the nested `financials.<statement>.<field>.value` rows the skills
and `annualize` already read.

Two v1 behaviors matter to callers:

- `filing_date` is the MOST RECENT filing that included the period, not the
  original one (a 10-Q restates the year-ago quarter). It is useless for
  dating a print or for point-in-time work, so rows here do not carry it.
- Q4 has its own quarterly row. No need to back it out of the annual figure.
"""

from __future__ import annotations

from bisect import bisect_right
from datetime import date, timedelta
from typing import Any, Iterable

from .as_of import today
from .client import FetchError, MassiveClient

_ENDPOINTS = {
    "income_statement": "/stocks/financials/v1/income-statements",
    "balance_sheet": "/stocks/financials/v1/balance-sheets",
    "cash_flow_statement": "/stocks/financials/v1/cash-flow-statements",
}

ALL_STATEMENTS = tuple(_ENDPOINTS)

# v1 field -> field name the skills read. Income-statement D&A is left out on
# purpose: v1 reports 0.0 there when a company does not break it out, which
# would read as real. Cash flow carries the actual figure.
_FIELDS = {
    "income_statement": {
        "revenue": "revenues",
        "operating_income": "operating_income_loss",
        "consolidated_net_income_loss": "net_income_loss",
        "basic_earnings_per_share": "basic_earnings_per_share",
        "diluted_earnings_per_share": "diluted_earnings_per_share",
        "basic_shares_outstanding": "weighted_average_basic_shares_outstanding",
        "diluted_shares_outstanding": "weighted_average_diluted_shares_outstanding",
    },
    "balance_sheet": {
        "cash_and_equivalents": "cash_and_cash_equivalents",
        "debt_current": "debt_current",
        # Includes capital leases; v1 has no separate lease fields.
        "long_term_debt_and_capital_lease_obligations": "long_term_debt",
        "noncontrolling_interest": "noncontrolling_interest",
        "total_equity": "equity",
    },
    "cash_flow_statement": {
        "net_cash_from_operating_activities": "net_cash_flow_from_operating_activities",
        "depreciation_depletion_and_amortization": "depreciation_and_amortization",
    },
}


# Longest normal wait between one quarter end and the next one's figures.
# Rows further apart than this are a gap, or a different company. Some foreign
# filers (BN, BIP) have one row a year, so they get longer.
_MAX_QUARTER_GAP_DAYS = 200
_MAX_ANNUAL_GAP_DAYS = 480


def _days_between(earlier: str, later: str) -> int:
    return (date.fromisoformat(later) - date.fromisoformat(earlier)).days


def _fetch_rows(
    client: MassiveClient, query: dict[str, str], limit: int, statements: Iterable[str],
) -> list[dict[str, Any]]:
    """Joined quarterly rows for `query`, most recent first. One per quarter and CIK."""
    by_period: dict[tuple[str, str], dict[str, Any]] = {}
    for statement in statements:
        body, _ = client.get(_ENDPOINTS[statement], {
            **query,
            "timeframe": "quarterly",
            "limit": limit,
            "sort": "period_end.desc",
        })
        for r in body.get("results") or []:
            end = r.get("period_end")
            if not end:
                continue
            quarter = r.get("fiscal_quarter")
            row = by_period.setdefault((end, r.get("cik") or ""), {
                "end_date": end,
                "cik": r.get("cik"),
                "fiscal_year": r.get("fiscal_year"),
                "fiscal_period": f"Q{quarter}" if quarter else None,
                "timeframe": "quarterly",
                "financials": {},
            })
            row["financials"].setdefault(statement, {
                name: {"value": r[field]}
                for field, name in _FIELDS[statement].items()
                if r.get(field) is not None
            })
    return [by_period[key] for key in sorted(by_period, reverse=True)]


def fetch_quarterly_financials(
    client: MassiveClient,
    ticker: str,
    limit: int = 8,
    statements: Iterable[str] = ALL_STATEMENTS,
    cik: str | None = None,
) -> list[dict[str, Any]]:
    """Return up to `limit` quarters for the company now using `ticker`, most
    recent first.

    Massive files rows under the symbol in use at the time. A plain ticker
    lookup therefore misses quarters from before a symbol change, and can
    return a previous user of the symbol. When the ticker's rows are short,
    stale or mixed, this also looks up the company's current CIK. Rows under
    another CIK are kept only where they lead straight into the company's own,
    as when a reorganization replaces the CIK (XOM in 2026).

    Rows more than about a year older than `limit` quarters back are dropped.
    Callers sum the newest four rows that have a figure, and a company that
    now files once a year can have its last full quarter years ago (NBIS, 2021).

    Pass `cik` to read exactly that company's rows and skip all of this.

    Makes one call per statement, so pass only the ones you read. The CIK
    lookup adds one call, plus one more per statement. Raises FetchError if
    any call fails, except a ticker Massive no longer lists.
    """
    statements = tuple(statements)
    if cik:
        return _fetch_rows(client, {"cik": cik}, limit, statements)[:limit]

    today_ = today().isoformat()

    def recent(found):
        return [r for r in found if _days_between(r["end_date"], today_) <= 92 * limit + 400]

    rows = recent(_fetch_rows(client, {"tickers": ticker}, limit, statements))
    if (len(rows) >= limit and len({r["cik"] for r in rows}) == 1
            and _days_between(rows[0]["end_date"], today_) <= _MAX_QUARTER_GAP_DAYS):
        return rows[:limit]

    try:
        body, _ = client.get(f"/v3/reference/tickers/{ticker}")
    except FetchError as exc:
        if exc.status_code == 404:
            return rows[:limit]
        raise
    company = (body.get("results") or {}).get("cik")
    if not company:
        return rows[:limit]

    out = recent(_fetch_rows(client, {"cik": company}, limit, statements))
    others = [r for r in rows if r["cik"] != company]
    annual = len(others) > 1 and all(
        _days_between(b["end_date"], a["end_date"]) > 300 for a, b in zip(others, others[1:]))
    max_gap = _MAX_ANNUAL_GAP_DAYS if annual else _MAX_QUARTER_GAP_DAYS
    next_end = out[-1]["end_date"] if out else today_
    for r in others:
        if 0 < _days_between(r["end_date"], next_end) <= max_gap:
            out.append(r)
            next_end = r["end_date"]
    return out[:limit]


FILINGS_INDEX_ENDPOINT = "/stocks/filings/vX/index"

# 10-Ks are due within 90 days of period end for the smallest filers. A first
# filing later than MAX_FILING_LAG_DAYS is more likely the next quarter's.
_FALLBACK_LAG_DAYS = 90
_MAX_FILING_LAG_DAYS = 120


def fetch_original_filing_dates(client: MassiveClient, cik: str) -> list[str]:
    """Dates of every original 10-Q and 10-K for `cik`, oldest first.

    Looks up by CIK because the index files each company under one ticker,
    which may not be the common stock (JPMorgan is under AMJB).
    """
    body, _ = client.get(FILINGS_INDEX_ENDPOINT, {
        "cik": cik,
        "form_type.any_of": "10-Q,10-K",
        "limit": 1000,
        "sort": "filing_date.desc",
    })
    return sorted(r["filing_date"] for r in body.get("results") or [] if r.get("filing_date"))


def public_date(period_end: str, filing_dates: list[str]) -> str:
    """Date a quarter's figures were first filed.

    The first 10-Q or 10-K after `period_end`. If there is none within
    120 days, assumes 90 days after period end.
    """
    end = date.fromisoformat(period_end)
    i = bisect_right(filing_dates, period_end)
    if i < len(filing_dates):
        filed = filing_dates[i]
        if (date.fromisoformat(filed) - end).days <= _MAX_FILING_LAG_DAYS:
            return filed
    return (end + timedelta(days=_FALLBACK_LAG_DAYS)).isoformat()


def financials_sources(
    fetched_at: str,
    context: str,
    statements: Iterable[str] = ALL_STATEMENTS,
) -> list[dict[str, str]]:
    """`sources[]` entries for the endpoints behind `statements`."""
    return [
        {"endpoint": f"https://api.polygon.io{_ENDPOINTS[s]}",
         "fetched_at": fetched_at, "context": context}
        for s in statements
    ]
