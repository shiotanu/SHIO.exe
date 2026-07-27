"""
Nostr観測モジュール - SHIO.exe v1.3
指定pubkeyのkind:1イベントを指定リレー経由で監視する
"""
import asyncio
import json
import threading
from queue import Queue, Empty

try:
    import websockets
except ImportError:
    websockets = None

DEFAULT_RELAY = "wss://yabu.me"


class NostrObserver:
    def __init__(self, pubkey_hex: str, relay_url: str = None, since: int = None):
        if websockets is None:
            raise RuntimeError(
                "websocketsライブラリが必要です。\n"
                "  pip install websockets を実行してください。"
            )
        self.pubkey = pubkey_hex
        self.relay_url = relay_url or DEFAULT_RELAY
        self.since = since
        self.queue: Queue = Queue()
        self._running = False
        self._thread: threading.Thread | None = None
        self._seen_ids: set[str] = set()

    def start(self):
        self._running = True
        self._thread = threading.Thread(target=self._run_async, daemon=True)
        self._thread.start()

    def stop(self):
        self._running = False

    def get_event(self, timeout: float = None) -> dict | None:
        try:
            return self.queue.get(timeout=timeout)
        except Empty:
            return None

    def _run_async(self):
        asyncio.run(self._connect_loop())

    async def _connect_loop(self):
        while self._running:
            try:
                await self._connect()
            except asyncio.CancelledError:
                break
            except Exception:
                if self._running:
                    await asyncio.sleep(5)

    async def _connect(self):
        async with websockets.connect(self.relay_url, ping_interval=30) as ws:
            sub_id = f"shio_{self.pubkey[:8]}"
            filters = {
                "kinds": [1],
                "authors": [self.pubkey],
            }
            if self.since is not None:
                filters["since"] = self.since
            await ws.send(json.dumps(["REQ", sub_id, filters]))

            while self._running:
                try:
                    msg = await asyncio.wait_for(ws.recv(), timeout=10)
                    data = json.loads(msg)
                    if data[0] == "EVENT" and data[1] == sub_id:
                        self._push_event(data[2])
                except asyncio.TimeoutError:
                    continue

    def _push_event(self, event: dict):
        eid = event.get("id")
        if not eid or eid in self._seen_ids:
            return
        self._seen_ids.add(eid)

        if event.get("kind") != 1:
            return

        tags = event.get("tags", [])
        for tag in tags:
            if len(tag) >= 2 and tag[0] == "e":
                return

        self.queue.put(event)
