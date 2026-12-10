import html
import os
import time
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


def send_telegram(message: str, retries: int = 3, backoff: float = 3.0) -> None:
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

    for attempt in range(1, retries + 1):
        try:
            response = requests.post(url, data=payload, timeout=15)
            print(f"Telegram status: {response.status_code}")
            if response.ok:
                return
            print(f"Telegram error response: {response.text}")
        except requests.RequestException as e:
            print(f"Telegram send attempt {attempt}/{retries} failed: {e}")

        if attempt < retries:
            time.sleep(backoff * attempt)


def yf_download_with_retry(tickers, period: str, retries: int = 3, backoff: float = 3.0) -> pd.DataFrame:
    last_error = None
    for attempt in range(1, retries + 1):
        try:
            data = yf.download(
                tickers,
                period=period,
                interval="1d",
                auto_adjust=False,
                progress=False,
                group_by="ticker",
                threads=True,
            )
            if data is not None and not data.empty:
                return data
            raise ValueError("Empty DataFrame returned by yfinance")
        except Exception as e:
            last_error = e
            print(f"yfinance download attempt {attempt}/{retries} failed: {e}")
            if attempt < retries:
                time.sleep(backoff * attempt)

    raise RuntimeError(f"yfinance download failed after {retries} attempts: {last_error}")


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
        data = yf_download_with_retry(yahoo_tickers, period="5d")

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

ihsg_hist = pd.DataFrame()
for attempt in range(1, 4):
    try:
        ihsg_hist = yf.Ticker("^JKSE").history(period="5d").dropna()
        if len(ihsg_hist) >= 2:
            break
    except Exception as e:
        print(f"IHSG fetch attempt {attempt}/3 failed: {e}")
    if attempt < 3:
        time.sleep(3.0 * attempt)

if len(ihsg_hist) < 2:
    print("IHSG data not sufficient.")
    raise SystemExit

prev_close = float(ihsg_hist["Close"].iloc[-2])
today_close = float(ihsg_hist["Close"].iloc[-1])
ihsg_change = ((today_close - prev_close) / prev_close) * 100
market_date = ihsg_hist.index[-1].date()


# ====================================
# SINGLE TRADINGVIEW MARKET SNAPSHOT
# ====================================

print("Fetching full IDX snapshot from TradingView...")

market_df = pd.DataFrame()
for attempt in range(1, 4):
    try:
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
        if not market_df.empty:
            break
    except Exception as e:
        print(f"TradingView fetch attempt {attempt}/3 failed: {e}")
    if attempt < 3:
        time.sleep(3.0 * attempt)

if market_df.empty:
    print("Failed to fetch TradingView market snapshot.")
    raise SystemExit

market_df = market_df.dropna(subset=["name", "close", "change"]).drop_duplicates(subset=["name"])

# Total IDX Turnover (in Trillions)
total_turnover_t = market_df["Value.Traded"].fillna(0).sum() / 1_000_000_000_000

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
# STOCHASTIC & UNUSUAL VOLUME SCAN
# ====================================

print("Scanning Stochastic 10,5,5 & Unusual Volume...")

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
volume_breakouts = []

BATCH_SIZE = 50

for start in range(0, len(tickers), BATCH_SIZE):
    batch_tickers = tickers[start : start + BATCH_SIZE]
    batch_len = len(batch_tickers)

    print(
        f"Downloading batch data "
        f"{start + 1}-{min(start + BATCH_SIZE, len(tickers))} "
        f"of {len(tickers)}..."
    )

    try:
        batch_data = yf_download_with_retry(batch_tickers, period="3mo")
    except Exception as e:
        print(f"Batch download failed after retries: {e}")
        continue

    for yahoo_ticker in batch_tickers:
        symbol = yahoo_ticker.replace(".JK", "")

        try:
            data = extract_ticker_df(batch_data, yahoo_ticker, batch_len).dropna(how="all")
            data = data[data["Volume"] > 0].copy()

            if data.empty or len(data) < 21:
                continue

            # Ensure the signal is from the active market session, not a stale candle
            if data.index[-1].date() != market_date:
                continue

            tv_data = tradingview_data.get(symbol)
            if tv_data is None:
                continue

            transaction_value = tv_data["value_traded"]
            price = tv_data["close"]
            price_change = tv_data["change"]

            # ------------------------------------
            # UNUSUAL VOLUME BREAKOUT (>= 2.5x 20D Avg, >= 5B Turnover)
            # ------------------------------------
            prior_20d_avg_vol = float(data["Volume"].iloc[-21:-1].mean())
            today_vol = float(data["Volume"].iloc[-1])

            if (
                prior_20d_avg_vol > 0
                and transaction_value >= 5_000_000_000
            ):
                rvol = today_vol / prior_20d_avg_vol
                if rvol >= 2.5:
                    volume_breakouts.append({
                        "name": symbol,
                        "close": price,
                        "change": price_change,
                        "transaction_value": transaction_value,
                        "rvol": rvol,
                    })

            # ------------------------------------
            # STOCHASTIC 10,5,5
            # ------------------------------------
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

            # Stochastic Oversold (K < 20, D < 40, K < D, >= 1B traded)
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
volume_breakouts = sorted(volume_breakouts, key=lambda x: x["rvol"], reverse=True)[:15]


# ====================================
# BUILD MAIN MARKET MESSAGE
# ====================================

def format_traded_billions(row: pd.Series) -> float:
    if pd.notna(row.get("Value.Traded")) and row["Value.Traded"] > 0:
        return float(row["Value.Traded"]) / 1_000_000_000
    return (float(row["close"]) * float(row["volume"])) / 1_000_000_000


def format_mover_row(index: int, row: pd.Series) -> str:
    name = str(row["name"])[:6].ljust(6)
    traded = format_traded_billions(row)
    return (
        f"{index:>2}. {name} "
        f"{row['close']:>7,.0f} "
        f"{row['change']:>+6.2f}% "
        f"{traded:>6.1f}B\n"
    )


main_message = (
    f"📊 IDX MARKET UPDATE\n"
    f"{today_str}\n"
    f"Run: {run_time}\n\n"
    f"IHSG     : {today_close:,.2f} ({ihsg_change:+.2f}%)\n"
    f"Turnover : {total_turnover_t:,.2f}T\n\n"
    f"{breadth_message}"
    f"SECTORS\n"
)

for sector, chg in sector_perf.items():
    if pd.isna(sector):
        continue
    arrow = "🟢" if chg > 0 else "🔴"
    sector_name = str(sector)[:18].ljust(18)
    main_message += f"{arrow} {sector_name} {chg:>+6.2f}%\n"

main_message += "\n🔥 TOP GAINERS\n━━━━━━━━━━━━━━━━\n"
for i, (_, row) in enumerate(gainers_df.iterrows(), start=1):
    main_message += format_mover_row(i, row)

main_message += "\n🩸 TOP LOSERS\n━━━━━━━━━━━━━━━━\n"
for i, (_, row) in enumerate(losers_df.iterrows(), start=1):
    main_message += format_mover_row(i, row)

main_message += "\n💰 TOP VALUE\n━━━━━━━━━━━━━━━━\n"
for i, (_, row) in enumerate(value_df.iterrows(), start=1):
    main_message += format_mover_row(i, row)


# ====================================
# BUILD TECHNICAL SIGNALS MESSAGE
# ====================================

def format_stoch_row(index: int, stock: dict) -> str:
    name = stock["name"][:6].ljust(6)
    traded = stock["transaction_value"] / 1_000_000_000
    return (
        f"{index:>2}. {name} "
        f"{stock['close']:>7,.0f} "
        f"{stock['change']:>+6.2f}% "
        f"{traded:>6.1f}B "
        f"K{stock['k']:>5.2f}\n"
    )


def format_volume_row(index: int, stock: dict) -> str:
    name = stock["name"][:6].ljust(6)
    traded = stock["transaction_value"] / 1_000_000_000
    return (
        f"{index:>2}. {name} "
        f"{stock['close']:>7,.0f} "
        f"{stock['change']:>+6.2f}% "
        f"{traded:>6.1f}B "
        f"{stock['rvol']:>4.1f}x\n"
    )


stoch_message = "⚡ STOCHASTIC GOLDEN CROSS 10,5,5\n━━━━━━━━━━━━━━━━\n"
if not stoch_signals:
    stoch_message += "No signal today.\n"
else:
    for i, stock in enumerate(stoch_signals, start=1):
        stoch_message += format_stoch_row(i, stock)

stoch_message += "\n🔻 STOCHASTIC OVERSOLD 10,5,5\n━━━━━━━━━━━━━━━━\n"
if not oversold_signals:
    stoch_message += "No signal today.\n"
else:
    for i, stock in enumerate(oversold_signals, start=1):
        stoch_message += format_stoch_row(i, stock)

stoch_message += "\n🔊 UNUSUAL VOLUME (>=2.5x)\n━━━━━━━━━━━━━━━━\n"
if not volume_breakouts:
    stoch_message += "No signal today.\n"
else:
    for i, stock in enumerate(volume_breakouts, start=1):
        stoch_message += format_volume_row(i, stock)


# ====================================
# OUTPUT & SEND
# ====================================

print(main_message)
print(stoch_message)

send_telegram(main_message)
send_telegram(stoch_message)
