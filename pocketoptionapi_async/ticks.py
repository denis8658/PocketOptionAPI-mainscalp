"""Parse only quotes with an explicit broker timestamp."""
import math
from typing import Any, Optional


def _first(obj, *keys):
    for key in keys:
        if obj.get(key) is not None:
            return obj[key]
    return None

def _tick(asset, ts, price, selected):
    if not isinstance(asset, str) or not asset or (selected is not None and asset != selected):
        return None
    if isinstance(ts, bool) or isinstance(price, bool):
        return None
    try:
        ts, price = float(ts), float(price)
        if ts > 10_000_000_000:
            ts /= 1000.0
        if ts >= 253402214400 or not math.isfinite(ts) or not math.isfinite(price) or ts <= 0 or price <= 0:
            return None
    except (ValueError, TypeError, OverflowError):
        return None
    # DO NOT truncate the fractional timestamp or manufacture it from arrival time.
    return {"asset": asset, "t": ts, "p": price}

def extract_ticks(payload: Any, selected: Optional[str] = None):
    """Accept the broker's raw tick arrays or explicit quote dictionaries, never OHLC."""
    if isinstance(payload, (list, tuple)):
        if len(payload) >= 3 and isinstance(payload[0], str):
            tick = _tick(payload[0], payload[1], payload[2], selected)
            return [tick] if tick is not None else []
        result = []
        for item in payload:
            if isinstance(item, (list, tuple, dict)):
                result.extend(extract_ticks(item, selected))
        return result
    if isinstance(payload, dict):
        if any(key in payload for key in ("candles", "history", "open", "high", "low", "close")):
            return []
        asset = _first(payload, "asset", "symbol", "active")
        price = _first(payload, "price", "rate", "value")
        ts = _first(payload, "timestamp", "time", "t")
        if asset is not None and price is not None and ts is not None and "period" not in payload:
            tick = _tick(asset, ts, price, selected)
            return [tick] if tick is not None else []
        if "period" not in payload:
            for field in ("ticks", "data"):
                if isinstance(payload.get(field), (list, tuple)):
                    return extract_ticks(payload[field], selected)
    return []
