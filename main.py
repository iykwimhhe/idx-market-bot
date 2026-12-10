import html
import os
from datetime import datetime
from zoneinfo import ZoneInfo

import holidays
import pandas as pd
import requests
import yfinance as yf
from tradingview_screener import Query

# ====================================
# TELEGRAM SETTINGS
# ====================================

BOT_TOKEN = os.getenv("BOT_TOKEN")
CHAT_ID = os.getenv("CHAT_ID")


def send_telegram(message: str) -> None:
    if not BOT_TOKEN or not CHAT_ID:
        print("Missing BOT_TOKEN or CHAT_ID environment variables.")
        return

    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    safe_message = html.escape(message)

    payload = {
        "chat_id": CHAT_ID,
        "text": f"<pre>{safe_message}</pre>",
        "parse_mode": "HTML",
    }

    response = requests.post(url, data=payload, timeout=15)
    print(f"Telegram status: {response.status_code}")
    if not response.ok:
        print(response.text)


# ====================================
# TIMEZONE & INDONESIAN HOLIDAY CHECK
# ====================================

WIB = ZoneInfo("Asia/Jakarta")
now_wib = datetime.now(WIB)
today_date = now_wib.date()

indo_holidays = holidays.ID()

if today_date.weekday() >= 5:
    print("Weekend — market is closed.")
    raise SystemExit

if today_date in indo_holidays:
    print(f"Today is holiday: {indo_holidays[today_date]}")
    raise SystemExit

today_str = now_wib.strftime("%A, %d %b %Y")
run_time = now_wib.strftime("%H:%M WIB")


# ====================================
# HELPER: EXTRACT TICKER DF FROM BATCH
# ====================================

def extract_ticker_df(batch_data: pd.DataFrame, yahoo_ticker: str, batch_size: int) -> pd.DataFrame:
    if batch_data is None or batch_data.empty:
        return pd.DataFrame()
    if batch_size == 1:
        return batch_data.copy()
    if isinstance(batch_data.columns, pd.MultiIndex) and yahoo_ticker in batch_data.columns.get_level_values(0):
        return batch_data[yahoo_ticker].copy()
    return pd.DataFrame()


# ====================================
# VALIDATE ACTIVE STOCKS
# ====================================

def get_active_tickers(tickers: list[str], market_date) -> set[str] | None:
    if not tickers:
        return set()

    yahoo_tickers = [f"{ticker}.JK" for ticker in tickers]

    try:
        data = yf.download(
            yahoo_tickers,
            period="5d",
            interval="1d",
            auto_adjust=False,
            progress=False,
            group_by="ticker",
            threads=True,
        )

        active_tickers = set()
        batch_len = len(yahoo_tickers)

        for ticker in tickers:
            yahoo_ticker = f"{ticker}.JK"
            try:
                ticker_data = extract_ticker_df(data, yahoo_ticker, batch_len)
                if ticker_data.empty:
                    continue

                ticker_data = ticker_data.dropna(subset=["Close"])
                ticker_data = ticker_data[ticker_data["Volume"] > 0]

                if ticker_data.empty:
                    continue

                if ticker_data.index[-1].date() == market_date:
                    active_tickers.add(ticker)
            except Exception:
                continue

        return active_tickers

    except Exception as e:
        print(f"Yahoo active stock validation failed: {e}")
        return None


# ====================================
# IHSG
# ====================================

print("Getting IHSG...")

ihsg = yf.Ticker("^JKSE")
hist = ihsg.history(period="5d").dropna()

if len(hist) < 2:
    print("IHSG data not sufficient.")
    raise SystemExit

prev_close = float(hist["Close"].iloc[-2])
today_close = float(hist["Close"].iloc[-1])
ihsg_change = ((today_close - prev_close) / prev_close) * 100
market_date = hist.index[-1].date()


# ====================================
# SINGLE TRADINGVIEW MARKET SNAPSHOT
# ====================================

print("Fetching full IDX snapshot from TradingView...")

_, market_df = (
    Query()
    .set_markets("indonesia")
    .select(
        "name",
        "close",
        "change",
        "volume",
        "Value.Traded",
        "sector",
    )
    .limit(1500)
    .get_scanner_data()
)

market_df = market_df.dropna(subset=["name", "close", "change"]).drop_duplicates(subset=["name"])

# 1. Sector Performance
sector_perf = (
    market_df.dropna(subset=["sector"])
    .groupby("sector")["change"]
    .mean()
    .sort_values(ascending=False)
)

# 2. Market Breadth
advancers = int((market_df["change"] > 0).sum())
decliners = int((market_df["change"] < 0).sum())
flat = int((market_df["change"] == 0).sum())

ratio = advancers / decliners if decliners > 0 else float("inf")

if ratio >= 2.0:
    sentiment = "🟢 Strong Bullish"
elif ratio >= 1.2:
    sentiment = "🟢 Bullish"
elif ratio >= 0.8:
    sentiment = "🟡 Mixed"
elif ratio >= 0.5:
    sentiment = "🔴 Bearish"
else:
    sentiment = "🔴 Strong Bearish"

breadth_message = (
    f"MARKET BREADTH\n"
    f"{sentiment}\n"
    f"🟢 {advancers}  "
    f"🔴 {decliners}  "
    f"🟡 {flat}\n"
    f"A/D Ratio: {ratio:.2f}\n\n"
)

# 3. Top Movers Candidates (Top 50 before active validation)
gainers_df = market_df.sort_values("change", ascending=False).head(50)
losers_df = market_df.sort_values("change", ascending=True).head(50)
value_df = (
    market_df.dropna(subset=["Value.Traded"])
    .sort_values("Value.Traded", ascending=False)
    .head(50)
)

candidate_tickers = list(
    set(gainers_df["name"]) | set(losers_df["name"]) | set(value_df["name"])
)

active_tickers = get_active_tickers(candidate_tickers, market_date)

if active_tickers is not None:
    gainers_df = gainers_df[gainers_df["name"].isin(active_tickers)].head(20)
    losers_df = losers_df[losers_df["name"].isin(active_tickers)].head(20)
    value_df = value_df[value_df["name"].isin(active_tickers)].head(20)
    print(f"Active stock validation: {len(active_tickers)} / {len(candidate_tickers)} candidates active")
else:
    gainers_df = gainers_df.head(20)
    losers_df = losers_df.head(20)
    value_df = value_df.head(20)
    print("Yahoo validation unavailable — using TradingView results unchanged.")


# ====================================
# STOCHASTIC GOLDEN CROSS & OVERSOLD (10,5,5)
# ====================================

print("Scanning Stochastic 10,5,5...")

liquid_df = market_df.dropna(subset=["Value.Traded"])
liquid_df = liquid_df[liquid_df["Value.Traded"] >= 250_000_000]

tradingview_data = {
    row["name"]: {
        "close": float(row["close"]),
        "change": float(row["change"]),
        "value_traded": float(row["Value.Traded"]),
    }
    for _, row in liquid_df.iterrows()
}

symbols = liquid_df["name"].tolist()
tickers = [f"{symbol}.JK" for symbol in symbols]

stoch_signals = []
oversold_signals = []

BATCH_SIZE = 50

for start in range(0, len(tickers), BATCH_SIZE):
    batch_tickers = tickers[start : start + BATCH_SIZE]
    batch_len = len(batch_tickers)

    print(
        f"Downloading Stochastic data "
        f"{start + 1}-{min(start + BATCH_SIZE, len(tickers))} "
        f"of {len(tickers)}..."
    )

    try:
        batch_data = yf.download(
            batch_tickers,
            period="3mo",
            interval="1d",
            progress=False,
            auto_adjust=False,
            group_by="ticker",
            threads=True,
        )
    except Exception as e:
        print(f"Batch download failed: {e}")
        continue

    for yahoo_ticker in batch_tickers:
        symbol = yahoo_ticker.replace(".JK", "")

        try:
            data = extract_ticker_df(batch_data, yahoo_ticker, batch_len).dropna(how="all")
            data = data[data["Volume"] > 0].copy()

            if data.empty or len(data) < 20:
                continue

            # Ensure the signal is from the active market session, not a stale candle
            if data.index[-1].date() != market_date:
                continue

            high = data["High"]
            low = data["Low"]
            close = data["Close"]

            lowest_low = low.rolling(10).min()
            highest_high = high.rolling(10).max()
            denom = (highest_high - lowest_low).replace(0, pd.NA)

            raw_k = ((close - lowest_low) / denom) * 100
            slow_k = raw_k.ewm(span=5, adjust=False).mean()
            slow_d = slow_k.ewm(span=5, adjust=False).mean()

            valid_k = slow_k.dropna()
            valid_d = slow_d.dropna()
            if len(valid_k) < 2 or len(valid_d) < 2:
                continue

            today_k = float(valid_k.iloc[-1])
            today_d = float(valid_d.iloc[-1])
            yesterday_k = float(valid_k.iloc[-2])
            yesterday_d = float(valid_d.iloc[-2])

            tv_data = tradingview_data.get(symbol)
            if tv_data is None:
                continue

            transaction_value = tv_data["value_traded"]
            price = tv_data["close"]
            price_change = tv_data["change"]

            # Actual Golden Cross (K <= 35)
            if (
                yesterday_k <= yesterday_d
                and today_k > today_d
                and today_k <= 35
            ):
                stoch_signals.append({
                    "name": symbol,
                    "close": price,
                    "change": price_change,
                    "transaction_value": transaction_value,
                    "k": today_k,
                    "d": today_d,
                })

            # Stochastic Oversold (K < 20, D < 40, K < D, >= Rp 1B traded)
            if (
                transaction_value >= 1_000_000_000
                and today_k < 20
                and today_d < 40
                and today_k < today_d
            ):
                oversold_signals.append({
                    "name": symbol,
                    "close": price,
                    "change": price_change,
                    "transaction_value": transaction_value,
                    "k": today_k,
                })

        except Exception as e:
            print(f"Skipping {symbol}: {e}")
            continue

stoch_signals = sorted(stoch_signals, key=lambda x: x["k"])[:20]
oversold_signals = sorted(oversold_signals, key=lambda x: x["k"])[:20]


# ====================================
# BUILD MAIN MARKET MESSAGE
# ====================================

def format_traded_billions(row: pd.Series) -> float:
    if pd.notna(row.get("Value.Traded")) and row["Value.Traded"] > 0:
        return float(row["Value.Traded"]) / 1_000_000_000
    return (float(row["close"]) * float(row["volume"])) / 1_000_000_000


main_message = (
    f"📊 IDX MARKET UPDATE\n"
    f"{today_str}\n"
    f"Run: {run_time}\n\n"
    f"IHSG : {today_close:,.2f} ({ihsg_change:+.2f}%)\n\n"
    f"{breadth_message}"
    f"SECTORS\n"
)

for sector, chg in sector_perf.items():
    if pd.isna(sector):
        continue
    arrow = "🟢" if chg > 0 else "🔴"
    sector_name = str(sector)[:18].ljust(18)
    main_message += f"{arrow} {sector_name} {chg:>6.2f}%\n"

main_message += "\n🔥 TOP GAINERS\n━━━━━━━━━━━━━━━━\n"
for i, (_, row) in enumerate(gainers_df.iterrows(), start=1):
    name = str(row["name"])[:6].ljust(6)
    traded = format_traded_billions(row)
    main_message += (
        f"{i:>2}. {name} "
        f"{row['close']:>7,.0f} "
        f"{row['change']:>6.2f}% "
        f"Rp{traded:>7.1f}B\n"
    )

main_message += "\n🩸 TOP LOSERS\n━━━━━━━━━━━━━━━━\n"
for i, (_, row) in enumerate(losers_df.iterrows(), start=1):
    name = str(row["name"])[:6].ljust(6)
    traded = format_traded_billions(row)
    main_message += (
        f"{i:>2}. {name} "
        f"{row['close']:>7,.0f} "
        f"{row['change']:>6.2f}% "
        f"Rp{traded:>7.1f}B\n"
    )

main_message += "\n💰 TOP VALUE\n━━━━━━━━━━━━━━━━\n"
for i, (_, row) in enumerate(value_df.iterrows(), start=1):
    name = str(row["name"])[:6].ljust(6)
    traded = format_traded_billions(row)
    main_message += (
        f"{i:>2}. {name} "
        f"{row['close']:>7,.0f} "
        f"Rp{traded:>7.1f}B "
        f"{row['change']:>6.2f}%\n"
    )


# ====================================
# BUILD STOCHASTIC SIGNALS MESSAGE
# ====================================

stoch_message = "⚡ STOCHASTIC GOLDEN CROSS 10,5,5\n━━━━━━━━━━━━━━━━\n"
if not stoch_signals:
    stoch_message += "No signal today.\n"
else:
    for i, stock in enumerate(stoch_signals, start=1):
        name = stock["name"][:6].ljust(6)
        traded = stock["transaction_value"] / 1_000_000_000
        stoch_message += (
            f"{i:>2}. "
            f"{name:<5} "
            f"Rp{stock['close']:>6,.0f} "
            f"{stock['change']:>6.2f}% "
            f"{traded:>5.1f}B "
            f"K{stock['k']:>5.2f}\n"
        )

stoch_message += "\n🔻 STOCHASTIC OVERSOLD 10,5,5\n━━━━━━━━━━━━━━━━\n"
if not oversold_signals:
    stoch_message += "No signal today.\n"
else:
    for i, stock in enumerate(oversold_signals, start=1):
        name = stock["name"][:6].ljust(6)
        traded = stock["transaction_value"] / 1_000_000_000
        stoch_message += (
            f"{i:>2}. "
            f"{name:<5} "
            f"Rp{stock['close']:>6,.0f} "
            f"{stock['change']:>6.2f}% "
            f"{traded:>5.1f}B "
            f"K{stock['k']:>5.2f}\n"
        )


# ====================================
# OUTPUT & SEND
# ====================================

print(main_message)
print(stoch_message)

send_telegram(main_message)
send_telegram(stoch_message)
