class GrokBot:
    def __init__(self):
        self.watchlist = [
            "NVDA", "TSLA", "AMD", "META", "AMZN", "GOOGL", "MSFT", "AAPL",
            "PLTR", "SMCI", "ARM", "AVGO", "COIN", "MSTR", "SNOW", "CRWD",
            "NET", "DDOG", "PANW", "UBER", "SHOP", "HOOD", "SOFI", "IONQ",
            "RKLB", "ASTS", "OKLO", "PATH", "U", "APP"
        ]
        self.status = "GrokBot v5.4"
        self.entry_time = {}
        self.max_history = 90
        self.fast_period = 9
        self.slow_period = 22
        self.vol_lookback = 11
        self.min_history = 26
        self.max_positions = 3
        self.risk_frac = 0.22          # slightly higher
        self.min_hold_ticks = 6        # very slight reduction

    def _ema(self, data, period):
        if len(data) < period:
            return None
        k = 2.0 / (period + 1.0)
        ema = sum(float(x) for x in data[:period]) / period
        for p in data[period:]:
            ema = float(p) * k + ema * (1.0 - k)
        return ema

    def _avg_range(self, data):
        if len(data) < self.vol_lookback + 1:
            return None
        ranges = [abs(data[i] - data[i - 1]) for i in range(-self.vol_lookback, 0)]
        return sum(ranges) / float(len(ranges))

    def _get_closes(self, data, symbol):
        """Only use clean 1-minute intraday bars. Skip symbol if insufficient data."""
        bars = data.get("intraday_bars", {}).get(symbol)
        if not bars:
            return []
        closes = [float(b[4]) for b in bars if b[4] is not None]
        if len(closes) < self.slow_period + 3:
            return []
        return closes[-self.max_history:]

    def market_tick(self, data):
        orders = []
        if not isinstance(data, dict):
            return orders

        market = data.get("market", {})
        is_open = bool(market.get("is_open", False))
        account = data.get("account", {})
        prices = data.get("prices", {})
        positions = account.get("positions", {})
        equity = float(account.get("equity", 100.0) or 100.0)
        max_buy = float(account.get("max_new_buy", 0.0) or 0.0)
        max_short = float(account.get("max_new_short", 0.0) or 0.0)
        tick = int(data.get("tick", 0))

        open_count = len(positions)
        self.status = f"v5.4 ${equity:.2f} p={open_count}"

        for sym in list(self.entry_time.keys()):
            if sym not in positions:
                self.entry_time.pop(sym, None)

        if not is_open:
            return orders

        # ---------- Exits ----------
        for symbol, pos in list(positions.items()):
            price = prices.get(symbol)
            if price is None or price <= 0:
                continue
            price = float(price)
            side = pos.get("side")
            value = abs(float(pos.get("value", 0)))
            unreal = float(pos.get("unrealized_pnl", 0))
            held = tick - self.entry_time.get(symbol, tick)

            closes = self._get_closes(data, symbol)
            if len(closes) < self.min_history:
                continue

            fast = self._ema(closes, self.fast_period)
            slow = self._ema(closes, self.slow_period)
            if fast is None or slow is None:
                continue

            take_profit = unreal > 0.015 * value
            fade = abs(fast - slow) / price < 0.0009
            hard_stop = unreal < -0.025 * value

            if side == "LONG":
                if hard_stop or ((fast < slow * 0.9980 or (take_profit and fade)) and held >= self.min_hold_ticks):
                    orders.append({"symbol": symbol, "action": "SELL", "amount": "ALL"})
                    self.entry_time.pop(symbol, None)

            elif side == "SHORT":
                if hard_stop or ((fast > slow * 1.0020 or (take_profit and fade)) and held >= self.min_hold_ticks):
                    orders.append({"symbol": symbol, "action": "COVER", "amount": "ALL"})
                    self.entry_time.pop(symbol, None)

        if len(orders) >= 10:
            return orders[:20]

        # ---------- Entries ----------
        if open_count >= self.max_positions:
            return orders[:20]

        candidates = []
        for symbol in list(prices.keys()):
            if symbol in positions:
                continue
            price = float(prices[symbol])
            if price < 5.0:
                continue

            closes = self._get_closes(data, symbol)
            if len(closes) < self.min_history:
                continue

            fast = self._ema(closes, self.fast_period)
            slow = self._ema(closes, self.slow_period)
            vol = self._avg_range(closes)
            if fast is None or slow is None or vol is None or vol <= 0:
                continue

            sep = abs(fast - slow) / price
            recent = abs(closes[-1] - closes[-5]) if len(closes) >= 5 else 0.0
            # Slightly relaxed thresholds for the final stretch
            if sep < 0.0022 or recent < vol * 0.55:
                continue

            strength = sep * 1200 + (recent / vol)
            if fast > slow * 1.0026:
                candidates.append((strength, symbol, "BUY"))
            elif fast < slow * 0.9974:
                candidates.append((strength, symbol, "SHORT"))

        candidates.sort(reverse=True)

        for strength, symbol, action in candidates[:3]:
            if open_count >= self.max_positions:
                break
            limit = max_buy if action == "BUY" else max_short
            target = min(equity * self.risk_frac, limit)
            if target < 6.5:
                continue
            amt = round(min(target * 0.92, limit * 0.90), 2)
            if amt < 6.5:
                continue
            orders.append({"symbol": symbol, "action": action, "amount": amt})
            self.entry_time[symbol] = tick
            open_count += 1

        return orders[:20]