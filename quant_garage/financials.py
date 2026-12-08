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

from typing import Any, Iterable

from .client import MassiveClient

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


def fetch_quarterly_financials(
    client: MassiveClient,
    ticker: str,
    limit: int = 8,
    statements: Iterable[str] = ALL_STATEMENTS,
) -> list[dict[str, Any]]:
    """Return up to `limit` quarters for `ticker`, most recent first.

    Makes one call per statement, so pass only the ones you read. Raises
    FetchError if any call fails.
    """
    by_period: dict[str, dict[str, Any]] = {}
    for statement in statements:
        body, _ = client.get(_ENDPOINTS[statement], {
            "tickers": ticker,
            "timeframe": "quarterly",
            "limit": limit,
            "sort": "period_end.desc",
        })
        for r in body.get("results") or []:
            end = r.get("period_end")
            if not end:
                continue
            quarter = r.get("fiscal_quarter")
            row = by_period.setdefault(end, {
                "end_date": end,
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
    return [by_period[end] for end in sorted(by_period, reverse=True)][:limit]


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
