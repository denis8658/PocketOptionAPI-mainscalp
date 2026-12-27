import asyncio
import unittest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pocketoptionapi_async.history import MarketHistory
from pocketoptionapi_async.tick_stream import register_tick_stream

ASSET = "USDJPY_otc"
PATH = "/api/history/" + ASSET
DATA = dict(asset=ASSET, period=5,
            history=[[1795928064.643, 160.215], [1795928064.127, 160.215],
                     [1795928064.127, 160.215], [None, 0]],
            candles=[[1795928515, 160.22, 160.207, 160.22, 160.206, 7],
                     [1795928510, 160.232, 160.22, 160.232, 160.22, 7]])


class Broker:
    is_authenticated = True

    def __init__(self):
        self.market_history = MarketHistory()
        self.calls = []

    def get_latest_tick(self, asset):
        return getattr(self, "latest", {}).get(asset)

    async def subscribe_ticks(self, asset, timeframe=60, wait_timeout=0):
        self.calls.append((asset, timeframe))
        self.market_history.ingest(dict(DATA, asset=asset, period=timeframe))

    def add_event_callback(self, *args):
        pass

    def remove_event_callback(self, *args):
        pass


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.broker = Broker()
        async def get_client():
            return self.broker
        app = FastAPI()
        register_tick_stream(app, get_client)
        self.api = TestClient(app)

    def test_native(self):
        result = self.api.get(PATH).json()
        self.assertEqual([t["t"] for t in result["ticks"]], [1795928064.127, 1795928064.643])
        self.assertEqual(result["candles"][-1], dict(t=1795928515, open=160.22,
                         close=160.207, high=160.22, low=160.206))

    def test_cache(self):
        for query in ("", "?limit=1", "?refresh=true", "?period=15"):
            self.assertEqual(self.api.get(PATH + query).status_code, 200)
        self.assertEqual(self.broker.calls, [(ASSET, 5), (ASSET, 5), (ASSET, 15)])

    def test_filters(self):
        result = self.api.get(PATH+"?before=1795928064.643").json()
        self.assertEqual(len(result["ticks"]), 1)
        self.assertEqual(result["candles"], [])
        self.assertEqual(len(self.api.get(PATH+"?limit=1").json()["candles"]), 1)
        self.assertEqual(self.api.get(PATH+"?limit=0").status_code, 422)

    def test_stream_conflict(self):
        with self.api.websocket_connect("/ws/market/EURUSD_otc") as stream:
            self.assertEqual(stream.receive_json()["type"], "ready")
            self.assertEqual(self.api.get(PATH).status_code, 409)
            self.assertEqual(len(self.broker.calls), 1)

    def test_timeout(self):
        async def wrong(*args, **kwargs):
            self.broker.market_history.ingest(dict(DATA, period=15))
        self.broker.subscribe_ticks = wrong
        cache = self.broker.market_history
        with self.assertRaises(asyncio.TimeoutError):
            asyncio.run(cache.request(self.broker, (ASSET, 5), timeout=0.02))
        self.assertFalse(cache.pending)

    def test_bounds(self):
        cache = MarketHistory(capacity=1, rows=1)
        cache.ingest(DATA)
        self.assertEqual(cache.read((ASSET, 5), 2)["ticks"][0]["t"], 1795928064.643)
        cache.ingest(dict(DATA, period=60))
        self.assertIsNone(cache.read((ASSET, 5), 2))

    def quote(self, t, p):
        self.broker.latest = {ASSET: dict(asset=ASSET, timestamp=t, price=p, source="stream")}
        self.broker.market_history.record(ASSET, t, p)

    def test_same_cutoff(self):
        self.quote(1795928515.015, 160.218)
        result = self.api.get("/api/ticks/" + ASSET).json()
        self.assertEqual(result["as_of"], result["timestamp"])
        self.assertEqual(result["candles"][-2]["source"], "native")
        current = result["candles"][-1]
        self.assertFalse(current["closed"])
        self.assertEqual(current["close"], result["price"])
        self.assertEqual(current["low"], 160.218)  # excludes future native low
        self.assertEqual(result["candles"][-1]["t"], 1795928515)

    def test_boundary_and_overlap(self):
        self.quote(1795928064.643, 160.215)
        self.quote(1795928064.999, 160.219)
        self.quote(1795928065.000, 160.210)
        response = self.api.get("/api/ticks/" + ASSET + "?limit=2")
        self.assertEqual(response.status_code, 200)
        first, last = response.json()["candles"]
        self.assertEqual(first["tick_count"], 3)
        self.assertTrue(first["closed"])
        self.assertEqual(first["close"], 160.219)
        self.assertEqual(last["t"], 1795928065)
        self.assertEqual(last["open"], 160.210)
        self.assertFalse(last["closed"])

    def test_live_changes_and_gaps(self):
        self.quote(1795928525.127, 160.22)
        path = "/api/ticks/" + ASSET + "?limit=3"
        result = self.api.get(path).json()
        self.assertEqual(result["missing_intervals"], [1795928520])
        self.quote(1795928525.627, 160.21)
        updated = self.api.get(path).json()
        self.assertEqual(updated["candles"][-1]["open"], 160.22)
        self.assertEqual(updated["candles"][-1]["close"], 160.21)
        self.assertEqual(len(self.broker.calls), 1)

    def test_legacy_and_period(self):
        self.quote(1795928525.127, 160.22)
        path = "/api/ticks/" + ASSET
        self.assertEqual(self.api.get(path+"?include_candles=false").json(),
                         self.broker.latest[ASSET])
        self.assertFalse(self.broker.calls)
        for period in [5, 15, 60]:
            result = self.api.get(path+"?limit=1&period="+str(period)).json()
            self.assertEqual(result["candles"][0]["t"], 1795928525 // period * period)

    def test_no_live_tick(self):
        self.assertEqual(self.api.get("/api/ticks/"+ASSET+"?wait_timeout=0").status_code, 404)

    def test_continuous(self):
        cache = self.broker.market_history
        cache.ingest(dict(asset=ASSET, period=5, history=[[100.125, 2], [101, 3]]))
        for t, p in [(101, 3), (103, 4), (102, 1), (104, 2), (105.125, 6)]:
            self.quote(t, p)
        data = self.api.get(PATH).json()
        self.assertEqual(len(data["ticks"]), 6)
        self.assertEqual(data["as_of"], 105.125)
        self.assertEqual(data["candles"], self.api.get("/api/ticks/"+ASSET+"?limit=2").json()["candles"])
        self.assertEqual(data["candles"][0]["low"], 1)
        self.assertFalse(self.broker.calls)
        self.assertEqual(len(self.api.get(PATH+"?before=105").json()["candles"]), 1)

    def test_backfill(self):
        cache = self.broker.market_history
        cache.ingest(dict(asset=ASSET, period=5, history=[[100, 2]]))
        self.quote(110, 6)
        async def repair(asset, timeframe, wait_timeout):
            self.broker.calls.append(asset)
            cache.ingest(dict(asset=asset, period=timeframe, history=[[t, 2] for t in range(100,110)]))
        self.broker.subscribe_ticks = repair
        data = self.api.get(PATH).json()
        self.assertTrue(data["repair_received"])
        self.assertEqual(data["tick_gaps"], [])
        self.assertEqual(data["candle_gaps"], [])
        self.assertEqual(len(data["ticks"]), 11)
        self.assertEqual(len(data["candles"]), 3)
        self.assertEqual(self.broker.calls, [ASSET])

    def test_unavailable(self):
        cache = self.broker.market_history
        cache.ingest(dict(asset=ASSET, period=5, history=[[100, 2]]))
        self.quote(110, 6)
        async def offline(*args, **kwargs):
            self.broker.calls.append(1)
            raise asyncio.TimeoutError
        self.broker.subscribe_ticks = offline
        self.assertEqual(self.api.get("/api/ticks/"+ASSET+"?limit=3").json()["missing_intervals"], [105])
        data = self.api.get(PATH).json()
        self.assertEqual(data["tick_gaps"], [[100,110]])
        self.assertEqual(data["candle_gaps"], [[105,110]])
        self.assertEqual(len(self.broker.calls), 1)

    def test_inactivity(self):
        cache = self.broker.market_history
        cache.ingest(DATA)
        cache.snapshot_time[ASSET,5] -= 15
        self.assertTrue(self.api.get(PATH+"?before=1795928510").json()["stale"])
        self.assertFalse(self.broker.calls)
        self.assertFalse(self.api.get(PATH).json()["stale"])
        self.assertEqual(len(self.broker.calls), 1)

    def test_overlapping_native_and_live(self):
        cache = self.broker.market_history
        cache.ingest(dict(asset=ASSET, period=5, history=[[100.1, 2], [102, 3]],
                          candles=[[100, 2, 4, 5, 1]]))
        self.quote(103.5, 3)
        self.quote(105, 6)
        data = self.api.get(PATH).json()
        self.assertEqual(data["candles"][0], dict(t=100, open=2, close=4, high=5, low=1))
        self.assertEqual(data["candles"][1]["close"], 6)
