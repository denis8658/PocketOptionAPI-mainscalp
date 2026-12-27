"""Read-only WebSocket fan-out of raw PocketOption updateStream events."""
import asyncio
from collections import deque
import re
import time
from .ticks import extract_ticks
from .constants import ASSETS
from fastapi import Depends, HTTPException, Query
from typing import Optional
from fastapi import FastAPI, WebSocket, WebSocketDisconnect

ASSET_PATTERN = re.compile(r"^[A-Za-z0-9_#-]{1,40}$")
MAX_CONNECTIONS = 8
QUEUE_LIMIT = 256
SEEN_LIMIT = 4096

def register_tick_stream(app: FastAPI, get_client):
    """Add a read-only route; use the existing logged-in client, not a new broker session."""
    active = {"asset": None, "count": 0, "subscribed_client": None}
    lock = asyncio.Lock()

    @app.get("/api/ticks/{asset}", tags=["Market Data"])
    async def get_tick(asset: str, wait_timeout: float = Query(3.0, ge=0, le=10),
                       period: int = Query(5, ge=1, le=86400),
                       limit: int = Query(100, ge=1, le=2000),
                       include_candles: bool = True, refresh: bool = False,
                       client=Depends(get_client)):
        """Último tick e velas do mesmo ativo até o timestamp do tick.
        limit conta intervalos, incluindo a vela em formação. Horários Unix em segundos.
        """
        if asset not in ASSETS:
            raise HTTPException(400, "Ativo inválido.")
        cache = client.market_history
        key = asset, period
        def needs_history():
            return include_candles and (refresh or key not in cache.entries)

        def repair_needed():
            return (include_candles and not (active["count"] and active["asset"] != asset)
                    and cache.needs_repair(key))

        if needs_history() or not client.get_latest_tick(asset) or repair_needed():
            async with lock:
                if needs_history() or not client.get_latest_tick(asset):
                    if active["count"] and active["asset"] != asset:
                        raise HTTPException(409, "Outro ativo está em streaming.")
                    try:
                        if needs_history():
                            await cache.request(client, key)
                        else:
                            await asyncio.wait_for(client.subscribe_ticks(
                                asset, timeframe=period, wait_timeout=0), 8)
                    except asyncio.TimeoutError:
                        raise HTTPException(504, "Tempo esgotado ao solicitar dados.") from None
                    except Exception:
                        raise HTTPException(503, "Falha ao assinar o ativo.") from None
                elif repair_needed():
                    await cache.repair(client, key)
        deadline = time.monotonic() + wait_timeout
        while True:
            tick = client.get_latest_tick(asset)
            if tick:
                return cache.synchronized(tick, period, limit) if include_candles else tick
            if time.monotonic() >= deadline:
                raise HTTPException(404, "Nenhum tick recebido no prazo.")
            await asyncio.sleep(0.05)

    @app.get("/api/history/{asset}", tags=["Market Data"])
    async def market_history(asset: str, period: int = Query(5, ge=1, le=86400),
                             limit: int = Query(2000, ge=1, le=10000),
                             before: Optional[float] = Query(None, gt=0, allow_inf_nan=False),
                             refresh: bool = False):
        """Ticks e velas com atualizações ao vivo em ordem crescente. Limite por série.
        before filtra o cache por timestamp Unix em segundos (exclusivo).
        refresh solicita novo lote à corretora. O cache é por sessão e período.
        """
        if not ASSET_PATTERN.fullmatch(asset) or asset not in ASSETS:
            raise HTTPException(422, "Ativo inválido.")
        key = asset, period
        try:
            client = await asyncio.wait_for(get_client(), 20)
        except Exception:
            raise HTTPException(503, "Cliente indisponível.") from None
        if not client.is_authenticated:
            raise HTTPException(503, "Sessão indisponível.")
        cache = client.market_history
        def cached():
            return (not refresh and key in cache.entries and
                    (before is not None or (active["count"] and active["asset"] != asset)
                     or not cache.needs_repair(key)))
        if cached():
            return cache.read(key, limit, before)
        async with lock:
            if cached():
                return cache.read(key, limit, before)
            if not refresh and key in cache.entries:
                ok = await cache.repair(client, key)
                result = cache.read(key, limit, before)
                if result is not None:
                    result["repair_received"] = ok
                    return result
            if active["count"] and active["asset"] != asset:
                raise HTTPException(409, "Outro ativo está em streaming. Use o cache ou pause o fluxo.")
            try:
                await cache.request(client, key)
            except asyncio.TimeoutError:
                raise HTTPException(504, "Histórico não recebido em 10 segundos.") from None
            except Exception:
                raise HTTPException(502, "Falha na solicitação do histórico.") from None
            result = cache.read(key, limit, before)
            if result is None:
                raise HTTPException(502, "Lote indisponível.")
            return result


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
