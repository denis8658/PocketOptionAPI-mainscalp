"""Bounded broker history. Never feed snapshots into live quote callbacks."""
import asyncio
import math
import time
from collections import OrderedDict
from .ticks import _tick


class MarketHistory:
    def __init__(self, capacity=16, rows=10000):
        self.capacity, self.rows = capacity, rows
        self.entries = OrderedDict()
        self.pending = {}
        self.live = OrderedDict()

    def record(self, asset, t, p):
        """Keep live samples independent of the period used for changeSymbol."""
        quotes = self.live.setdefault(asset, OrderedDict())
        self.live.move_to_end(asset)
        quotes[t, p] = None
        if len(quotes) > self.rows:
            quotes.popitem(last=False)
        if len(self.live) > self.capacity:
            self.live.popitem(last=False)

    def synchronized(self, tick, period, limit):
        """Cut both sources at one immutable broker tick, without awaiting I/O."""
        asset, cutoff, price = tick["asset"], tick["timestamp"], tick["price"]
        current = int(cutoff) // period * period
        start = current - (limit - 1) * period
        history, native, received = self.entries.get((asset, period), ({}, {}, None))
        # Only a complete interval may use native OHLC. A snapshot for the
        # current interval could contain prices newer than the reference tick.
        bars = {t: dict(bar, source="native", closed=True)
                for t, bar in native.items() if start <= t < current and t % period == 0}
        samples = {k: None for k in history if start <= k[0] < cutoff}
        samples.update((k, None) for k in self.live.get(asset, ()) if start <= k[0] <= cutoff)
        samples.pop((cutoff, price), None)
        samples[cutoff, price] = None
        for t, p in sorted(samples, key=lambda k: k[0]):
            bucket = int(t) // period * period
            if bucket not in bars:
                bars[bucket] = dict(t=bucket, open=p, high=p, low=p, close=p,
                                    source="ticks", closed=bucket < current, tick_count=1)
            elif bars[bucket]["source"] == "ticks":
                bar = bars[bucket]
                bar["close"] = p
                bar["high"] = max(bar["high"], p)
                bar["low"] = min(bar["low"], p)
                bar["tick_count"] += 1
        return {**tick, "period": period, "as_of": cutoff, "history_received_at": received,
                "candles": [bars[t] for t in sorted(bars)],
                "missing_intervals": [t for t in range(start, current, period) if t not in bars]}

    def ingest(self, data):
        if not isinstance(data, dict):
            return
        asset = data.get("asset")
        period = data.get("period")
        if not isinstance(asset, str) or not asset or not str(period).isdecimal():
            return
        if len(str(period)) > 6 or int(period) < 1:
            return
        key = asset, int(period)
        ticks, bars, _ = self.entries.get(key, ({}, {}, None))
        updated = False
        for field in ("history", "candles"):
            items = data.get(field)
            if not isinstance(items, list):
                continue
            for row in items:
                if not isinstance(row, (list, tuple)) or len(row) < 2:
                    continue
                quote = _tick(asset, row[0], row[1], None)
                if not quote:
                    continue
                t, p = quote["t"], quote["p"]
                if field == "history":
                    if len(row) != 2:
                        continue
                    ticks[t, p] = {"t": t, "p": p}
                else:
                    if len(row) < 5:
                        continue
                    try:
                        close, high, low = map(float, row[2:5])
                    except (ValueError, TypeError, OverflowError):
                        continue
                    if not (0 < low <= min(p, close) <= max(p, close) <= high
                            and math.isfinite(high) and math.isfinite(close)):
                        continue
                    bars[t] = {"t": t, "open": p, "close": close, "high": high, "low": low}
                updated = True
        if not updated:
            return
        def ordered(values):
            return dict(sorted(values.items(), key=lambda pair: pair[1]["t"])[-self.rows:])
        self.entries[key] = ordered(ticks), ordered(bars), time.time()
        self.entries.move_to_end(key)
        if len(self.entries) > self.capacity:
            self.entries.popitem(last=False)
        if key in self.pending:
            self.pending[key].set()

    def read(self, key, limit, before=None):
        if key not in self.entries:
            return None
        self.entries.move_to_end(key)
        ticks, bars, received = self.entries[key]
        def page(values):
            return [v for v in values.values() if before is None or v["t"] < before][-limit:]
        return {"asset": key[0], "period": key[1], "source": "history_update",
                "received_at": received, "ticks": page(ticks), "candles": page(bars)}

    async def request(self, client, key, timeout=10):
        """Caller serializes changes of symbol on the shared connection."""
        ready = self.pending[key] = asyncio.Event()
        async def fetch():
            await client.subscribe_ticks(key[0], timeframe=key[1], wait_timeout=0)
            await ready.wait()
        try:
            await asyncio.wait_for(fetch(), timeout)
        finally:
            self.pending.pop(key, None)
