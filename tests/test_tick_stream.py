import unittest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pocketoptionapi_async.tick_stream import register_tick_stream, extract_ticks

class FakeClient:
    is_authenticated = True
    def __init__(self):
        self.callbacks = []
        self.calls = []
    def add_event_callback(self, event, callback):
        assert event == "stream_update"
        self.callbacks.append(callback)
    def remove_event_callback(self, event, callback):
        self.callbacks.remove(callback)
    async def subscribe_ticks(self, asset, wait_timeout):
        self.calls.append((asset, wait_timeout))
        for cb in list(self.callbacks):
            cb([[asset, 1797400000.125, 160.101],
                [asset, 1797400000.625, 160.101],
                [asset, 1797400000.625, 160.101],
                ["EURUSD_otc", 1797400000.5, 1.103]])
            cb({"asset": asset, "period": 5, "candles": [{"time": 1797400000, "close": 160.202}]})
            cb([[asset, 1797400001125, 160.102]])
        return {"asset": asset, "timestamp": 1797399000, "price": 123.0}

class TestRelay(unittest.TestCase):
    def test_extract(self):
        self.assertEqual(extract_ticks([["USDJPY_otc", 1797400000125, 160.1]], "USDJPY_otc")[0]["t"],1797400000.125)
        self.assertEqual(extract_ticks({"asset":"USDJPY_otc","price":160.1}, "USDJPY_otc"),[])
        self.assertEqual(extract_ticks({"asset":"USDJPY_otc","close":160.1,"timestamp":1797400000}, "USDJPY_otc"),[])
        self.assertEqual(extract_ticks([["USDJPY_otc",float("nan"),160.1]],"USDJPY_otc"),[])
    def test_stream(self):
        app=FastAPI()
        fake=FakeClient()
        async def get_client():return fake
        register_tick_stream(app,get_client)
        with TestClient(app) as http:
            self.assertTrue(http.get("/api/stream/info").json()["raw_timestamps"])
            with http.websocket_connect("/ws/market/USDJPY_otc") as ws:
                self.assertEqual(ws.receive_json()["type"],"ready")
                a=ws.receive_json();b=ws.receive_json()
                self.assertEqual([x["t"] for x in a["ticks"]],[1797400000.125,1797400000.625])
                self.assertEqual(a["seq"],1)
                self.assertEqual(b["seq"],2)
                self.assertEqual(b["ticks"][0]["t"],1797400001.125)
                self.assertEqual(fake.calls,[("USDJPY_otc",0)])
        self.assertEqual(fake.callbacks,[])

class TestCache(unittest.IsolatedAsyncioTestCase):
    async def test_history_and_late_quotes(self):
        from pocketoptionapi_async.client import AsyncPocketOptionClient
        from unittest.mock import AsyncMock

        client = object.__new__(AsyncPocketOptionClient)
        client.enable_logging = False
        client._tick_cache = {}
        client._emit_event = AsyncMock()
        asset = "USDJPY_otc"
        history = {"asset": asset, "period": 5, "history": [[1795928064.127, 160.215]]}
        await client._on_history_update(history)
        client._emit_event.assert_awaited_once_with("history_update", history)
        self.assertIsNone(client.get_latest_tick(asset))
        await client._on_stream_update([[asset, 1795928064.643, 160.214]])
        await client._on_stream_update([[asset, 1795928064.127, 160.215]])
        await client._on_history_update(history)
        await client._on_stream_update({"asset": asset, "price": 99})
        tick = client.get_latest_tick(asset)
        self.assertEqual(tick["timestamp"], 1795928064.643)
        self.assertEqual(tick["price"], 160.214)
