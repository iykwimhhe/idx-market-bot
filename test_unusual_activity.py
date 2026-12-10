from tradingview_screener import Query
import yfinance as yf
import pandas as pd
from datetime import datetime
from zoneinfo import ZoneInfo


# ============================================================
# UNUSUAL ACTIVITY TEST
# Rule:
#   - Today's traded value >= Rp5B
#   - Today's traded value >= 2x average of previous 20
#     valid trading days
#   - Zero-volume days are removed
#   - Suspended/stale stocks are excluded
# ============================================================

MIN_CURRENT_VALUE = 5_000_000_000
MIN_MULTIPLE = 2.0
LOOKBACK_DAYS = 20
BATCH_SIZE = 50
MAX_RESULTS = 20


def format_value(value):
    """Format large values compactly without Rp."""
    if value >= 1_000_000_000:
        return f"{value / 1_000_000_000:.1f}B"
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"
    if value >= 1_000:
        return f"{value / 1_000:.1f}K"
    return f"{value:.0f}"


print("=" * 70)
print("TESTING UNUSUAL ACTIVITY")
print("=" * 70)
print()

# ------------------------------------------------------------
# 1. Get latest IDX market date from IHSG
# ------------------------------------------------------------
print("Getting latest IDX market date...")

ihsg_data = yf.Ticker("^JKSE").history(period="5d")

if ihsg_data.empty:
    print("ERROR: Could not get IHSG data.")
    raise SystemExit

ihsg_data = ihsg_data.dropna(how="all")

if ihsg_data.empty:
    print("ERROR: IHSG data is empty.")
    raise SystemExit

market_date = ihsg_data.index[-1].date()

print(f"Latest market date: {market_date}")
print()

# ------------------------------------------------------------
# 2. Get current TradingView stock list
# ------------------------------------------------------------
print("Getting IDX stock list from TradingView...")

_, stock_list_df = (
    Query()
    .select(
        "name",
        "close",
        "change",
        "Value.Traded"
    )
    .limit(1000)
    .get_scanner_data()
)

stock_list_df = stock_list_df.dropna(
    subset=["name", "close", "change", "Value.Traded"]
)

# Only stocks that can possibly qualify.
stock_list_df = stock_list_df[
    stock_list_df["Value.Traded"] >= MIN_CURRENT_VALUE
].copy()

print(
    f"Candidates with today's traded value >= "
    f"{format_value(MIN_CURRENT_VALUE)}: {len(stock_list_df)}"
)
print()

# ------------------------------------------------------------
# 3. Store current TradingView data
# ------------------------------------------------------------
tradingview_data = {}

for _, row in stock_list_df.iterrows():
    symbol = str(row["name"]).strip()

    tradingview_data[symbol] = {
        "close": float(row["close"]),
        "change": float(row["change"]),
        "value": float(row["Value.Traded"])
    }

symbols = list(tradingview_data.keys())

tickers = [
    symbol + ".JK"
    for symbol in symbols
]

# ------------------------------------------------------------
# 4. Download Yahoo historical data in batches
# ------------------------------------------------------------
signals = []

print("Downloading Yahoo historical data...")
print()

for batch_start in range(0, len(tickers), BATCH_SIZE):
    batch_tickers = tickers[
        batch_start:batch_start + BATCH_SIZE
    ]

    print(
        f"Batch {batch_start // BATCH_SIZE + 1}: "
        f"{len(batch_tickers)} stocks..."
    )

    try:
        batch_data = yf.download(
            batch_tickers,
            period="3mo",
            interval="1d",
            group_by="ticker",
            auto_adjust=False,
            threads=True,
            progress=False
        )
    except Exception as e:
        print(f"  Download error: {e}")
        continue

    for ticker in batch_tickers:
        symbol = ticker.replace(".JK", "")

        try:
            data = batch_data[ticker].copy()

            # Remove completely empty rows.
            data = data.dropna(how="all")

            if data.empty:
                continue

            # Remove zero-volume days, matching the existing
            # Stochastic scanner logic in production.
            data = data[data["Volume"] > 0].copy()

            # Need today + previous 20 valid trading days.
            if len(data) < LOOKBACK_DAYS + 1:
                continue

            # Exclude suspended/stale stocks.
            latest_date = data.index[-1].date()

            if latest_date != market_date:
                continue

            # Historical traded-value proxy:
            # Close x Volume
            daily_value = (
                data["Close"].astype(float)
                * data["Volume"].astype(float)
            )

            daily_value = daily_value.dropna()

            if len(daily_value) < LOOKBACK_DAYS + 1:
                continue

            today_value = float(daily_value.iloc[-1])

            # IMPORTANT:
            # Compare today against the PREVIOUS 20 days only.
            previous_20 = daily_value.iloc[-(LOOKBACK_DAYS + 1):-1]

            if len(previous_20) < LOOKBACK_DAYS:
                continue

            avg_20 = float(previous_20.mean())

            if avg_20 <= 0:
                continue

            multiple = today_value / avg_20

            # Main unusual-activity conditions.
            if (
                today_value >= MIN_CURRENT_VALUE
                and multiple >= MIN_MULTIPLE
            ):
                tv = tradingview_data[symbol]

                signals.append({
                    "symbol": symbol,
                    "price": tv["close"],
                    "change": tv["change"],
                    "tv_value": tv["value"],
                    "yahoo_value": today_value,
                    "avg20": avg_20,
                    "multiple": multiple
                })

        except Exception:
            # Some Yahoo batches can contain an individual ticker
            # with missing/odd data. Skip it without stopping the test.
            continue

# ------------------------------------------------------------
# 5. Rank by highest unusual-activity multiple
# ------------------------------------------------------------
signals.sort(
    key=lambda x: x["multiple"],
    reverse=True
)

signals = signals[:MAX_RESULTS]

# ------------------------------------------------------------
# 6. Print results
# ------------------------------------------------------------
print()
print("=" * 70)
print("RESULTS")
print("=" * 70)
print()

if not signals:
    print("No stocks met the unusual-activity criteria.")
else:
    print(
        f"{'#':>2}  "
        f"{'STOCK':<8} "
        f"{'PRICE':>9} "
        f"{'%CHG':>8} "
        f"{'VALUE':>10} "
        f"{'AVG20':>10} "
        f"{'MULT':>7}"
    )
    print("-" * 70)

    for i, item in enumerate(signals, 1):
        print(
            f"{i:>2}. "
            f"{item['symbol']:<8} "
            f"{item['price']:>9,.0f} "
            f"{item['change']:>7.2f}% "
            f"{format_value(item['tv_value']):>10} "
            f"{format_value(item['avg20']):>10} "
            f"{item['multiple']:>6.2f}x"
        )

    print()
    print("Telegram-style preview:")
    print()
    print("🔥 UNUSUAL ACTIVITY")
    print("━━━━━━━━━━━━━━━━")

    for i, item in enumerate(signals, 1):
        print(
            f"{i:>2}. {item['symbol']:<6} "
            f"{item['price']:,.0f} "
            f"{item['change']:+.2f}% "
            f"{format_value(item['tv_value'])} "
            f"{item['multiple']:.1f}× avg"
        )

print()
print("=" * 70)
print("TEST COMPLETE")
print("=" * 70)
