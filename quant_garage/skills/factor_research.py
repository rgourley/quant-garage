"""
factor-research as an importable library function.

Multi-factor IC + decile-spread study on a US equity universe.

    from quant_garage.skills.factor_research import run, render
    payload = run(universe_size=200, years=3.0)

Real runtime for universe-wide work:
  - Flat-files cold: 8-15 minutes for 5y top-500
  - REST grouped cold: 10-20 minutes
  - Warm (parquet cache hit): under 2 minutes either way
"""
from __future__ import annotations

import os
import sys
import json
import math
import time
from io import BytesIO
from datetime import datetime, date, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections import defaultdict
from types import SimpleNamespace

import numpy as np
import pandas as pd
from scipy.stats import spearmanr

from ..client import resolve_s3_credentials
from .. import (
    MassiveClient,
    FetchError,
    today,
    utcnow_iso,
    newey_west_se,
)
from ..financials import (
    FILINGS_INDEX_ENDPOINT,
    fetch_original_filing_dates,
    fetch_quarterly_financials,
    financials_sources,
    public_date,
)


TODAY = today()

CACHE_DIR = os.path.join(os.path.dirname(__file__), ".cache", "factor-research")
os.makedirs(CACHE_DIR, exist_ok=True)


client = MassiveClient()


# ----- HTTP / S3 helpers -----


def fetch_rest(path, params=None):
    """Single GET via the shared client. Returns parsed JSON only.
    Discards fetched_at because the historical signature of this function
    didn't surface it; callers that need per-call provenance use the
    sources block at the bottom of the run.
    """
    try:
        body, _ = client.get(path, params)
    except FetchError as e:
        raise RuntimeError(f"{e.status_code} on {path}: {e}")
    return body


def fetch_all_rest(path, params=None, hard_cap=15000):
    """Paginate `path` and return (rows, truncated).

    `truncated` is True when the loop exited because `len(rows) >= hard_cap`
    rather than because next_url ran out. The real US common-stock universe
    is ~5000-8000 names and /v3/reference/tickers returns them
    alphabetically, so a cap that fires silently slices the universe at
    a letter boundary and silently biases every downstream factor.
    Default 15000 sits safely above the real universe size.
    """
    out = []
    truncated = False
    try:
        for page, _ in client.paginate(path, params):
            out.extend(page)
            if len(out) >= hard_cap:
                truncated = True
                break
    except FetchError as e:
        raise RuntimeError(f"{e.status_code} on {path}: {e}")
    return out, truncated


def probe_flat_files():
    """Return True when the key has flat-files entitlement. False on 403.

    Flat-files lives behind an S3-compatible boto3 client, not a REST host,
    so MassiveClient does not wrap it. The probe stays on raw boto3.
    """
    s3_auth = resolve_s3_credentials()
    if s3_auth is None:
        print(
            "INFO: no flat-files S3 credentials set (MASSIVE_S3_ACCESS_KEY and "
            "MASSIVE_S3_SECRET_KEY). Using REST for this run.",
            file=sys.stderr,
        )
        return False, None
    try:
        import boto3
        from botocore.config import Config
        s3 = boto3.client(
            "s3",
            endpoint_url="https://files.polygon.io",
            aws_access_key_id=s3_auth[0],
            aws_secret_access_key=s3_auth[1],
            config=Config(signature_version="s3v4"),
        )
        # Pick a known-good recent weekday
        probe_date = TODAY - timedelta(days=4)
        while probe_date.weekday() >= 5:  # Sat=5, Sun=6
            probe_date -= timedelta(days=1)
        key = f"us_stocks_sip/day_aggs_v1/{probe_date.year:04d}/{probe_date.month:02d}/{probe_date.isoformat()}.csv.gz"
        s3.head_object(Bucket="flatfiles", Key=key)
        return True, s3
    except Exception as e:
        msg = str(e)
        if "403" in msg or "Forbidden" in msg or "InvalidAccessKey" in msg:
            return False, None
        # Unknown error: report and treat as unavailable
        print(f"WARN: flat-files probe failed: {msg[:200]}", file=sys.stderr)
        return False, None


def fetch_day_flatfile(s3, d):
    """Read a day-bucket from flat-files. Returns dataframe with normalized columns."""
    key = f"us_stocks_sip/day_aggs_v1/{d.year:04d}/{d.month:02d}/{d.isoformat()}.csv.gz"
    cache_path = os.path.join(CACHE_DIR, f"day_{d.isoformat()}.parquet")
    if os.path.exists(cache_path):
        return pd.read_parquet(cache_path)
    try:
        resp = s3.get_object(Bucket="flatfiles", Key=key)
    except Exception:
        return None
    raw = resp["Body"].read()
    df = pd.read_csv(BytesIO(raw), compression="gzip")
    # Flat-files schema: ticker, volume, open, close, high, low, window_start, transactions
    if "ticker" in df.columns and "close" in df.columns:
        df = df[["ticker", "close", "volume"]].rename(columns={"close": "c", "volume": "v"})
    df["date"] = d.isoformat()
    df.to_parquet(cache_path)
    return df


def fetch_day_rest(d):
    """REST grouped-daily fallback. Returns same shape as fetch_day_flatfile."""
    cache_path = os.path.join(CACHE_DIR, f"day_{d.isoformat()}.parquet")
    if os.path.exists(cache_path):
        return pd.read_parquet(cache_path)
    path = f"/v2/aggs/grouped/locale/us/market/stocks/{d.isoformat()}?adjusted=true"
    try:
        doc = fetch_rest(path)
    except RuntimeError as e:
        # Holiday / no trading day
        return None
    rows = doc.get("results") or []
    if not rows:
        return None
    df = pd.DataFrame(rows)[["T", "c", "v"]].rename(columns={"T": "ticker"})
    df["date"] = d.isoformat()
    df.to_parquet(cache_path)
    return df


def is_trading_day(d):
    # Naive: M-F only. Holidays show up empty and get dropped in the loader.
    return d.weekday() < 5


def trading_days(start, end):
    out = []
    cur = start
    while cur <= end:
        if is_trading_day(cur):
            out.append(cur)
        cur += timedelta(days=1)
    return out


# ----- Universe construction -----


def _build_factor_universe(target_size):
    """Pull top-N by current market cap. Returns (rows, candidates_count, truncated, n_failed).

    rows is list of {ticker, name, market_cap, shares_outstanding}.
    candidates_count is the raw pre-filter universe-pull size.
    truncated is True when the candidate pull hit the hard_cap; downstream
    surfaces a tier_caveat naming the cap so consumers know IC numbers
    were computed on an alphabetical slice rather than the full universe.
    n_failed counts candidates whose market cap lookup errored, so they could
    not be ranked. A universe with failures is not cached.

    Renamed from `build_universe` (N6) to avoid shadowing
    `quant_garage.build_universe`, which builds a point-in-time
    universe from grouped aggs. The factor-research script needs the
    enriched, market-cap-ranked variant, so we keep a script-local
    helper rather than swapping in the lib version."""
    print(f"Building universe (top {target_size} by market cap)...", file=sys.stderr)
    # v3 cache file: v2 ranked only the first 1500 tickers alphabetically.
    cache_path = os.path.join(CACHE_DIR, f"universe_v3_top_{target_size}.json")
    if os.path.exists(cache_path):
        with open(cache_path) as f:
            # Cached path: truncation flag is not persisted (the cache predates
            # this signal). Treat as not-truncated; a fresh run is the way to
            # re-detect a cap hit.
            return json.load(f), None, False, 0
    # Paginate /v3/reference/tickers and enrich with ticker details for market_cap
    # The reference endpoint doesn't expose market_cap directly; we pull a wide
    # candidate set and fetch details to rank.
    path = "/v3/reference/tickers?market=stocks&active=true&type=CS&limit=1000"
    candidates, truncated = fetch_all_rest(path, hard_cap=15000)
    candidates_pulled = len(candidates)
    print(
        f"  Universe candidates pulled: {candidates_pulled}"
        f"{' (TRUNCATED at hard cap)' if truncated else ''}",
        file=sys.stderr,
    )
    # Restrict to major exchanges and reasonable tickers
    major = {"XNAS", "XNYS", "ARCX", "BATS"}
    candidates = [r for r in candidates if r.get("primary_exchange") in major]
    print(f"  Candidate set after exchange filter: {len(candidates)}", file=sys.stderr)
    # Enrich every candidate with ticker details (market_cap), parallelized.
    # Candidates arrive alphabetically, so ranking a prefix would drop most
    # large caps. This is one call per candidate (~5000), cached afterwards.

    def get_detail(tk):
        """Return (tk, market_cap, name, shares), or None when there is no market cap."""
        try:
            d, _ = client.get(f"/v3/reference/tickers/{tk}")
        except FetchError as e:
            if e.status_code == 404:
                return None
            raise
        r = d.get("results") or {}
        mc = r.get("market_cap")
        return (tk, mc, r.get("name"), r.get("weighted_shares_outstanding")) if mc else None

    rows = []
    n_failed = 0
    with ThreadPoolExecutor(max_workers=20) as pool:
        futures = [pool.submit(get_detail, r["ticker"]) for r in candidates]
        for done, f in enumerate(as_completed(futures), 1):
            try:
                r = f.result()
            except Exception:
                n_failed += 1
                r = None
            if r:
                rows.append(r)
            if done % 1000 == 0:
                print(f"  {done}/{len(candidates)} market caps fetched", file=sys.stderr)
    print(f"  Ranked {len(rows)} names by market cap", file=sys.stderr)
    rows.sort(key=lambda x: x[1], reverse=True)
    top = [{"ticker": tk, "market_cap": mc, "name": name, "shares_outstanding": shares}
           for tk, mc, name, shares in rows[:target_size]]
    if n_failed:
        print(f"  WARN: {n_failed} market cap lookups failed; those names are unranked. "
              "Not caching this universe.", file=sys.stderr)
    else:
        with open(cache_path, "w") as f:
            json.dump(top, f)
    return top, candidates_pulled, truncated, n_failed


# ----- Daily price panel -----


def fetch_symbol_events(tickers):
    """Return dict[ticker] -> [(date, symbol), ...], newest first.

    Each entry is a date the company started using a symbol. The value is
    None when the lookup failed, and [] when Massive has no record.
    """
    def get_one(tk):
        try:
            body, _ = client.get(f"/vX/reference/tickers/{tk}/events", {"types": "ticker_change"})
        except FetchError as e:
            return tk, [] if e.status_code == 404 else None
        events = (body.get("results") or {}).get("events") or []
        pairs = [(e["date"], (e.get("ticker_change") or {}).get("ticker")) for e in events]
        return tk, sorted(pairs, key=lambda x: x[0], reverse=True)

    with ThreadPoolExecutor(max_workers=16) as pool:
        return dict(pool.map(get_one, tickers))


def _company_prices(raw, ticker, events):
    """Return (prices, former_symbols, trimmed) for the company now using `ticker`.

    Daily bars are keyed by symbol, so a reused symbol mixes two securities
    (SPCX was a fund before SpaceX listed). Drop bars from before the company
    took the symbol, and carry on with its former symbol when there is one.

    The event feed also has entries where the symbol stayed put, such as XOM on
    2026-07-02, so an event only counts if the bars agree: either the symbol
    was not trading the session before, or the former symbol stopped that day.
    """
    prices = raw[ticker].copy()
    symbol, former, trimmed = ticker, [], False

    def traded(sym, i):
        return sym in raw.columns and pd.notna(raw[sym].iloc[i])

    for n, (event_date, event_symbol) in enumerate(events):
        if event_symbol != symbol:
            continue
        i = raw.index.searchsorted(pd.Timestamp(event_date))
        if i == 0:
            break
        if i == len(raw):
            continue
        prev = events[n + 1][1] if n + 1 < len(events) else None
        handover = prev != symbol and traded(prev, i - 1) and not traded(prev, i)
        if traded(symbol, i - 1) and not handover:
            continue
        trimmed = trimmed or bool(prices.iloc[:i].notna().any())
        prices.iloc[:i] = np.nan
        if not handover or not prices.notna().any():
            break
        # A later split adjusts only the new symbol's bars. Don't join across that.
        ratio = prices.loc[prices.first_valid_index()] / raw[prev].iloc[i - 1]
        if not 0.7 < ratio < 1.43:
            break
        prices.iloc[:i] = raw[prev].iloc[:i]
        symbol = prev
        former.append(prev)
    return prices, former, trimmed


def build_price_panel(universe, start, end, s3=None):
    """Pull daily aggregates for window. Returns (pivot, symbol_notes).

    pivot is a DataFrame (date x ticker) of close prices for universe tickers
    only, following each company across symbol changes. symbol_notes has
    `joined` (ticker -> former symbols used), `trimmed` (tickers whose bars
    from another security were dropped) and `unchecked` (lookup failed)."""
    own_tickers = [t["ticker"] for t in universe]
    symbol_events = fetch_symbol_events(own_tickers)
    tickers = set(own_tickers)
    for events in symbol_events.values():
        tickers.update(sym for _, sym in events or [] if sym)
    days = trading_days(start, end)
    print(f"Pulling {len(days)} day-buckets for {len(own_tickers)} tickers...", file=sys.stderr)

    use_flat = s3 is not None

    def fetch_one(d):
        if use_flat:
            df = fetch_day_flatfile(s3, d)
            if df is None:
                # Fall back per-day to REST if flat-file is missing
                df = fetch_day_rest(d)
        else:
            df = fetch_day_rest(d)
        if df is None:
            return None
        # Filter to universe tickers and their former symbols (massive bandwidth saver)
        return df[df["ticker"].isin(tickers)][["ticker", "c", "date"]]

    frames = []
    t0 = time.time()
    done = 0
    with ThreadPoolExecutor(max_workers=16) as pool:
        for r in pool.map(fetch_one, days):
            done += 1
            if done % 50 == 0:
                elapsed = time.time() - t0
                print(f"  {done}/{len(days)} days fetched ({elapsed:.0f}s)", file=sys.stderr)
            if r is not None:
                frames.append(r)
    if not frames:
        raise RuntimeError("No daily data fetched")
    panel = pd.concat(frames, ignore_index=True)
    panel["date"] = pd.to_datetime(panel["date"])
    pivot = panel.pivot_table(index="date", columns="ticker", values="c", aggfunc="last")
    raw = pivot.sort_index()

    notes = {"joined": {}, "trimmed": [],
             "unchecked": sorted(tk for tk, ev in symbol_events.items() if ev is None)}
    columns = {}
    for tk in sorted(set(own_tickers) & set(raw.columns)):
        columns[tk], former, trimmed = _company_prices(raw, tk, symbol_events[tk] or [])
        if former:
            notes["joined"][tk] = former
        if trimmed:
            notes["trimmed"].append(tk)
    pivot = pd.DataFrame(columns)
    print(f"  panel shape: {pivot.shape} (days x tickers)", file=sys.stderr)
    print(f"  Symbol changes: joined {notes['joined']}, trimmed {notes['trimmed']}", file=sys.stderr)
    if notes["unchecked"]:
        print(f"  WARN: symbol history lookup failed for {len(notes['unchecked'])} names", file=sys.stderr)
    return pivot, notes


# ----- Fundamentals (value + quality) -----


# Shares-outstanding fallback chain (matches C12 in run-valuation-sanity-check.py).
# Income-statement keys, ordered from preferred (point-in-time, diluted) to last-resort.
_SHARES_FIELDS = (
    "weighted_average_diluted_shares_outstanding",
    "weighted_average_basic_shares_outstanding",
    "weighted_shares_outstanding",
    "share_class_shares_outstanding",
)


# C11.b-style fallback chains for the fundamentals fields the factor panel
# consumes. Massive's retired /vX/reference/financials had coverage gaps (the
# v1 adapter in quant_garage.financials emits the first name in each chain):
# many filings populated `net_income_loss` but not `net_income`, or `equity`
# but not `stockholders_equity` (or vice versa for older filings), and revenue
# is split between `revenues`, `revenue`, and (for some financial-services
# names) `net_revenue` / `total_revenue`. Without these chains, the factors
# silently drop coverage and the IC reflects a non-representative slice.
#
# Order matters: preferred field first, last-resort last. Each chain is paired
# with the balance_sheet / income_statement section it lives in.
_NET_INCOME_FIELDS = (
    "net_income_loss",                     # most common in Massive's feed
    "net_income",                          # canonical GAAP label
    "net_income_from_continuing_operations",  # fallback when discontinued ops split
)

_EQUITY_FIELDS = (
    "equity",                              # most common in Massive's feed
    "stockholders_equity",                 # canonical GAAP label
    "total_equity",
    "common_stockholders_equity",
)

_REVENUE_FIELDS = (
    "revenues",                            # most common in Massive's feed
    "revenue",
    "total_revenue",
    "net_revenue",                         # banks / insurance
)


def _pick_from_filing(fin, section, fields):
    """Walk `fields` in order and return the first non-null float value
    from `financials.<section>` of one filing. Returns (value, source_field)
    or (None, None). Negative values are allowed (net_income can be negative);
    zero is allowed for revenue but not for equity (caller checks).
    """
    node = (fin or {}).get(section) or {}
    for field in fields:
        sub = node.get(field) or {}
        v = sub.get("value")
        if v is None:
            continue
        try:
            return float(v), field
        except (TypeError, ValueError):
            continue
    return None, None


def _pick_shares_from_filing(fin):
    """Extract a shares value from one filing's `financials` blob.
    Returns (value, source_field) or (None, None)."""
    inc = (fin or {}).get("income_statement") or {}
    for field in _SHARES_FIELDS:
        node = inc.get(field) or {}
        v = node.get("value")
        if v is not None:
            try:
                fv = float(v)
            except (TypeError, ValueError):
                continue
            if fv > 0:
                return fv, field
    return None, None


_FUNDAMENTALS_STATEMENTS = ("income_statement", "balance_sheet")

# Reported and listed share counts this many times apart are in different
# units, not just diluted vs basic or a buyback.
_SHARE_UNIT_MISMATCH = 5.0


def _align_share_units(filings, listed_shares):
    """Rescale filing share counts to the listed class, in place.

    Filings report one count per company. For BRK.A that is in Class B
    equivalents, 1,500 per A share, so shares x price overstates market cap
    1,500-fold. `listed_shares` (ticker details) is in units of the ticker's
    own class. `filings` must be sorted most-recent first.
    """
    reported = next((f["shares"] for f in filings if f["shares"]), None)
    if not reported or not listed_shares:
        return
    ratio = listed_shares / reported
    if 1 / _SHARE_UNIT_MISMATCH < ratio < _SHARE_UNIT_MISMATCH:
        return
    for f in filings:
        if f["shares"]:
            f["shares"] *= ratio


def fetch_fundamentals(universe, renamed=()):
    """Pull up to ~5 years of quarterly filings per ticker for point-in-time use.

    C2/C4: prior implementation pulled a single most-recent annual filing per
    ticker, which forced both the value factor (mcap proxy) and the quality
    factor (ROE) to be either look-ahead-biased or constant across all
    historical months. The fix pulls the filing history once per ticker and
    lets callers select the latest quarter with
    `public_date < rebalance_date` at each monthly rebalance.

    Returns
    -------
    dict[ticker] -> list[dict] (most-recent first), where each dict has:
        period_of_report_date: ISO date string ('YYYY-MM-DD')
        public_date: ISO date the quarter's 10-Q or 10-K was first filed
        shares: float or None  (via _SHARES_FIELDS fallback chain)
        shares_source: str or None
        book_equity: float or None  (via _EQUITY_FIELDS fallback chain)
        book_equity_source: str or None
        net_income: float or None  (via _NET_INCOME_FIELDS fallback chain)
        net_income_source: str or None
        revenue: float or None  (via _REVENUE_FIELDS fallback chain)
        revenue_source: str or None

    `renamed` holds tickers that changed symbol in the window. Their older
    quarters are filed under the former symbol, so they are looked up by CIK.

    Cache is keyed by ticker, and only names without cached filings are
    fetched, so it can be shared across universes. Bump the filename when the schema changes
    so a stale single-annual cache from a prior run isn't reused.
    """
    print(f"Pulling point-in-time fundamentals for {len(universe)} names...", file=sys.stderr)
    # v5 cache file: v3 has no public_date and unaligned share units, and v4
    # misses quarters filed under a former symbol. Don't reuse them.
    cache_path = os.path.join(CACHE_DIR, "fundamentals_pit_v5.json")
    cached = {}
    if os.path.exists(cache_path):
        with open(cache_path) as f:
            cached = json.load(f)
    out = {t["ticker"]: cached.get(t["ticker"]) or [] for t in universe}
    missing = [t for t in universe if not out[t["ticker"]]]
    if not missing:
        return out

    def get_one(tk, listed_shares):
        try:
            # quarterly cadence x 80 rows = up to ~20 years of history per ticker;
            # public_date filter is applied client-side at each rebalance.
            rows = fetch_quarterly_financials(
                client, tk, limit=80, statements=_FUNDAMENTALS_STATEMENTS)
            cik = next((r["cik"] for r in rows if r.get("cik")), None)
            if cik and tk in renamed:
                rows = fetch_quarterly_financials(
                    client, tk, limit=80, statements=_FUNDAMENTALS_STATEMENTS, cik=cik)
            filing_dates = fetch_original_filing_dates(client, cik) if cik else []
            filings = []
            for r in rows:
                porp = r.get("end_date")
                if not porp:
                    continue
                fin = r.get("financials") or {}
                equity_val, equity_src = _pick_from_filing(fin, "balance_sheet", _EQUITY_FIELDS)
                ni_val, ni_src = _pick_from_filing(fin, "income_statement", _NET_INCOME_FIELDS)
                rev_val, rev_src = _pick_from_filing(fin, "income_statement", _REVENUE_FIELDS)
                shares_val, shares_source = _pick_shares_from_filing(fin)
                filings.append({
                    "period_of_report_date": porp,
                    "public_date": public_date(porp, filing_dates),
                    "shares": shares_val,
                    "shares_source": shares_source,
                    "book_equity": equity_val,
                    "book_equity_source": equity_src,
                    "net_income": ni_val,
                    "net_income_source": ni_src,
                    "revenue": rev_val,
                    "revenue_source": rev_src,
                })
            # Most-recent first (the API returns desc, but be explicit so
            # the lookup helpers can stop at the first hit).
            filings.sort(key=lambda x: x["period_of_report_date"], reverse=True)
            _align_share_units(filings, listed_shares)
            return tk, filings
        except Exception:
            return tk, []

    with ThreadPoolExecutor(max_workers=20) as pool:
        futures = {pool.submit(get_one, t["ticker"], t.get("shares_outstanding")): t["ticker"]
                   for t in missing}
        done = 0
        for f in as_completed(futures):
            tk, filings = f.result()
            out[tk] = filings
            done += 1
            if done % 50 == 0:
                print(f"  {done}/{len(missing)} fundamentals fetched", file=sys.stderr)
    if not any(out.values()):
        # Usually a plan without Financials & Ratios. Don't cache the gap.
        print("  WARN: no fundamentals returned for any name; value and quality "
              "factors will be empty", file=sys.stderr)
        return out
    cached.update(out)
    with open(cache_path, "w") as f:
        json.dump(cached, f)
    return out


def _latest_filing_before(filings, rebal_date):
    """Pick the most recent quarter already filed before rebal_date. Filings
    often land after the close, so one made on rebal_date doesn't count.
    `filings` must be sorted most-recent first. Returns the filing dict or None."""
    if not filings:
        return None
    cutoff = rebal_date.strftime("%Y-%m-%d") if hasattr(rebal_date, "strftime") else str(rebal_date)[:10]
    for f in filings:
        if f["public_date"] < cutoff:
            return f
    return None


# ----- Factor computation -----


def _winsorize_series(s, low=0.01, high=0.99):
    """Winsorize a pandas Series at given percentiles.

    Renamed from `winsorize` (N6) to avoid shadowing
    `quant_garage.winsorize`. The lib version takes Sequence[float]
    and returns list[float]; this one operates on pandas Series and
    preserves the index, which the factor panel code depends on. The
    two are not signature-compatible, so we keep this local helper
    rather than swapping.
    """
    if s.dropna().empty:
        return s
    lo, hi = s.quantile(low), s.quantile(high)
    return s.clip(lower=lo, upper=hi)


def compute_factor_panel(prices, fundamentals, universe):
    """Compute monthly factor scores. Returns (factors, raw, monthly_idx, coverage).

    `factors` and `raw` are dict[factor_name] -> DataFrame (month_end x ticker).
    `coverage` is list[dict] (one per rebalance date) capturing universe size,
    per-factor n_scored / coverage_pct, and per-factor dropped_for_reason
    counts. Surfaces the silent-failure mode where Massive's sparse financials
    feed drops names from value / quality / size at every rebalance.
    """
    # Size factor needs market_cap metadata from the universe row.
    mcap_lookup = {u["ticker"]: u.get("market_cap") for u in universe}

    # Monthly rebalance dates: last trading day of each month in the price index.
    # Not resample("ME"), which labels with calendar month ends; those miss the
    # price index whenever a month ends on a weekend or holiday. The current
    # month uses its latest day: no forward return yet, so it never enters IC.
    days = prices.dropna(how="all").index
    monthly_idx = pd.DatetimeIndex(days.to_series().groupby(days.to_period("M")).max())
    print(f"Computing factors over {len(monthly_idx)} monthly rebalance dates...", file=sys.stderr)

    # Daily log returns
    log_ret = np.log(prices / prices.shift(1))

    factors = {}
    raw = {}

    # Per-rebalance coverage diagnostics. Indexed by rebalance date (ISO string).
    # Each rebalance gets its own dict so we can emit per_rebalance_coverage in
    # the canonical JSON output. Universe size = columns present in prices at
    # that rebalance (post continuous-trading filter).
    coverage_by_date = {}
    universe_size = len(prices.columns)

    def _init_coverage(t):
        key = pd.Timestamp(t).strftime("%Y-%m-%d")
        if key not in coverage_by_date:
            coverage_by_date[key] = {
                "rebalance_date": key,
                "universe_size": universe_size,
                "factor_coverage": {},
            }
        return coverage_by_date[key]

    def _record(t, factor_label, n_scored, dropped_for_reason):
        c = _init_coverage(t)
        c["factor_coverage"][factor_label] = {
            "n_scored": int(n_scored),
            "coverage_pct": round(n_scored / universe_size, 4) if universe_size else 0.0,
            "dropped_for_reason": {k: int(v) for k, v in dropped_for_reason.items() if v},
        }

    # Momentum: 12M-1M lookback. At rebalance date t, score = price[t-21] / price[t-252] - 1
    mom_scores, mom_raw = [], []
    for t in monthly_idx:
        try:
            t_loc = prices.index.get_loc(t)
        except KeyError:
            continue
        dropped = defaultdict(int)
        if t_loc < 252:
            # No name has 12M of history here; record all as dropped and skip
            _record(t, "momentum", 0, {"insufficient_history": universe_size})
            continue
        p_recent = prices.iloc[t_loc - 21]
        p_far = prices.iloc[t_loc - 252]
        score = (p_recent / p_far) - 1.0
        # Count dropped names (missing price 1M or 12M back)
        n_scored = int(score.notna().sum())
        n_missing = universe_size - n_scored
        if n_missing:
            dropped["missing_price_history"] = n_missing
        _record(t, "momentum", n_scored, dropped)
        raw_s = score.copy(); raw_s.name = t
        score = _winsorize_series(score)
        score.name = t
        mom_scores.append(score)
        mom_raw.append(raw_s)
    factors["Momentum (12-1M)"] = pd.DataFrame(mom_scores) if mom_scores else pd.DataFrame()
    raw["Momentum (12-1M)"] = pd.DataFrame(mom_raw) if mom_raw else pd.DataFrame()

    # Low-vol: 1 / realized_vol_252d (annualized stdev of daily log returns)
    lv_scores, lv_raw = [], []
    for t in monthly_idx:
        try:
            t_loc = prices.index.get_loc(t)
        except KeyError:
            continue
        dropped = defaultdict(int)
        if t_loc < 252:
            _record(t, "low_vol", 0, {"insufficient_history": universe_size})
            continue
        window = log_ret.iloc[t_loc - 252:t_loc]
        vol = window.std() * math.sqrt(252)
        score = 1.0 / vol.replace(0, np.nan)
        n_scored = int(score.notna().sum())
        n_missing = universe_size - n_scored
        if n_missing:
            dropped["insufficient_history"] = n_missing
        _record(t, "low_vol", n_scored, dropped)
        raw_s = score.copy(); raw_s.name = t
        score = _winsorize_series(score)
        score.name = t
        lv_scores.append(score)
        lv_raw.append(raw_s)
    factors["Low-Vol (1/realiz)"] = pd.DataFrame(lv_scores) if lv_scores else pd.DataFrame()
    raw["Low-Vol (1/realiz)"] = pd.DataFrame(lv_raw) if lv_raw else pd.DataFrame()

    # Size: log(market_cap). Negative-rank: smaller mcap scores higher (classic
    # size factor, "small minus big"). Uses point-in-time mcap = historical
    # shares × close at rebalance. Same drop semantics as value (missing filing
    # or missing shares = no score for this name this rebalance).
    sz_scores, sz_raw = [], []
    for t in monthly_idx:
        if t not in prices.index:
            continue
        p_t = prices.loc[t]
        scores = {}
        dropped = defaultdict(int)
        for tk in prices.columns:
            filings = fundamentals.get(tk) or []
            filing = _latest_filing_before(filings, t)
            if filing is None:
                dropped["missing_filing"] += 1
                continue
            shares_t = filing.get("shares")
            pt = p_t.get(tk)
            if shares_t is None:
                dropped["missing_shares"] += 1
                continue
            if pt is None or not (pt > 0):
                dropped["missing_price"] += 1
                continue
            mcap_t = float(shares_t) * float(pt)
            if mcap_t <= 0:
                dropped["non_positive_mcap"] += 1
                continue
            # Negate so "smaller cap = higher score" (small-minus-big convention)
            scores[tk] = -math.log(mcap_t)
        _record(t, "size", len(scores), dropped)
        if not scores:
            continue
        s = pd.Series(scores)
        raw_s = s.copy(); raw_s.name = t
        s = _winsorize_series(s)
        s.name = t
        sz_scores.append(s)
        sz_raw.append(raw_s)
    factors["Size (-log mcap)"] = pd.DataFrame(sz_scores) if sz_scores else pd.DataFrame()
    raw["Size (-log mcap)"] = pd.DataFrame(sz_raw) if sz_raw else pd.DataFrame()

    # Value: 1 / (P/B) = book_equity / market_cap, point-in-time at each rebalance.
    val_scores, val_raw = [], []
    for t in monthly_idx:
        if t not in prices.index:
            continue
        p_t = prices.loc[t]
        scores = {}
        dropped = defaultdict(int)
        for tk in prices.columns:
            filings = fundamentals.get(tk) or []
            filing = _latest_filing_before(filings, t)
            if filing is None:
                dropped["missing_filing"] += 1
                continue
            be = filing.get("book_equity")
            shares_t = filing.get("shares")
            pt = p_t.get(tk)
            if be is None:
                dropped["missing_equity"] += 1
                continue
            if shares_t is None:
                dropped["missing_shares"] += 1
                continue
            if pt is None or not (pt > 0):
                dropped["missing_price"] += 1
                continue
            if be <= 0:
                dropped["negative_or_zero_equity"] += 1
                continue
            if shares_t <= 0:
                dropped["non_positive_shares"] += 1
                continue
            mcap_t = float(shares_t) * float(pt)
            if mcap_t <= 0:
                dropped["non_positive_mcap"] += 1
                continue
            scores[tk] = float(be) / mcap_t
        _record(t, "value", len(scores), dropped)
        s = pd.Series(scores)
        raw_s = s.copy(); raw_s.name = t
        s = _winsorize_series(s)
        s.name = t
        val_scores.append(s)
        val_raw.append(raw_s)
    factors["Value (1/(P/B))"] = pd.DataFrame(val_scores) if val_scores else pd.DataFrame()
    raw["Value (1/(P/B))"] = pd.DataFrame(val_raw) if val_raw else pd.DataFrame()

    # Quality: ROE = net_income / book_equity, point-in-time at each rebalance.
    qual_scores, qual_raw = [], []
    for t in monthly_idx:
        scores = {}
        dropped = defaultdict(int)
        for tk in prices.columns:
            filings = fundamentals.get(tk) or []
            filing = _latest_filing_before(filings, t)
            if filing is None:
                dropped["missing_filing"] += 1
                continue
            ni = filing.get("net_income")
            be = filing.get("book_equity")
            if ni is None:
                dropped["missing_net_income"] += 1
                continue
            if be is None:
                dropped["missing_equity"] += 1
                continue
            if be <= 0:
                # Don't default to 0; ROE = NI / 0 explodes. Drop the name.
                dropped["negative_or_zero_equity"] += 1
                continue
            roe = float(ni) / float(be)
            # Same +150% / -100% sanity bounds the prior static version used.
            if roe > 1.5 or roe < -1.0:
                dropped["roe_out_of_bounds"] += 1
                continue
            scores[tk] = roe
        _record(t, "quality", len(scores), dropped)
        if not scores:
            continue
        s = pd.Series(scores)
        raw_s = s.copy(); raw_s.name = t
        s = _winsorize_series(s)
        s.name = t
        qual_scores.append(s)
        qual_raw.append(raw_s)
    factors["Quality (ROE)"] = pd.DataFrame(qual_scores) if qual_scores else pd.DataFrame()
    raw["Quality (ROE)"] = pd.DataFrame(qual_raw) if qual_raw else pd.DataFrame()

    # Coverage list ordered by rebalance date
    coverage = [coverage_by_date[k] for k in sorted(coverage_by_date.keys())]
    return factors, raw, monthly_idx, coverage


# ----- IC, decile, correlation -----


def forward_returns(prices, rebal_dates, horizon_months):
    """For each rebalance date t, compute return from t to t + horizon trading days."""
    # Convert horizon months to trading days (21/mo approximation)
    h_days = horizon_months * 21
    rets = {}
    idx = prices.index
    for t in rebal_dates:
        try:
            t_loc = idx.get_loc(t)
        except KeyError:
            continue
        fwd_loc = t_loc + h_days
        if fwd_loc >= len(idx):
            continue
        r = (prices.iloc[fwd_loc] / prices.iloc[t_loc]) - 1
        rets[t] = r
    return pd.DataFrame(rets).T


def compute_ics(factor_df, prices, horizons=(1, 3, 6, 12)):
    """For a given factor panel (month_end x ticker), compute mean IC, SE, t-stat per horizon.

    C3: forward returns at horizon k months on a MONTHLY rebalance overlap by
    k-1 months, so the per-month IC series is serially correlated. Treating it
    as iid (mean*sqrt(n)/std) inflates the t-stat by roughly sqrt(k) at long
    horizons. Fix: Newey-West HAC SE with lag = k - 1 (academic convention;
    for k=1 the lag is 0 = the iid case, identical to the old formula). The
    helper raises on degenerate inputs (n < 2 or non-positive long-run
    variance); on raise we report None for `t` and `ic_se` but still surface
    the count so the caller can flag "sample too small".

    Returns dict[horizon] -> {ic, t, ic_se, n_months, n_pairs_per_rebalance,
    ic_series}. `n_pairs_per_rebalance` is a list of {date, n_pairs, ic}
    surfacing the cross-section size that drove each per-month IC; thin
    cross-sections (e.g. quality factor with sparse fundamentals) inflate
    the noise on the aggregated number, and this is what reveals it.
    """
    out = {}
    rebal = factor_df.index
    for h in horizons:
        fwd = forward_returns(prices, rebal, h)
        common = factor_df.index.intersection(fwd.index)
        ics = []
        pair_counts = []
        for t in common:
            score = factor_df.loc[t]
            ret = fwd.loc[t]
            mask = score.notna() & ret.notna()
            n_pairs = int(mask.sum())
            if n_pairs < 30:
                # Still record the under-min observation so coverage is visible
                pair_counts.append({
                    "date": pd.Timestamp(t).strftime("%Y-%m-%d"),
                    "n_pairs": n_pairs,
                    "ic": None,
                })
                continue
            # spearmanr pairs by position, and column order differs between panels.
            names_t = mask.index[mask]
            rho, _ = spearmanr(score[names_t], ret[names_t])
            if math.isnan(rho):
                pair_counts.append({
                    "date": pd.Timestamp(t).strftime("%Y-%m-%d"),
                    "n_pairs": n_pairs,
                    "ic": None,
                })
                continue
            ics.append(rho)
            pair_counts.append({
                "date": pd.Timestamp(t).strftime("%Y-%m-%d"),
                "n_pairs": n_pairs,
                "ic": float(rho),
            })
        n_months = len(ics)
        if n_months < 6:
            out[h] = {
                "ic": None,
                "t": None,
                "ic_se": None,
                "n_months": n_months,
                "n_pairs_per_rebalance": pair_counts,
                "ic_series": list(map(float, ics)),
            }
            continue
        mean_ic = float(np.mean(ics))
        nw_lag = max(0, h - 1)
        nw_lag = min(nw_lag, n_months - 1)
        try:
            ic_se = float(newey_west_se(ics, lag=nw_lag))
            t_stat = mean_ic / ic_se if ic_se > 0 else None
        except ValueError:
            ic_se = None
            t_stat = None
        out[h] = {
            "ic": mean_ic,
            "t": t_stat,
            "ic_se": ic_se,
            "n_months": n_months,
            "n_pairs_per_rebalance": pair_counts,
            "ic_series": list(map(float, ics)),
        }
    return out


def compute_decile_spread(factor_df, prices, horizon_months, n_deciles=10):
    """Annualized D10 - D1 spread; plus hit rate (% months D10 > D1)."""
    rebal = factor_df.index
    fwd = forward_returns(prices, rebal, horizon_months)
    common = factor_df.index.intersection(fwd.index)
    spreads = []
    wins = 0
    for t in common:
        score = factor_df.loc[t]
        ret = fwd.loc[t]
        mask = score.notna() & ret.notna()
        if mask.sum() < n_deciles * 5:
            continue
        s = score[mask]
        r = ret[mask]
        ranks = s.rank(method="first")
        decile = pd.qcut(ranks, n_deciles, labels=False, duplicates="drop")
        d_returns = r.groupby(decile).mean()
        if d_returns.empty or 0 not in d_returns.index or (n_deciles - 1) not in d_returns.index:
            continue
        spread = d_returns.loc[n_deciles - 1] - d_returns.loc[0]
        spreads.append(spread)
        if spread > 0:
            wins += 1
    if not spreads:
        return None, None
    # Arithmetic annualization
    annualized = float(np.mean(spreads) * (12.0 / horizon_months))
    hit_rate = wins / len(spreads)
    return annualized, hit_rate


def compute_signal_correlation(factor_dfs):
    """Mean cross-sectional Spearman correlation between factor signal pairs."""
    names = list(factor_dfs.keys())
    n = len(names)
    matrix = np.eye(n)
    # Use union of rebalance dates across all factors
    all_dates = None
    for df in factor_dfs.values():
        if df.empty:
            continue
        all_dates = df.index if all_dates is None else all_dates.union(df.index)
    if all_dates is None or len(all_dates) == 0:
        return names, matrix.tolist()
    for i in range(n):
        for j in range(i + 1, n):
            df_i = factor_dfs[names[i]]
            df_j = factor_dfs[names[j]]
            if df_i.empty or df_j.empty:
                continue
            corrs = []
            for t in all_dates:
                if t not in df_i.index or t not in df_j.index:
                    continue
                si = df_i.loc[t]
                sj = df_j.loc[t]
                mask = si.notna() & sj.notna()
                if mask.sum() < 30:
                    continue
                names_t = mask.index[mask]
                rho, _ = spearmanr(si[names_t], sj[names_t])
                if not math.isnan(rho):
                    corrs.append(rho)
            if corrs:
                mean_corr = float(np.mean(corrs))
                matrix[i][j] = mean_corr
                matrix[j][i] = mean_corr
    return names, matrix.tolist()


def current_deciles(factor_df, raw_df, n_top=5, factor_name="", universe_meta=None):
    """Return (top_5, bottom_5) at the most recent rebalance date.
    Ranks on factor_df (clamped) but displays from raw_df (unclamped) so the
    membership block shows real values, not the winsorization cap."""
    if factor_df.empty:
        return [], []
    last_t = factor_df.index[-1]
    s = factor_df.loc[last_t].dropna()
    if s.empty:
        return [], []
    raw_last = raw_df.loc[last_t] if (not raw_df.empty and last_t in raw_df.index) else s
    # Use clamped values to find tail names, raw to display the value
    bottom_names = s.sort_values(ascending=True).head(n_top).index
    top_names = s.sort_values(ascending=False).head(n_top).index
    name_lookup = {u["ticker"]: u.get("name") for u in (universe_meta or [])}
    def to_entry(ticker, factor_name):
        rv = raw_last.get(ticker)
        return {
            "ticker": ticker,
            "name": name_lookup.get(ticker),
            "value": float(rv) if rv is not None and not (isinstance(rv, float) and math.isnan(rv)) else None,
            "value_display": format_factor_value(factor_name, rv),
        }
    return [to_entry(t, factor_name) for t in top_names], \
           [to_entry(t, factor_name) for t in bottom_names]


def format_factor_value(factor_name, v):
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return None
    if "Momentum" in factor_name:
        if v >= 9.99:
            return ">+999%"
        if v <= -0.99:
            return "<-99%"
        return f"{v*100:+.0f}%"
    if "Value" in factor_name:
        # v is book/mc; invert to P/B for display
        pb = 1.0 / v if v > 0 else None
        if pb is None:
            return "n/a"
        if pb > 99:
            return f"P/B >99x"
        return f"P/B {pb:.1f}x"
    if "Quality" in factor_name:
        return f"ROE {v*100:.0f}%"
    if "Low-Vol" in factor_name:
        # v is 1/vol; invert for vol display
        vol = 1.0 / v if v > 0 else None
        return f"vol {vol*100:.0f}%" if vol else "n/a"
    return f"{v:.2f}"


# ----- Take generation -----


def build_take(factor_results, corr_matrix, corr_names):
    """Generate the one-paragraph take."""
    # Strongest by |t-stat|
    rated = [(f["name"], f.get("ic_tstat_1m"), f.get("ic_1m")) for f in factor_results]
    rated_sig = [r for r in rated if r[1] is not None]
    if not rated_sig:
        return "No factor produced a measurable IC in this window. Universe size or fundamentals coverage is likely too thin; re-run with --universe-size 500 or extend the window."
    rated_sig.sort(key=lambda x: -abs(x[1]))
    strongest = rated_sig[0]
    weakest_negative = None
    for r in rated_sig:
        if r[1] is not None and r[2] is not None and r[2] < 0:
            weakest_negative = r
            break
    # Highest off-diagonal |correlation|
    n = len(corr_names)
    max_pair = None
    max_abs = 0.0
    for i in range(n):
        for j in range(i + 1, n):
            c = corr_matrix[i][j]
            if abs(c) > max_abs:
                max_abs = abs(c)
                max_pair = (corr_names[i], corr_names[j], c)
    sentences = []
    # Strongest
    if abs(strongest[1]) >= 2.0:
        sentences.append(
            f"{short_name(strongest[0])} is the strongest single factor in the current regime "
            f"(IC {strongest[2]:+.2f} 1M, t-stat {strongest[1]:+.1f})."
        )
    else:
        sentences.append(
            f"No factor is statistically significant in this window. The strongest signal "
            f"is {short_name(strongest[0])} at t-stat {strongest[1]:+.1f}, IC {strongest[2]:+.2f} 1M; "
            "treat as weak evidence, not actionable."
        )
    # Weakest / sign-flipped
    if weakest_negative:
        sentences.append(
            f"{short_name(weakest_negative[0])} IC is negative ({weakest_negative[2]:+.2f} 1M), "
            "consistent with a regime that rewards risk-taking, not the defensive style."
        )
    # Correlation
    if max_pair and abs(max_pair[2]) >= 0.3:
        sign = "positively" if max_pair[2] > 0 else "negatively"
        sentences.append(
            f"{short_name(max_pair[0])} and {short_name(max_pair[1])} are {sign} correlated "
            f"({max_pair[2]:+.2f}), so a combined sleeve gives "
            f"{'less' if max_pair[2] > 0 else 'more'} diversification than naive equal weight implies."
        )
    return " ".join(sentences)


def short_name(name):
    return name.split(" (")[0]


# ----- Rendering -----


def render(payload):
    lines = []
    udef = payload["universe_definition"]
    ws = pd.to_datetime(payload["window_start"]).strftime("%Y-%m")
    we = pd.to_datetime(payload["window_end"]).strftime("%Y-%m")
    years = max(1, round((pd.to_datetime(payload["window_end"]) - pd.to_datetime(payload["window_start"])).days / 365))
    lines.append(f"Factor research: {udef['label']} · {years}y window ({ws} → {we}) · {len(payload['factors'])} factors")
    if udef.get("survivorship_mode") == "biased":
        lines.append(f"Survivorship: {udef.get('survivorship_note', 'biased; see SKILL.md')}")
    lines.append("")

    # IC + decay block
    lines.append("Single-factor IC + decay")
    headers = ["Factor", "1M IC", "3M IC", "6M IC", "12M IC", "t-stat (1M)", "Sample"]
    body = []
    for f in payload["factors"]:
        body.append([
            f["name"],
            fmt_signed(f.get("ic_1m"), 2),
            fmt_signed(f.get("ic_3m"), 2),
            fmt_signed(f.get("ic_6m"), 2),
            fmt_signed(f.get("ic_12m"), 2),
            fmt_signed(f.get("ic_tstat_1m"), 1),
            f"{f.get('n_observations', 0):,}",
        ])
    lines.extend(md_table(headers, body, align=["left", "right", "right", "right", "right", "right", "right"]))
    lines.append("")

    # Decile spread block
    lines.append("Long-short decile spreads (D10 - D1, annualized)")
    headers = ["Factor", "1M", "3M", "12M", "Hit rate (12M)"]
    body = []
    for f in payload["factors"]:
        body.append([
            short_name(f["name"]),
            fmt_pct(f.get("decile_spread_1m")),
            fmt_pct(f.get("decile_spread_3m")),
            fmt_pct(f.get("decile_spread_12m")),
            fmt_int_pct(f.get("hit_rate_12m")),
        ])
    lines.extend(md_table(headers, body, align=["left", "right", "right", "right", "right"]))
    lines.append("")

    # Correlation matrix
    cm = payload["factor_correlation_matrix"]
    if cm["factor_names"]:
        lines.append("Factor correlation matrix (decile signals)")
        short_cols = [short_label(n) for n in cm["factor_names"]]
        long_rows = [short_name(n) for n in cm["factor_names"]]
        # Header row
        header = " " * 14 + "  ".join(c.rjust(6) for c in short_cols)
        lines.append(header)
        for i, rn in enumerate(long_rows):
            row_cells = "  ".join(fmt_corr(cm["matrix"][i][j]).rjust(6) for j in range(len(short_cols)))
            lines.append(f"{rn.ljust(14)}{row_cells}")
        lines.append("")

    # Current decile membership
    lines.append("Current decile membership (top + bottom 5 per factor)")
    lines.append("")
    factor_rows = payload["factors"]
    # Render in two row-groups: D10 then D1, three factors per group
    def render_group(group_factors, level_key, level_label):
        if not group_factors:
            return
        hdr_cells = []
        for f in group_factors:
            hdr_cells.append(f"{short_name(f['name']).upper()} ({level_label})")
        lines.append("    " + "    ".join(c.ljust(20) for c in hdr_cells))
        max_rows = max(len(f.get(level_key, [])) for f in group_factors)
        for i in range(max_rows):
            row_cells = []
            for f in group_factors:
                entries = f.get(level_key, [])
                if i < len(entries):
                    e = entries[i]
                    cell = f"{e['ticker']:<5} {e.get('value_display') or ''}"
                else:
                    cell = ""
                row_cells.append(cell)
            lines.append("    " + "    ".join(c.ljust(20) for c in row_cells))
        lines.append("")
    # Render in groups of 3 (D10 then D1 per group). Handles any number of
    # surviving factors after coverage drops.
    for start in range(0, len(factor_rows), 3):
        grp = factor_rows[start:start + 3]
        render_group(grp, "top_5_current", "D10")
        render_group(grp, "bottom_5_current", "D1")

    # Take
    lines.append(f"Take: {payload['take']}")
    return "\n".join(lines)


def short_label(name):
    n = short_name(name)
    if n.startswith("Momentum"):
        return "Mom"
    if n.startswith("Value"):
        return "Val"
    if n.startswith("Quality"):
        return "Qual"
    if n.startswith("Low-Vol"):
        return "LowVol"
    return n[:6]


def fmt_signed(v, decimals):
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return "n/a"
    return f"{v:+.{decimals}f}"


def fmt_pct(v):
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return "n/a"
    return f"{v*100:+.1f}%"


def fmt_int_pct(v):
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return "n/a"
    return f"{v*100:.0f}%"


def fmt_corr(v):
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return "n/a"
    return f"{v:+.2f}" if v != 1.0 else "1.00"


def md_table(headers, body, align):
    out = ["| " + " | ".join(headers) + " |"]
    sep = []
    for a in align:
        if a == "right":
            sep.append("---:")
        else:
            sep.append("---")
    out.append("|" + "|".join(sep) + "|")
    for row in body:
        out.append("| " + " | ".join(row) + " |")
    return out


# ----- CLI -----


def run(
    universe_size: int = 200,
    years: float = 3.0,
    end_date: str | None = None,
    interface: str = "auto",
    debug_factor: bool = False,
    client_: MassiveClient | None = None,
) -> dict:
    """Run multi-factor IC + decile-spread study over a US equity universe.

    Args:
        universe_size: top N by current market cap. Default 200.
        years: backtest window length. Default 3.0.
        end_date: end date YYYY-MM-DD. Default today.
        interface: 'auto' | 'flat-files' | 'rest'. Default 'auto'.
        debug_factor: print debug info to stderr.
        client_: reuse an existing MassiveClient.

    Note: this is a HEAVY workflow. Cold runs take 8-20 minutes; warm cache <2min.
    """
    global client
    if client_ is not None:
        client = client_

    args = SimpleNamespace(
        universe_size=universe_size,
        years=years,
        end_date=end_date,
        interface=interface,
        debug_factor=debug_factor,
    )

    if interface not in ("auto", "flat-files", "rest"):
        raise ValueError(f"interface must be 'auto', 'flat-files', or 'rest'; got {interface!r}")

    end_d = date.fromisoformat(args.end_date) if args.end_date else TODAY
    start_d = end_d - timedelta(days=int(args.years * 365))

    # Probe flat-files entitlement
    s3 = None
    interface_used = "rest"
    if args.interface in ("auto", "flat-files"):
        has_ff, s3_client = probe_flat_files()
        if has_ff:
            s3 = s3_client
            interface_used = "flat-files"
            print("flat-files: ENTITLED", file=sys.stderr)
        else:
            print("flat-files: NOT entitled (403). Falling back to REST grouped-daily.", file=sys.stderr)
            if args.interface == "flat-files":
                raise RuntimeError(
                    "interface='flat-files' requested but key is not entitled."
                )

    # Universe
    (universe, universe_candidates_pulled, universe_truncated,
     universe_lookup_failures) = _build_factor_universe(args.universe_size)
    print(f"Universe: {len(universe)} names", file=sys.stderr)

    # Price panel
    prices, symbol_notes = build_price_panel(universe, start_d, end_d, s3=s3)

    # Filter to names with continuous-ish trading history (>=80% of days)
    coverage = prices.notna().mean()
    keep = coverage[coverage >= 0.8].index
    dropped = len(prices.columns) - len(keep)
    prices = prices[keep]
    universe = [u for u in universe if u["ticker"] in keep]
    print(f"Continuous-trading filter dropped {dropped}; kept {len(universe)}", file=sys.stderr)

    # Fundamentals
    fundamentals = fetch_fundamentals(universe, renamed=symbol_notes["joined"])
    n_with_fund = sum(1 for v in fundamentals.values() if v is not None)
    print(f"Fundamentals coverage: {n_with_fund}/{len(universe)}", file=sys.stderr)

    # Factors
    factor_panels, factor_raw, monthly_idx, per_rebalance_coverage = compute_factor_panel(
        prices, fundamentals, universe
    )

    # Threshold pass: per-factor coverage summary. Drops fire BEFORE IC compute
    # so we don't waste time on factors we'll omit. Caveats are collected for
    # the payload.
    coverage_caveats = []
    dropped_factors = set()
    for display_name, key in _COVERAGE_KEY.items():
        any_caveat, all_drop, n_rebal, median_pct, n_below = _summarize_factor_coverage(
            per_rebalance_coverage, key
        )
        if n_rebal == 0:
            continue
        if all_drop:
            dropped_factors.add(display_name)
            print(
                f"  {display_name}: ALL rebalances below {_COVERAGE_DROP_PCT*100:.0f}% "
                f"coverage (median {median_pct*100:.0f}%); omitting from IC summary.",
                file=sys.stderr,
            )
            continue
        if any_caveat:
            short = short_name(display_name)
            coverage_caveats.append(
                f"{short} factor coverage fell below {int(_COVERAGE_CAVEAT_PCT*100)}% "
                f"on {n_below} of {n_rebal} rebalances (median coverage "
                f"{int(round(median_pct*100))}%). {short} IC numbers reflect only the "
                f"subset of names with valid inputs; see per_rebalance_coverage for breakdown."
            )

    # IC + decile per factor
    factor_results = []
    for name, df in factor_panels.items():
        if name in dropped_factors:
            continue
        if df.empty:
            print(f"  {name}: empty panel, skipping", file=sys.stderr)
            continue
        ics = compute_ics(df, prices)
        ds_1m, hit_1m = compute_decile_spread(df, prices, 1)
        ds_3m, _ = compute_decile_spread(df, prices, 3)
        ds_12m, hit_12m = compute_decile_spread(df, prices, 12)
        raw_df = factor_raw.get(name, pd.DataFrame())
        top_5, bot_5 = current_deciles(df, raw_df, n_top=5, factor_name=name, universe_meta=universe)
        n_obs = int((df.notna()).sum().sum())
        factor_results.append({
            "name": name,
            "definition": _definition_for(name),
            "direction": "higher_is_better",
            "n_observations": n_obs,
            "ic_1m": ics[1]["ic"],
            "ic_3m": ics[3]["ic"],
            "ic_6m": ics[6]["ic"],
            "ic_12m": ics[12]["ic"],
            "ic_tstat_1m": ics[1]["t"],
            # C3: t-stat at each horizon now reflects Newey-West HAC SE with
            # lag = horizon - 1. Emit SE and t per horizon, and the per-horizon
            # month count, so consumers see the inflation that the old
            # mean*sqrt(n)/std formula hid.
            "ic_tstat_3m": ics[3]["t"],
            "ic_tstat_6m": ics[6]["t"],
            "ic_tstat_12m": ics[12]["t"],
            "ic_se_1m": ics[1]["ic_se"],
            "ic_se_3m": ics[3]["ic_se"],
            "ic_se_6m": ics[6]["ic_se"],
            "ic_se_12m": ics[12]["ic_se"],
            "n_months_1m": ics[1]["n_months"],
            "n_months_3m": ics[3]["n_months"],
            "n_months_6m": ics[6]["n_months"],
            "n_months_12m": ics[12]["n_months"],
            # Per-horizon per-rebalance pair counts so consumers can see when
            # a thin cross-section (e.g. quality with sparse fundamentals)
            # is driving an aggregated IC number.
            "n_pairs_per_rebalance": {
                "1m": ics[1]["n_pairs_per_rebalance"],
                "3m": ics[3]["n_pairs_per_rebalance"],
                "6m": ics[6]["n_pairs_per_rebalance"],
                "12m": ics[12]["n_pairs_per_rebalance"],
            },
            "decile_spread_1m": ds_1m,
            "decile_spread_3m": ds_3m,
            "decile_spread_12m": ds_12m,
            "hit_rate_12m": hit_12m,
            "top_5_current": top_5,
            "bottom_5_current": bot_5,
        })
        print(
            f"  {name}: IC1M={ics[1]['ic']}, t={ics[1]['t']}, "
            f"se={ics[1]['ic_se']}, n_months={ics[1]['n_months']}",
            file=sys.stderr,
        )

    # n_months < 6 caveat per factor per horizon. Newey-West HAC on a 3-rebalance
    # series isn't inference, it's optimism. Surface so consumers don't read
    # a t-stat that's a sample-size artifact.
    sample_caveats = []
    for fr in factor_results:
        thin_horizons = []
        for h_label in ("1m", "3m", "6m", "12m"):
            nm = fr.get(f"n_months_{h_label}", 0) or 0
            if 0 < nm < 6:
                thin_horizons.append(f"{h_label} (n_months={nm})")
        if thin_horizons:
            sample_caveats.append(
                f"{short_name(fr['name'])} IC t-stat from too few rebalance periods at: "
                + ", ".join(thin_horizons)
                + ". Sample too small for stable Newey-West inference."
            )

    # Correlation matrix on signals (only on factors that survived the drop threshold)
    surviving_panels = {k: v for k, v in factor_panels.items() if k not in dropped_factors}
    corr_names, corr_matrix = compute_signal_correlation(surviving_panels)

    # Take
    take = build_take(factor_results, corr_matrix, corr_names)

    run_at = utcnow_iso()
    sources = [
        {"endpoint": "https://api.polygon.io/v3/reference/tickers", "fetched_at": run_at,
         "context": "universe construction"},
        {"endpoint": "https://api.polygon.io/v3/reference/tickers/{ticker}", "fetched_at": run_at,
         "context": "per-name market cap for universe ranking"},
        {"endpoint": "https://api.polygon.io/vX/reference/tickers/{ticker}/events", "fetched_at": run_at,
         "context": "symbol changes, to keep recycled symbols out of price history"},
        *financials_sources(
            run_at, "quarterly book equity + net income for value and quality factors",
            statements=_FUNDAMENTALS_STATEMENTS),
        {"endpoint": f"https://api.polygon.io{FILINGS_INDEX_ENDPOINT}", "fetched_at": run_at,
         "context": "original 10-Q and 10-K filing dates for point-in-time fundamentals"},
    ]
    if interface_used == "flat-files":
        sources.append({
            "endpoint": "s3://flatfiles/us_stocks_sip/day_aggs_v1/{yyyy}/{mm}/{yyyy-mm-dd}.csv.gz",
            "fetched_at": run_at,
            "context": "daily aggregates via flat-files (one S3 day-bucket per trading day)",
        })
    else:
        sources.append({
            "endpoint": "https://api.polygon.io/v2/aggs/grouped/locale/us/market/stocks/{date}",
            "fetched_at": run_at,
            "context": "daily aggregates via REST grouped-daily (flat-files fallback)",
        })

    survivorship_note = (
        "Top 500 by CURRENT market cap is forward-looking biased for a backtest "
        "(NVDA was not a top-500 name in 2021). For a true point-in-time backtest, "
        "reconstruct the universe per period; queued as a clean PR extension."
    )

    base_caveats = [
        f"Interface used: {interface_used}",
        "Size, value and quality factors use point-in-time fundamentals: at "
        "each rebalance, the most recent quarter whose 10-Q or 10-K was filed "
        "before the rebalance date drives shares-outstanding, book_equity, "
        "and net_income. Figures can include later restatements. Tickers without a pre-rebalance filing "
        "are excluded from the cross-section for that month only.",
        "IC t-stats use Newey-West HAC standard errors with lag = horizon - 1 "
        "months to correct for the overlap induced by k-month forward returns "
        "on a monthly rebalance. ic_se_<h>m and n_months_<h>m emitted per "
        "factor per horizon.",
        "Fundamentals fields use C11.b-style fallback chains: net_income → "
        "(net_income_loss, net_income, net_income_from_continuing_operations); "
        "book_equity → (equity, stockholders_equity, total_equity, "
        "common_stockholders_equity); revenue → (revenues, revenue, "
        "total_revenue, net_revenue). Missing required inputs drop the name "
        "from THAT factor's cross-section only; other factors retain it.",
    ]
    if dropped_factors:
        base_caveats.append(
            "Factors omitted from IC summary due to <"
            f"{int(_COVERAGE_DROP_PCT*100)}% coverage on ALL rebalances: "
            + ", ".join(sorted(short_name(d) for d in dropped_factors))
            + ". Publishing IC on the surviving slice would misrepresent "
            "the full universe."
        )
    if universe_truncated and universe_candidates_pulled is not None:
        base_caveats.append(
            f"Universe candidate pull truncated at {universe_candidates_pulled} tickers. "
            "The real US common-stock universe may be larger; factor IC numbers "
            "reflect only the captured slice (/v3/reference/tickers returns rows "
            "alphabetically by symbol, so the cap maps to a ticker-letter boundary). "
            "Re-run with a higher hard_cap or investigate the truncation."
        )
    if universe_lookup_failures:
        base_caveats.append(
            f"Market cap lookup failed for {universe_lookup_failures} candidates, so "
            "they could not be ranked and large names may be missing from the "
            "universe. Re-run to retry them."
        )
    if symbol_notes["unchecked"]:
        names = symbol_notes["unchecked"]
        base_caveats.append(
            f"Symbol history lookup failed for {len(names)} names "
            f"({', '.join(names[:10])}{', ...' if len(names) > 10 else ''}). If any of "
            "them uses a recycled symbol, its prices may include another security."
        )

    payload = {
        "tier": "A",
        "tier_caveats": base_caveats + coverage_caveats + sample_caveats,
        "mode": "table",
        "run_at": run_at,
        "universe_definition": {
            "label": f"top {args.universe_size} by current market cap, US common stock",
            "size": len(universe),
            "universe_size": universe_candidates_pulled,
            "universe_truncated": bool(universe_truncated),
            "survivorship_mode": "biased",
            "survivorship_note": survivorship_note,
            "symbol_changes": symbol_notes,
        },
        "window_start": start_d.isoformat(),
        "window_end": end_d.isoformat(),
        "n_months": len(monthly_idx),
        "factors": factor_results,
        "factor_correlation_matrix": {
            "factor_names": corr_names,
            "matrix": [[round(v, 4) for v in row] for row in corr_matrix],
        },
        "factor_returns_sector_neutral": None,
        "per_rebalance_coverage": per_rebalance_coverage,
        "dropped_factors": sorted(dropped_factors),
        "coverage_thresholds": {
            "caveat_pct": _COVERAGE_CAVEAT_PCT,
            "drop_pct": _COVERAGE_DROP_PCT,
        },
        "take": take,
        "sources": sources,
    }

    if args.debug_factor:
        print("\n[--debug-factor] per_rebalance_coverage:", file=sys.stderr)
        print(json.dumps(per_rebalance_coverage, indent=2, default=str), file=sys.stderr)
        print("\n[--debug-factor] per-factor IC raw distribution + NW SE inputs:", file=sys.stderr)
        for fr in factor_results:
            print(f"\n  factor: {fr['name']}", file=sys.stderr)
            for h_label in ("1m", "3m", "6m", "12m"):
                pairs = fr["n_pairs_per_rebalance"][h_label]
                ic = fr.get(f"ic_{h_label}")
                ic_se = fr.get(f"ic_se_{h_label}")
                t = fr.get(f"ic_tstat_{h_label}")
                n_m = fr.get(f"n_months_{h_label}")
                print(
                    f"    horizon={h_label}: ic={ic}, se={ic_se}, t={t}, "
                    f"n_months={n_m}, n_rebalances_with_pairs={len(pairs)}",
                    file=sys.stderr,
                )
                # Compact per-rebalance pair-count + IC trace
                for p in pairs:
                    print(
                        f"      {p['date']}: n_pairs={p['n_pairs']}, ic={p['ic']}",
                        file=sys.stderr,
                    )

    return payload


def _definition_for(name):
    if "Momentum" in name:
        return "12M return minus most recent 1M (academic-standard mom, skip-1)"
    if "Value" in name:
        return "1 / (P/B) = book_equity / market_cap (higher = cheaper)"
    if "Quality" in name:
        return "ROE = net_income / book_equity (point-in-time per rebalance)"
    if "Low-Vol" in name:
        return "1 / realized_vol_252d (annualized stdev of daily log returns)"
    if "Size" in name:
        return "-log(market_cap) (small-minus-big; smaller cap ranks higher)"
    return ""


# Map factor display name -> snake_case key used in per_rebalance_coverage.
# Kept central so the rendering / threshold-check code can look up coverage
# for any factor without baking the string transformation in two places.
_COVERAGE_KEY = {
    "Momentum (12-1M)": "momentum",
    "Low-Vol (1/realiz)": "low_vol",
    "Size (-log mcap)": "size",
    "Value (1/(P/B))": "value",
    "Quality (ROE)": "quality",
}


# Minimum coverage thresholds. Below CAVEAT_PCT we surface a tier_caveat;
# below DROP_PCT on *every* rebalance we omit the factor from IC summary.
#
# Drop threshold sits at 10% rather than 30%: the spec's intent is "n=30 of
# an intended n=400 is misleading enough to omit," which is 7.5%. Keeping
# the drop floor close to that and letting CAVEAT_PCT (50%) carry the
# middle band gives a richer middle: factors at 15-49% coverage stay in
# with a loud caveat, only near-empty factors get omitted entirely.
_COVERAGE_CAVEAT_PCT = 0.50
_COVERAGE_DROP_PCT = 0.10


def _summarize_factor_coverage(coverage, factor_key):
    """Return (any_below_caveat, all_below_drop, n_rebal, median_pct,
    n_below_caveat). Walks per-rebalance coverage and aggregates."""
    pcts = []
    for c in coverage:
        fc = c.get("factor_coverage", {}).get(factor_key)
        if fc is None:
            continue
        pcts.append(fc["coverage_pct"])
    if not pcts:
        return False, False, 0, None, 0
    n_below_caveat = sum(1 for p in pcts if p < _COVERAGE_CAVEAT_PCT)
    any_below_caveat = n_below_caveat > 0
    all_below_drop = all(p < _COVERAGE_DROP_PCT for p in pcts)
    median_pct = float(np.median(pcts))
    return any_below_caveat, all_below_drop, len(pcts), median_pct, n_below_caveat


# CLI removed — see examples/run-factor-research.py
