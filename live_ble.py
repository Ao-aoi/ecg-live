"""複数台の kokolog にPCから直接つなぐ Bluetooth 部分(bleak)。

- 受信(通知の購読)だけ行い、本体には何も書き込まない(0041には触れない)。
- 1台の本体につなげるのは1つのプログラムだけ。つなぎ方を間違えると本体が見えなくなる(電源を入れ直す)。
- つなぐ操作は1台ずつ順番に行う(Windows は同時に接続を始めると失敗しやすい)。
- 終了するときは必ず切断してから終わる(強制終了すると本体が広告を止める)。
"""
from __future__ import annotations

import asyncio
import threading
import time
from typing import Callable, Dict, List, Optional

from live_core import DeviceProcessor, ECG_CHAR, load_viewer

NAME_KEY = "kokolog"
CONNECT_TIMEOUT = 20.0
STALE_SEC = 3.0          # この秒数データが来なければ「受信なし」


class Link:
    """1台ぶんの接続状態と解析。"""

    def __init__(self, name: str, address: str, proc: DeviceProcessor):
        self.name, self.address, self.proc = name, address, proc
        self.status = "待機"          # 待機 / 接続中 / 受信中 / 切断 / 失敗
        self.detail = ""
        self.last_rx = 0.0
        self.retries = 0
        self.want = False
        self.task: Optional[asyncio.Task] = None
        self.rssi: Optional[int] = None

    def live_status(self) -> str:
        if self.status == "受信中" and time.time() - self.last_rx > STALE_SEC:
            return "受信なし"
        return self.status


class BleHub:
    """バックグラウンドの asyncio ループで複数台を同時に扱う。"""

    def __init__(self, record_dir=None, params: Optional[dict] = None):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        self.links: Dict[str, Link] = {}
        self.record_dir = record_dir
        self.params = params or {}
        self.viewer = None
        self._connect_lock: Optional[asyncio.Lock] = None
        self.scan_results: List[dict] = []
        self.scanning = False
        self.scan_error = ""
        self.stopping = False

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self._connect_lock = asyncio.Lock()
        self.loop.run_forever()

    def submit(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    # ---- 探す ----
    def scan(self, seconds: float = 8.0):
        if self.scanning:
            return
        self.scanning = True
        self.scan_error = ""
        self.submit(self._scan(seconds))

    async def _scan(self, seconds):
        try:
            from bleak import BleakScanner
            found = await BleakScanner.discover(timeout=seconds, return_adv=True)
            res = []
            for dev, adv in found.values():
                name = dev.name or adv.local_name or ""
                if NAME_KEY in name.lower():
                    res.append({"name": name, "address": dev.address, "rssi": adv.rssi})
            res.sort(key=lambda r: r["name"])
            self.scan_results = res
        except Exception as e:
            self.scan_error = f"{type(e).__name__}: {e}"
        finally:
            self.scanning = False

    # ---- つなぐ ----
    def add(self, name: str, address: str, rssi=None) -> Link:
        if address in self.links:
            return self.links[address]
        if self.viewer is None:
            self.viewer = load_viewer()
        raw = None
        if self.record_dir:
            try:
                self.record_dir.mkdir(parents=True, exist_ok=True)
                fn = self.record_dir / f"{name}_{time.strftime('%Y%m%d_%H%M%S')}.raw"
                raw = open(fn, "ab")
            except Exception:
                raw = None
        proc = DeviceProcessor(viewer=self.viewer, record_raw=raw, **self.params)
        link = Link(name, address, proc)
        link.rssi = rssi
        self.links[address] = link
        return link

    def start(self, address: str):
        link = self.links[address]
        if link.task and not link.task.done():
            return
        link.want = True
        link.task = asyncio.run_coroutine_threadsafe(self._session(link), self.loop)

    def stop(self, address: str):
        link = self.links.get(address)
        if link:
            link.want = False

    async def _session(self, link: Link):
        from bleak import BleakClient
        backoff = 2.0
        while link.want and not self.stopping:
            client = None
            try:
                link.status, link.detail = "接続中", ""
                async with self._connect_lock:         # 1台ずつ順番に接続する
                    if not link.want:
                        break
                    client = BleakClient(link.address, timeout=CONNECT_TIMEOUT)
                    await client.connect()
                    await client.start_notify(ECG_CHAR, lambda _c, data, l=link: self._on_ecg(l, data))
                link.status, link.retries, backoff = "受信中", 0, 2.0
                link.last_rx = time.time()
                while link.want and not self.stopping and client.is_connected:
                    await asyncio.sleep(0.5)
                if link.want and not client.is_connected:
                    link.status, link.detail = "切断", "本体との接続が切れました"
            except asyncio.CancelledError:
                raise
            except Exception as e:
                link.status = "失敗"
                link.detail = f"{type(e).__name__}: {e}"[:120]
                link.retries += 1
            finally:
                if client is not None:
                    try:
                        if client.is_connected:
                            try:
                                await client.stop_notify(ECG_CHAR)
                            except Exception:
                                pass
                        await client.disconnect()       # 必ず切断してから終わる
                    except Exception:
                        pass
            if link.want and not self.stopping:
                await asyncio.sleep(backoff)
                backoff = min(backoff * 1.5, 15.0)
        if not self.stopping:
            link.status = "待機"

    def _on_ecg(self, link: Link, data):
        link.last_rx = time.time()
        link.proc.add_packet(bytes(data))

    # ---- 終了 ----
    def shutdown(self, timeout: float = 8.0):
        """全台を切断してから止める。"""
        self.stopping = True
        for l in self.links.values():
            l.want = False
        t0 = time.time()
        while time.time() - t0 < timeout and any(
                l.task and not l.task.done() for l in self.links.values()):
            time.sleep(0.1)
        for l in self.links.values():
            f = l.proc.record_raw
            if f:
                try:
                    f.close()
                except Exception:
                    pass
        self.loop.call_soon_threadsafe(self.loop.stop)
