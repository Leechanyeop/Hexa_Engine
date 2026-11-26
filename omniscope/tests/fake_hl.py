"""테스트용 가짜 Hyperliquid 서버 (REST /info + WS). 실제 응답 모양을 흉내낸다."""
from __future__ import annotations

import asyncio
import json
import time

import websockets
from aiohttp import web

HOUR_MS = 3600_000


class FakeHL:
    def __init__(self, coins=("BTC", "ETH", "SOL"), delisted=("OLD",), listing_ms=None, now_ms=None):
        self.coins = list(coins)
        self.delisted = list(delisted)
        self.listing_ms = listing_ms or {}
        self.now_ms = now_ms
        self.conns: set = set()
        self.subs: dict = {}
        self.requests: list[dict] = []
        self.fail_asset_ctx = 0
        self.tid = 1000
        self._runner = None
        self._ws_server = None
        self._pump_task = None
        self.rest_url = self.ws_url = ""

    # ---- REST ----
    def meta(self):
        uni = [{"name": c, "szDecimals": 3, "maxLeverage": 20} for c in self.coins]
        uni += [{"name": c, "szDecimals": 1, "maxLeverage": 3, "isDelisted": True} for c in self.delisted]
        return {"universe": uni, "marginTables": []}

    async def info(self, request):
        body = await request.json()
        self.requests.append(body)
        t = body.get("type")
        if t == "meta":
            return web.json_response(self.meta())
        if t == "metaAndAssetCtxs":
            if self.fail_asset_ctx > 0:
                self.fail_asset_ctx -= 1
                return web.Response(status=500, text="boom")
            ctxs = [{"funding": "0.0000125", "openInterest": "1234.5", "markPx": "100.1", "oraclePx": "100.0",
                     "midPx": "100.05", "premium": "0.0003", "dayNtlVlm": "999999.9", "impactPxs": ["100.0", "100.2"],
                     "prevDayPx": "98.0", "dayBaseVlm": "10000"} for _ in self.meta()["universe"]]
            return web.json_response([self.meta(), ctxs])
        if t == "fundingHistory":
            coin = body["coin"]
            start = int(body["startTime"])
            end = int(body.get("endTime") or self.now_ms or int(time.time() * 1000))
            listing = self.listing_ms.get(coin, 0)
            first = max(start, listing)
            first = -(-first // HOUR_MS) * HOUR_MS
            rows = []
            t0 = first
            while t0 <= end and len(rows) < 500:
                rows.append({"coin": coin, "fundingRate": "0.0000125", "premium": "-0.0001", "time": t0})
                t0 += HOUR_MS
            return web.json_response(rows)
        return web.json_response({"error": "unknown"}, status=400)

    # ---- WS ----
    async def ws_handler(self, ws):
        self.conns.add(ws)
        self.subs[ws] = set()
        try:
            async for msg in ws:
                obj = json.loads(msg)
                if obj.get("method") == "ping":
                    await ws.send('{"channel":"pong"}')
                elif obj.get("method") == "subscribe":
                    s = obj["subscription"]
                    self.subs[ws].add((s["type"], s["coin"]))
                    await ws.send(json.dumps({"channel": "subscriptionResponse", "data": obj}))
        except websockets.ConnectionClosed:
            pass
        finally:
            self.conns.discard(ws)
            self.subs.pop(ws, None)

    async def pump(self):
        while True:
            now = int(time.time() * 1000)
            for ws in list(self.conns):
                for typ, coin in list(self.subs.get(ws, ())):
                    try:
                        if typ == "trades":
                            self.tid += 1
                            d = [{"coin": coin, "side": "B", "px": "100.5", "sz": "0.25", "hash": "0xabc",
                                  "time": now, "tid": self.tid, "users": ["0xbuyer", "0xseller"]}]
                            await ws.send(json.dumps({"channel": "trades", "data": d}))
                        else:
                            lv = [[{"px": f"{100 - i * 0.1:.1f}", "sz": "1.0", "n": 1} for i in range(20)],
                                  [{"px": f"{100.1 + i * 0.1:.1f}", "sz": "1.0", "n": 1} for i in range(20)]]
                            await ws.send(json.dumps({"channel": "l2Book", "data": {"coin": coin, "time": now, "levels": lv}}))
                    except websockets.ConnectionClosed:
                        pass
            await asyncio.sleep(0.2)

    async def drop_all(self):
        for ws in list(self.conns):
            await ws.close()

    async def start(self):
        app = web.Application()
        app.router.add_post("/info", self.info)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.rest_url = f"http://127.0.0.1:{port}/info"
        self._ws_server = await websockets.serve(self.ws_handler, "127.0.0.1", 0)
        wport = list(self._ws_server.sockets)[0].getsockname()[1]
        self.ws_url = f"ws://127.0.0.1:{wport}"
        self._pump_task = asyncio.create_task(self.pump())

    async def stop(self):
        if self._pump_task:
            self._pump_task.cancel()
        if self._ws_server:
            self._ws_server.close()
            await self._ws_server.wait_closed()
        if self._runner:
            await self._runner.cleanup()
