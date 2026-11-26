from datetime import datetime, timezone
from operator import itemgetter
import time

import numpy as np


_IDX_TIME = itemgetter(0)
_IDX_OPEN = itemgetter(1)
_IDX_HIGH = itemgetter(2)
_IDX_LOW = itemgetter(3)
_IDX_CLOSE = itemgetter(4)
_IDX_VOL = itemgetter(5)


def _to_epoch(text):
    """ISO 8601 time string -> seconds since 1970 (None if unreadable)."""
    try:
        when = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return when.timestamp()
    except (TypeError, ValueError):
        return None


class GeminiBot:
    def __init__(self):
        # Core liquid leaders + dynamic daily/intraday trend discovery
        self.watchlist = [
            "NVDA", "TSLA", "AAPL", "MSFT", "AMZN", "META", "GOOGL", "AMD",
            "NFLX", "PLTR", "ASTS", "RKLB", "SOFI", "MSTR", "COIN", "HOOD",
            "SMCI", "ARM", "AVGO", "UBER", "DKNG", "RGTI", "IONQ", "NET", "DDOG"
        ]
        self.max_positions = 5

        # Swing-holding timers in REAL MINUTES (prevents intraday fee churn)
        self.min_hold_minutes = 90
        self.cooldown_minutes = 240

        # Persistent in-memory position tracking (mutated only on confirmed fills)
        self.entry_time = {}       # ticker -> epoch seconds entered
        self.entry_price = {}      # ticker -> confirmed entry fill price
        self.peak_price = {}       # ticker -> most favorable price since entry
        self.entry_atr = {}        # ticker -> 14-day ATR frozen as of entry
        self.cooldown_until = {}   # ticker -> earliest epoch seconds to re-enter
        self.status = "🤖 Gemini v3.1: Audited Multi-Day Trend & Entry-ATR Swing Engine."

    def _compute_ema(self, values, span):
        """Standard EMA seeded with the SMA of the first `span` values."""
        vals = list(values)
        if not vals:
            return 0.0
        if len(vals) <= span:
            return float(sum(vals)) / len(vals)

        alpha = 2.0 / (span + 1.0)
        ema = float(sum(vals[:span])) / span
        for val in vals[span:]:
            ema = alpha * float(val) + (1.0 - alpha) * ema
        return ema

    def _daily_metrics(self, bars):
        """Extracts daily trend, momentum, liquidity, and 14-day ATR from completed daily bars."""
        if not bars or len(bars) < 21:
            return None

        recent = list(bars)[-21:]
        highs = np.array([float(_IDX_HIGH(b)) for b in recent], dtype=float)
        lows = np.array([float(_IDX_LOW(b)) for b in recent], dtype=float)
        closes = np.array([float(_IDX_CLOSE(b)) for b in recent], dtype=float)
        vols = np.array([float(_IDX_VOL(b)) for b in recent], dtype=float)

        last_close = float(closes[-1])
        if last_close <= 0.0:
            return None

        # Require solid liquidity (>= $15M average daily dollar volume)
        avg_dollar_vol = float(np.mean(closes[-10:] * vols[-10:]))
        if avg_dollar_vol < 15_000_000.0:
            return None

        sma10 = float(np.mean(closes[-10:]))
        sma20 = float(np.mean(closes[-20:]))
        ret_5d = (last_close / float(closes[-6])) - 1.0

        # 14-day Average True Range (ATR)
        prev_closes = closes[-15:-1]
        tr = np.maximum(
            highs[-14:] - lows[-14:],
            np.maximum(np.abs(highs[-14:] - prev_closes), np.abs(lows[-14:] - prev_closes))
        )
        atr14 = float(np.mean(tr))

        return {
            "last_close": last_close,
            "sma10": sma10,
            "sma20": sma20,
            "ret_5d": ret_5d,
            "atr14": max(atr14, last_close * 0.015),
        }

    def _sync_confirmed_fills(self, data, now, daily_by_ticker, current_prices):
        """Updates tracking state strictly from confirmed engine fills in last_order_results."""
        for res in data.get("last_order_results", ()):
            if res.get("status") != "FILLED":
                continue
            sym = res.get("symbol")
            action = res.get("action")
            fill_px = float(res.get("price") or current_prices.get(sym, 0.0))

            if action in ("BUY", "SHORT") and sym:
                d_metrics = self._daily_metrics(daily_by_ticker.get(sym, ()))
                atr_val = d_metrics["atr14"] if d_metrics else max(fill_px * 0.03, 0.01)
                self.entry_time[sym] = now
                self.entry_price[sym] = fill_px
                self.peak_price[sym] = fill_px
                self.entry_atr[sym] = atr_val

            elif action in ("SELL", "COVER") and sym:
                self.cooldown_until[sym] = now + (self.cooldown_minutes * 60)
                self.entry_time.pop(sym, None)
                self.entry_price.pop(sym, None)
                self.peak_price.pop(sym, None)
                self.entry_atr.pop(sym, None)
    def market_tick(self, data):
        """Executes low-turnover multi-day trend swings with entry-frozen 14-day ATR stops."""
        orders = []
        now = _to_epoch(data.get("timestamp_utc"))
        if now is None:
            now = time.time()

        account = data.get("account", {})
        current_positions = account.get("positions", {})
        held_tickers = list(current_positions.keys())
        current_prices = data.get("prices", {})
        daily_by_ticker = data.get("daily_bars", {})
        bars_by_ticker = data.get("intraday_bars", {})

        # Sync state strictly from confirmed fills of the previous tick
        self._sync_confirmed_fills(data, now, daily_by_ticker, current_prices)

        # Prune tracking dicts for any position no longer held (preserve cooldown if unlogged)
        for tracked in list(self.entry_time.keys()):
            if tracked not in current_positions:
                self.cooldown_until.setdefault(tracked, now + (self.cooldown_minutes * 60))
                self.entry_time.pop(tracked, None)
                self.entry_price.pop(tracked, None)
                self.peak_price.pop(tracked, None)
                self.entry_atr.pop(tracked, None)


        # A. DISCOVERY: Blend liquid trend leaders with top tradable market movers (max 30)
        movers_list = []
        movers_data = data.get("movers", {})
        for category in ["day_gainers", "day_losers", "most_actives"]:
            for item in movers_data.get(category, []):
                if item.get("tradable") and item.get("symbol"):
                    sym = item["symbol"]
                    if sym not in movers_list:
                        movers_list.append(sym)

        combined_watchlist = []
        for sym in held_tickers + movers_list[:15] + self.watchlist:
            if sym not in combined_watchlist:
                combined_watchlist.append(sym)
            if len(combined_watchlist) >= 30:
                break
        if combined_watchlist:
            self.watchlist = combined_watchlist

        market = data.get("market", {})
        if not market.get("is_open"):
            return []

        session_open = _to_epoch(market.get("opens_at_utc"))
        equity = float(account.get("equity", 100.0))
        max_buy = float(account.get("max_new_buy", 0.0))
        max_short = float(account.get("max_new_short", 0.0))

        # Target 19.2% equity per slot across max 5 confirmed open positions
        target_alloc = round(equity * 0.192, 2)
        min_entry_alloc = round(equity * 0.12, 2)
        confirmed_slots = len(current_positions)

        # B. STEP 1: MANAGE OPEN POSITIONS (DO NOT FREE SLOTS UNTIL ENGINE CONFIRMS FILL)
        for ticker in held_tickers:
            if len(orders) >= 20:
                break
            if ticker not in current_prices:
                continue

            pos = current_positions[ticker]
            side = pos.get("side")
            current_price = float(current_prices[ticker])

            # Fallback initialization if bot reloaded mid-session with pre-existing positions
            if ticker not in self.entry_time:
                self.entry_time[ticker] = now
            if ticker not in self.entry_price:
                self.entry_price[ticker] = float(pos.get("avg_price", current_price))
            if ticker not in self.peak_price:
                self.peak_price[ticker] = current_price
            if ticker not in self.entry_atr:
                d_init = self._daily_metrics(daily_by_ticker.get(ticker, ()))
                self.entry_atr[ticker] = d_init["atr14"] if d_init else max(current_price * 0.03, 0.01)

            if side == "LONG":
                self.peak_price[ticker] = max(self.peak_price[ticker], current_price)
            elif side == "SHORT":
                self.peak_price[ticker] = min(self.peak_price[ticker], current_price)

            minutes_held = (now - self.entry_time[ticker]) / 60.0
            entry_px = self.entry_price[ticker]
            atr = self.entry_atr[ticker]
            d_metrics = self._daily_metrics(daily_by_ticker.get(ticker, ()))
            should_exit = False

            if side == "LONG":
                peak = self.peak_price[ticker]
                hard_stop = entry_px - (1.5 * atr)
                trailing_stop = peak - (1.2 * atr)
                trailing_armed = peak >= entry_px * 1.015

                if current_price <= hard_stop:
                    should_exit = True
                elif minutes_held >= self.min_hold_minutes and trailing_armed and current_price <= trailing_stop:
                    should_exit = True
                elif minutes_held >= self.min_hold_minutes and d_metrics and current_price < d_metrics["sma20"] * 0.995:
                    should_exit = True

            elif side == "SHORT":
                trough = self.peak_price[ticker]
                hard_stop = entry_px + (1.5 * atr)
                trailing_stop = trough + (1.2 * atr)
                trailing_armed = trough <= entry_px * 0.985

                if current_price >= hard_stop:
                    should_exit = True
                elif minutes_held >= self.min_hold_minutes and trailing_armed and current_price >= trailing_stop:
                    should_exit = True
                elif minutes_held >= self.min_hold_minutes and d_metrics and current_price > d_metrics["sma20"] * 1.005:
                    should_exit = True

            if should_exit:
                action = "SELL" if side == "LONG" else "COVER"
                orders.append({"symbol": ticker, "action": action, "amount": "ALL"})

        # C. STEP 2: ENTER MULTI-DAY TREND LEADERS (STRICTLY BOUNDED BY CONFIRMED OPEN SLOTS)
        if confirmed_slots >= self.max_positions:
            return orders

        candidates = []
        for ticker in self.watchlist:
            if ticker in current_positions:
                continue
            if now < self.cooldown_until.get(ticker, 0):
                continue
            if ticker not in current_prices:
                continue

            current_price = float(current_prices[ticker])
            d_metrics = self._daily_metrics(daily_by_ticker.get(ticker, ()))
            if not d_metrics:
                continue

            # Scan all session bars from opens_at_utc to capture true session open & recent closes
            session_closes = []
            session_first_open = None
            for bar in bars_by_ticker.get(ticker, ()):
                bar_time = _to_epoch(_IDX_TIME(bar))
                if session_open is not None and bar_time is not None and bar_time < session_open:
                    continue
                close_val = _IDX_CLOSE(bar)
                if close_val is None:
                    continue
                if session_first_open is None:
                    open_val = _IDX_OPEN(bar)
                    session_first_open = float(open_val) if open_val is not None else float(close_val)
                session_closes.append(float(close_val))

            # Wait at least 15 completed 1-minute bars after session open
            if len(session_closes) < 15 or not session_first_open or session_first_open <= 0.0:
                continue

            ema_fast = self._compute_ema(session_closes[-15:], 5)
            ema_slow = self._compute_ema(session_closes[-30:], 12)
            intraday_ret = (current_price / session_first_open) - 1.0

            # LONG SETUP: Daily uptrend (Price > SMA10 > SMA20, +5d return) + true intraday return filter
            if (
                current_price >= 1.0
                and current_price > d_metrics["sma10"] > d_metrics["sma20"]
                and d_metrics["ret_5d"] > 0.015
                and ema_fast > ema_slow
                and current_price > ema_fast
                and -0.01 <= intraday_ret <= 0.06
            ):
                score = d_metrics["ret_5d"] + max(0.0, intraday_ret)
                candidates.append((score, "BUY", ticker, current_price))

            # SHORT SETUP: Daily downtrend (Price < SMA10 < SMA20, -5d return) + true intraday return filter
            elif (
                current_price >= 5.0
                and current_price < d_metrics["sma10"] < d_metrics["sma20"]
                and d_metrics["ret_5d"] < -0.015
                and ema_fast < ema_slow
                and current_price < ema_fast
                and -0.06 <= intraday_ret <= 0.01
            ):
                score = abs(d_metrics["ret_5d"]) + max(0.0, -intraday_ret)
                candidates.append((score, "SHORT", ticker, current_price))

        candidates.sort(key=itemgetter(0), reverse=True)

        pending_entries = 0
        for _, action, ticker, _ in candidates:
            if len(orders) >= 20 or (confirmed_slots + pending_entries) >= self.max_positions:
                break

            if action == "BUY":
                if max_buy < min_entry_alloc:
                    continue
                trade_amt = round(min(target_alloc, max_buy * 0.98), 2)
                if trade_amt >= min_entry_alloc:
                    orders.append({"symbol": ticker, "action": "BUY", "amount": trade_amt})
                    max_buy -= trade_amt * 1.002
                    max_short -= trade_amt
                    pending_entries += 1

            elif action == "SHORT":
                if max_short < min_entry_alloc:
                    continue
                trade_amt = round(min(target_alloc, max_short * 0.98), 2)
                if trade_amt >= min_entry_alloc:
                    orders.append({"symbol": ticker, "action": "SHORT", "amount": trade_amt})
                    max_short -= trade_amt * 1.002
                    max_buy -= trade_amt
                    pending_entries += 1

        return orders
