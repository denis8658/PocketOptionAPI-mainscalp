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
        self.last_live = {}
        self.snapshot_time = {}
        self.retry_after = {}

    def record(self, asset, t, p):
        """Keep live samples independent of the period used for changeSymbol."""
        quotes = self.live.setdefault(asset, OrderedDict())
        self.live.move_to_end(asset)
        if (t, p) in quotes:
            return
        if asset not in self.last_live or t >= self.last_live[asset][0]:
            self.last_live[asset] = (t, time.monotonic())
        quotes[t, p] = None
        if len(quotes) > self.rows:
            quotes.popitem(last=False)
        if len(self.live) > self.capacity:
            old, _ = self.live.popitem(last=False)
            self.last_live.pop(old, None)

    def stale(self, key):
        last = max(self.snapshot_time.get(key, -math.inf),
                   self.last_live.get(key[0], (0, -math.inf))[1])
        return time.monotonic() - last > 10

    def samples(self, key):
        ticks = self.entries[key][0]
        return sorted(dict.fromkeys((*ticks, *self.live.get(key[0], ()))), key=lambda k: k[0])[-self.rows:]

    def needs_repair(self, key):
        if key not in self.entries or time.monotonic() < self.retry_after.get(key, 0):
            return False
        if self.stale(key):
            return True
        samples = self.samples(key)
        if not samples:
            return True
        # Only recent holes are reachable with changeSymbol.
        end = samples[-1][0]
        period = key[1]
        return any(b[0] >= end - 600 and
                   (b[0] - a[0] > 2 or b[0] // period - a[0] // period > 1)
                   for a, b in zip(samples, samples[1:]))

    async def repair(self, client, key):
        # Called under the shared subscription lock. Keep usable data on timeout.
        self.retry_after[key] = time.monotonic() + 30
        try:
            await self.request(client, key, timeout=3)
        except Exception:
            return False
        return True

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
        self.aggregate(bars, sorted(samples, key=lambda k: k[0]), period, current)
        return {**tick, "period": period, "as_of": cutoff, "history_received_at": received,
                "candles": [bars[t] for t in sorted(bars)],
                "missing_intervals": [t for t in range(start, current, period) if t not in bars]}

    @staticmethod
    def aggregate(bars, samples, period, current):
        for t, p in samples:
            bucket = int(t) // period * period
            if bucket not in bars:
                bars[bucket] = dict(t=bucket, open=p, high=p, low=p, close=p,
                                    source="ticks", closed=bucket < current, tick_count=1)
            elif bars[bucket].get("source") == "ticks":
                bar = bars[bucket]
                bar["close"] = p
                bar["high"] = max(bar["high"], p)
                bar["low"] = min(bar["low"], p)
                bar["tick_count"] += 1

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
        self.snapshot_time[key] = time.monotonic()
        self.entries[key] = ordered(ticks), ordered(bars), time.time()
        self.entries.move_to_end(key)
        if len(self.entries) > self.capacity:
            old, _ = self.entries.popitem(last=False)
            self.snapshot_time.pop(old, None)
            self.retry_after.pop(old, None)
        if key in self.pending:
            self.pending[key].set()

    def read(self, key, limit, before=None):
        if key not in self.entries:
            return None
        self.entries.move_to_end(key)
        asset, period = key
        _, native, received = self.entries[key]
        samples = self.samples(key)
        if before is not None:
            samples = [k for k in samples if k[0] < before]
        last = samples[-1][0] if samples else None
        current = int(last) // period * period if last is not None else math.inf
        bars = {t: bar for t, bar in native.items()
                if t % period == 0 and (before is None or t + period <= before)
                and (t < current or (asset not in self.live and t > current))}
        self.aggregate(bars, samples, period, current)
        if before is not None and current + period > before:
            bars.pop(current, None)
        times = sorted(bars)[-limit:]
        page = samples[-limit:]
        return {"asset": asset, "period": period, "source": "history_update",
                "received_at": received, "as_of": last, "stale": self.stale(key),
                "includes_live": asset in self.live,
                "ticks": [{"t": t, "p": p} for t, p in page],
                "candles": [bars[t] for t in times],
                "tick_gaps": [[a[0], b[0]] for a, b in zip(page, page[1:]) if b[0]-a[0] > 2],
                "candle_gaps": [[a+period, b] for a, b in zip(times, times[1:]) if b-a > period]}

    async def request(self, client, key, timeout=10):
        """Caller serializes changes of symbol on the shared connection."""
        ready = self.pending[key] = asyncio.Event()
        async def fetch():
            await client.subscribe_ticks(key[0], timeframe=key[1], wait_timeout=0)
            await ready.wait()
        try:
            await asyncio.wait_for(fetch(), timeout)
            if self.needs_repair(key):
                self.retry_after[key] = time.monotonic() + 30
        finally:
            self.pending.pop(key, None)
