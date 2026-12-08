# Universe construction

The universe is the set of names the factor analysis runs on. The
choice of universe is itself a research decision and has big effects
on IC and decile spreads.

## Default universe

"Top N by market cap each month, US common stock." The list is rebuilt at
every month end from what was listed that day, so it includes companies
that later delisted and leaves out ones that had not grown into it yet.

Built by:

1. Take the last trading day of each month in the window.
2. Pull `/v3/reference/tickers?market=stocks&active=true&type=CS&date={day}`
   for each one, and keep the major exchanges.
3. Pull `/v3/reference/tickers/{ticker}?date={day}` for market cap as of
   that day, and keep the top N. The first month looks up every name
   (~5,000). Later months skip names whose estimated cap (last known cap x
   price change) is under 30% of the previous month's cutoff.
4. Follow each company across symbol changes by FIGI and CIK, and use a
   symbol's prices only while that company held it.

The JSON records this as `universe_definition` with
`survivorship_mode = clean`, plus `distinct_names` and `delisted_names`.

## Why not today's top N?

Today's largest companies are, by definition, the ones that made it. NVDA
is there because of its run, so testing today's list on past prices
selects for winners. Size is hit hardest: the smaller names on today's
list are the ones that had to grow to get in.

## Market cap and splits

Size and value use Massive's market cap for the day. Rebuilding it as
filed shares x close goes wrong, because closes are adjusted for later
splits and filed share counts are not. NVDA before its 10-for-1 split in
June 2024 would come out 10 times too small.

## Delisted names

A name that stops trading inside a forward window is held at its last
close. For a buyout that is close to the deal price. For a failure it
understates the loss if the stock kept falling off-exchange.

Names are not required to trade for the whole window. Momentum needs a
close 12 months back, and low-vol needs 80% of the past year's returns.

## Alternative universes worth supporting

Only top N by market cap is implemented (`--universe-size`). Others:

- **Russell 3000 proxy:** "active US common stock with market cap >
  $300M." Much wider universe, slower run, more cross-sectional
  dispersion (good for IC stability), more delists.
- **Sector-restricted:** "top 100 by market cap within Healthcare."
  Useful for sector specialists; the factor IC magnitudes are
  smaller because of less dispersion but the take is sector-relevant.
- **Equal-weight S&P 500:** the actual S&P 500 constituents (point-
  in-time-correct if you have the historical membership). Out of
  scope for v1 because Massive doesn't expose index membership
  history.

## Why not start from a fixed index?

For a true point-in-time backtest, the right universe is the index
membership as of each rebalance date (the S&P 500 in June 2021 had
different names than the S&P 500 in June 2026). Massive doesn't
expose historical index membership, and reconstructing it from
constituent change announcements is a separate workflow that belongs
to a dedicated `index-membership` skill, not this one.

Top N by market cap each month is a close stand-in. Before building a real
sleeve, validate the winners on a longer dataset from a vendor with index
membership history and delisting returns (CRSP/Compustat, FactSet).

## Minimum universe size

For monthly cross-sectional ranking and decile cuts, the universe
needs to be at least ~50 names per month. Top 500 is well over.
Smaller universes are supported (`--universe-size 200`) but the
decile boundaries become unstable (50 names per decile is the
threshold; below that, deciles become quintiles or quartiles in
practice).
