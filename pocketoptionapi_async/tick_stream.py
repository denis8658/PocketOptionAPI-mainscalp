"""Read-only WebSocket fan-out of raw PocketOption updateStream events."""
import asyncio
from collections import deque
import re
import time
from .ticks import extract_ticks
from fastapi import FastAPI, WebSocket, WebSocketDisconnect

ASSET_PATTERN = re.compile(r"^[A-Za-z0-9_#-]{1,40}$")
MAX_CONNECTIONS = 8
QUEUE_LIMIT = 256
SEEN_LIMIT = 4096

def register_tick_stream(app: FastAPI, get_client):
    """Add a read-only route; use the existing logged-in client, not a new broker session."""
    active = {"asset": None, "count": 0, "subscribed_client": None}
    lock = asyncio.Lock()

    @app.get("/api/stream/info", tags=["Market Data"])
    async def stream_info():
        return {"transport": "websocket", "path": "/ws/market/{asset}",
                "source": "updateStream", "raw_timestamps": True,
                "read_only": True, "max_connections": MAX_CONNECTIONS,
                "one_asset_per_upstream": True}

    @app.websocket("/ws/market/{asset}")
    async def tick_stream(ws: WebSocket, asset: str):
        await ws.accept()
        client = None
        callback = None
        receive_task = None
        queue_task = None
        reserved = False
        queue = asyncio.Queue(maxsize=QUEUE_LIMIT)
        keys = set()
        order = deque()
        overflow = asyncio.Event()
        seq = 0

        async def error(message, code=1013):
            try:
                await asyncio.wait_for(ws.send_json({"type": "error", "asset": asset, "message": message}), 2)
                await ws.close(code=code)
            except Exception:
                pass

        try:
            if not ASSET_PATTERN.fullmatch(asset):
                await error("Ativo inválido.", 1008)
                return
            async with lock:
                if active["count"] >= MAX_CONNECTIONS:
                    await error("Limite de conexões de streaming atingido.")
                    return
                if active["count"] and active["asset"] != asset:
                    await error("Já existe uma assinatura de outro ativo neste relay. Pause-a antes de trocar.", 1008)
                    return
                active["asset"] = asset
                active["count"] += 1
                reserved = True
                try:
                    client = await asyncio.wait_for(get_client(), timeout=20)
                except Exception:
                    await error("Cliente Pocket Option indisponível. Confira a sessão da API.")
                    return
                if not getattr(client, "is_authenticated", False):
                    await error("Sessão Pocket Option não autenticada.")
                    return

                def on_stream(payload):
                    nonlocal seq
                    if overflow.is_set():
                        return
                    ticks = []
                    for tick in extract_ticks(payload, asset):
                        key = (tick["t"], tick["p"])
                        if key in keys:
                            continue
                        keys.add(key)
                        order.append(key)
                        if len(order) > SEEN_LIMIT:
                            keys.discard(order.popleft())
                        ticks.append(tick)
                    if not ticks:
                        return
                    seq += 1
                    item = {"type": "ticks", "asset": asset, "source": "pocketoption_updateStream",
                            "seq": seq, "received_at": time.time(), "ticks": ticks}
                    try:
                        queue.put_nowait(item)
                    except asyncio.QueueFull:
                        # A slow client must know it lost continuity, not silently drop quotes.
                        overflow.set()
                callback = on_stream
                client.add_event_callback("stream_update", callback)
                if active["subscribed_client"] is not client:
                    try:
                        # The existing method sends changeSymbol. The returned cache is ignored.
                        await asyncio.wait_for(client.subscribe_ticks(asset, wait_timeout=0), 8)
                        active["subscribed_client"] = client
                    except Exception:
                        await error("Não foi possível assinar o ativo no WebSocket da Pocket Option.")
                        return
            await asyncio.wait_for(ws.send_json({"type": "ready", "asset": asset,
                "source": "pocketoption_updateStream", "raw_timestamps": True,
                "message": "Assinatura solicitada; aguardando o próximo tick real."}), 5)
            receive_task = asyncio.create_task(ws.receive())
            queue_task = asyncio.create_task(queue.get())
            while True:
                done, _ = await asyncio.wait({receive_task, queue_task}, timeout=5,
                                              return_when=asyncio.FIRST_COMPLETED)
                if receive_task in done:
                    event = receive_task.result()
                    if event.get("type") == "websocket.disconnect":
                        return
                    receive_task = asyncio.create_task(ws.receive())
                if overflow.is_set():
                    await error("Fila excedida; continuidade perdida. Reconecte.")
                    return
                if not getattr(client, "is_authenticated", False):
                    await error("WebSocket de origem desconectado; reconecte.")
                    return
                if queue_task in done:
                    item = queue_task.result()
                    await asyncio.wait_for(ws.send_json(item), 5)
                    queue_task = asyncio.create_task(queue.get())
                elif not done:
                    await asyncio.wait_for(ws.send_json({"type": "heartbeat", "asset": asset,
                                                        "server_time": time.time()}), 5)
        except (WebSocketDisconnect, asyncio.CancelledError):
            pass
        except Exception:
            await error("Fluxo interrompido; reconecte.")
        finally:
            tasks = [t for t in (receive_task, queue_task) if t is not None]
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            if client is not None and callback is not None:
                client.remove_event_callback("stream_update", callback)
            if reserved:
                async with lock:
                    active["count"] -= 1
                    if not active["count"]:
                        active["asset"] = None
                        active["subscribed_client"] = None
