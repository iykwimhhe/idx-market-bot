from tradingview_screener import Query, col
import yfinance as yf
import pandas as pd

MIN_CURRENT_VALUE = 5_000_000_000
MIN_MULTIPLE = 2.0
LOOKBACK_DAYS = 20
BATCH_SIZE = 50
MAX_RESULTS = 20

print("=" * 70)
print("TESTING UNUSUAL ACTIVITY")
print("=" * 70)

# ------------------------------------------------------------
# Get latest IDX market date from IHSG
# ------------------------------------------------------------
print("\nGetting latest IDX market date...")

ihsg = yf.download(
    "^JKSE",
    period="5d",
    interval="1d",
    progress=False,
    auto_adjust=False,
    threads=False
)

if ihsg.empty:
    print("Could not get IHSG data.")
    raise SystemExit(1)

if isinstance(ihsg.columns, pd.MultiIndex):
    ihsg = ihsg.droplevel(1, axis=1)

ihsg = ihsg.dropna(how="all")

if ihsg.empty:
    print("IHSG data is empty.")
    raise SystemExit(1)

market_date = ihsg.index[-1].date()
print(f"Latest market date: {market_date}")

# ------------------------------------------------------------
# Get IDX stock list from TradingView
# ------------------------------------------------------------
print("\nGetting IDX stock list from TradingView...")

_, stock_list_df = (
    Query()
    .set_markets("indonesia")
    .select(
        "name",
        "ticker",
        "exchange",
        "close",
        "change",
        "Value.Traded"
    )
    .limit(1000)
    .get_scanner_data()
)

stock_list_df = stock_list_df.dropna(
    subset=["name", "ticker", "exchange", "close", "Value.Traded"]
)

# Only keep actual IDX-listed securities.
stock_list_df = stock_list_df[
    stock_list_df["exchange"].astype(str).str.upper().eq("IDX")
].copy()

# TradingView occasionally returns non-usable symbols in the Indonesia
# screener. Keep normal IDX equity-style tickers only.
stock_list_df["tv_symbol"] = (
    stock_list_df["ticker"]
    .astype(str)
    .str.split(":")
    .str[-1]
    .str.upper()
    .str.strip()
)

stock_list_df = stock_list_df[
    stock_list_df["tv_symbol"].str.match(r"^[A-Z0-9]{4,5}$", na=False)
].copy()

# Only candidates that can possibly pass the unusual-activity rule.
stock_list_df = stock_list_df[
    stock_list_df["Value.Traded"] >= MIN_CURRENT_VALUE
].copy()

print(
    f"Valid IDX candidates with today's traded value >= "
    f"{MIN_CURRENT_VALUE / 1_000_000_000:.1f}B: {len(stock_list_df)}"
)

if stock_list_df.empty:
    print("No candidates found.")
    raise SystemExit(0)

# ------------------------------------------------------------
# Prepare ticker map
# ------------------------------------------------------------
tradingview_data = {}

for _, row in stock_list_df.iterrows():
    symbol = row["tv_symbol"]

    tradingview_data[symbol] = {
        "name": symbol,
        "close": float(row["close"]),
        "change": float(row["change"]),
        "transaction_value": float(row["Value.Traded"])
    }

symbols = list(tradingview_data.keys())
tickers = [f"{symbol}.JK" for symbol in symbols]

print(f"\nDownloading Yahoo historical data for {len(tickers)} candidates...")

signals = []
failed_tickers = []

# ------------------------------------------------------------
# Yahoo historical data
# ------------------------------------------------------------
for batch_start in range(0, len(tickers), BATCH_SIZE):
    batch_tickers = tickers[batch_start:batch_start + BATCH_SIZE]

    print(
        f"\nBatch {batch_start // BATCH_SIZE + 1}: "
        f"{len(batch_tickers)} stocks..."
    )

    batch_data = yf.download(
        batch_tickers,
        period="3mo",
        interval="1d",
        group_by="ticker",
        auto_adjust=False,
        progress=False,
        threads=True
    )

    if batch_data.empty:
        failed_tickers.extend(batch_tickers)
        continue

    for ticker in batch_tickers:
        symbol = ticker.replace(".JK", "")

        try:
            data = batch_data[ticker].copy()
        except (KeyError, TypeError):
            failed_tickers.append(ticker)
            continue

        if data.empty:
            failed_tickers.append(ticker)
            continue

        data = data.dropna(how="all")

        # Remove zero-volume days, consistent with the production
        # stochastic scanner.
        if "Volume" not in data.columns:
            failed_tickers.append(ticker)
            continue

        data = data[data["Volume"] > 0].copy()

        if len(data) < LOOKBACK_DAYS + 1:
            continue

        # Exclude stale / suspended securities.
        latest_date = data.index[-1].date()

        if latest_date != market_date:
            continue

        # Yahoo does not provide historical "Value.Traded" directly,
        # so use Close × Volume as the historical traded-value proxy.
        daily_value = (
            pd.to_numeric(data["Close"], errors="coerce")
            * pd.to_numeric(data["Volume"], errors="coerce")
        ).dropna()

        if len(daily_value) < LOOKBACK_DAYS + 1:
            continue

        today_value = float(daily_value.iloc[-1])

        # Compare today against the PREVIOUS 20 trading days.
        previous_20 = daily_value.iloc[-(LOOKBACK_DAYS + 1):-1]

        if len(previous_20) < LOOKBACK_DAYS:
            continue

        avg_20 = float(previous_20.mean())

        if avg_20 <= 0:
            continue

        multiple = today_value / avg_20

        if (
            today_value >= MIN_CURRENT_VALUE
            and multiple >= MIN_MULTIPLE
        ):
            tv = tradingview_data[symbol]

            signals.append({
                "symbol": symbol,
                "price": tv["close"],
                "change": tv["change"],
                "tv_value": tv["transaction_value"],
                "yahoo_value": today_value,
                "avg20": avg_20,
                "multiple": multiple
            })

# ------------------------------------------------------------
# Results
# ------------------------------------------------------------
signals.sort(key=lambda x: x["multiple"], reverse=True)
signals = signals[:MAX_RESULTS]

print("\n" + "=" * 70)
print("RESULTS")
print("=" * 70)

if not signals:
    print("\nNo stocks met the unusual-activity criteria.")
else:
    print(
        "\n"
        f"{'#':>2}  {'STOCK':<6} {'PRICE':>10} {'CHANGE':>9} "
        f"{'TV VALUE':>12} {'YF VALUE':>12} {'AVG20':>12} {'MULT':>8}"
    )
    print("-" * 85)

    for i, item in enumerate(signals, 1):
        print(
            f"{i:>2}. "
            f"{item['symbol']:<6} "
            f"{item['price']:>10,.0f} "
            f"{item['change']:>8.2f}% "
            f"{item['tv_value'] / 1_000_000_000:>10.2f}B "
            f"{item['yahoo_value'] / 1_000_000_000:>10.2f}B "
            f"{item['avg20'] / 1_000_000_000:>10.2f}B "
            f"{item['multiple']:>7.2f}x"
        )

    print("\nTelegram-style preview:")
    print("-" * 50)

    for i, item in enumerate(signals, 1):
        sign = "+" if item["change"] >= 0 else ""
        print(
            f"{i:>2}. {item['symbol']:<6} "
            f"{item['price']:,.0f}   "
            f"{sign}{item['change']:.2f}%   "
            f"{item['tv_value'] / 1_000_000_000:.1f}B   "
            f"{item['multiple']:.1f}× avg"
        )

if failed_tickers:
    print(
        f"\nYahoo tickers with no usable data: "
        f"{len(set(failed_tickers))}"
    )
    print(", ".join(sorted(set(failed_tickers))))

print("\n" + "=" * 70)
print("TEST COMPLETE")
print("=" * 70)
