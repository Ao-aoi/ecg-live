"""kokolog リアルタイム モニタ(複数台同時)。

PC の Bluetooth から kokolog に直接つなぎ、台ごとに心拍(HR)と RiR を逐次表示する。
iPhone は使わない。1つの exe で動く(Python 不要)。

  開発中:  python live_app.py            実機につなぐ
           python live_app.py --demo 14  合成データ14台で画面と処理を確認(Bluetooth不要)
"""
from __future__ import annotations

import math
import multiprocessing
import os
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import numpy as np

import live_core as core

APP_NAME = "kokolog_live"
REFRESH_MS = 1000
COLORS = {"受信中": "#2e7d32", "接続中": "#f9a825", "受信なし": "#ef6c00",
          "切断": "#c62828", "失敗": "#c62828", "待機": "#757575"}


def data_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    p = Path(base) / APP_NAME / "data"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _dpi_aware():
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass


# ----------------------------------------------------------------------------
# デモ: 合成の心電パケットを実時間で流す(Bluetooth なしで画面と解析を確認する用)
# ----------------------------------------------------------------------------
class DemoFeeder(threading.Thread):
    def __init__(self, link, bpm, seed, speed):
        super().__init__(daemon=True)
        self.link, self.bpm, self.seed, self.speed = link, bpm, seed, speed
        self.stop_flag = False

    def run(self):
        x, _ = core.synth_ecg(1800, bpm=self.bpm, hrv=0.06, seed=self.seed)
        clock = 36000.0 + self.seed
        link = self.link
        link.status = "受信中"
        i = 0
        t0 = time.time()
        while not self.stop_flag and i + 50 <= len(x):
            link.proc.add_packet(core.encode_packet(clock + i / core.FS, x[i:i + 50]))
            link.last_rx = time.time()
            i += 50
            wait = t0 + (i / core.FS) / self.speed - time.time()
            if wait > 0:
                time.sleep(wait)


# ----------------------------------------------------------------------------
class App:
    def __init__(self, root: tk.Tk, demo: int = 0, speed: float = 1.0):
        import matplotlib
        matplotlib.use("TkAgg")
        self.root = root
        root.title("kokolog リアルタイム モニタ")
        root.geometry("1400x850")
        self.hub = None
        self.demo_n, self.demo_speed = demo, speed
        self.feeders = []
        self.order = []          # 表示順(address)
        self._layout_n = -1
        self.detail = None

        self._build_ui()
        from live_ble import BleHub
        self.hub = BleHub(record_dir=data_dir())
        root.protocol("WM_DELETE_WINDOW", self.quit)
        if demo:
            self._start_demo()
        root.after(REFRESH_MS, self._tick)

    # ---- 画面 ----
    def _build_ui(self):
        from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
        from matplotlib.figure import Figure
        top = ttk.Frame(self.root)
        top.pack(side="top", fill="x", padx=6, pady=4)
        ttk.Button(top, text="探す", command=self.scan).pack(side="left")
        ttk.Button(top, text="選んだ台につなぐ", command=self.connect_selected).pack(side="left", padx=4)
        ttk.Button(top, text="見つかった全台につなぐ", command=self.connect_all).pack(side="left")
        ttk.Button(top, text="選んだ台を切る", command=self.disconnect_selected).pack(side="left", padx=4)
        ttk.Button(top, text="全て切る", command=self.disconnect_all).pack(side="left")
        ttk.Button(top, text="解析結果をCSV保存…", command=self.save_csv).pack(side="left", padx=12)
        self.status = ttk.Label(top, text="")
        self.status.pack(side="right")

        body = ttk.Frame(self.root)
        body.pack(fill="both", expand=True)
        left = ttk.Frame(body)
        left.pack(side="left", fill="y", padx=(6, 0))
        ttk.Label(left, text="見つかった本体").pack(anchor="w")
        self.lb = tk.Listbox(left, selectmode="extended", width=26, exportselection=False)
        self.lb.pack(fill="y", expand=True)
        self.fig = Figure(figsize=(10, 7), dpi=100)
        self.canvas = FigureCanvasTkAgg(self.fig, master=body)
        self.canvas.get_tk_widget().pack(side="left", fill="both", expand=True)
        self.canvas.mpl_connect("button_press_event", self._on_click)
        self.canvas.get_tk_widget().bind("<Configure>", lambda e: setattr(self, "_layout_n", -1))
        self.tiles = {}   # address -> (ax_hr, ax_rir, line_hr, line_rir, text)
        self._scan_items = []

    # ---- 操作 ----
    def scan(self):
        if self.demo_n:
            return
        self.status.config(text="探しています…(約8秒)")
        self.hub.scan(8.0)

    def _refresh_list(self):
        res = self.hub.scan_results
        if res != self._scan_items:
            self._scan_items = list(res)
            self.lb.delete(0, "end")
            for r in res:
                self.lb.insert("end", f"{r['name']}  ({r['rssi']} dBm)")
            self.lb.selection_set(0, "end")

    def _connect(self, items):
        for r in items:
            link = self.hub.add(r["name"], r["address"], r.get("rssi"))
            if link.address not in self.order:
                self.order.append(link.address)
            self.hub.start(r["address"])

    def connect_selected(self):
        sel = [self._scan_items[i] for i in self.lb.curselection()]
        if not sel:
            messagebox.showinfo("つなぐ", "先に「探す」で本体を見つけ、つなぐ台を選んでください。")
            return
        self._connect(sel)

    def connect_all(self):
        self._connect(self._scan_items)

    def disconnect_selected(self):
        for i in self.lb.curselection():
            self.hub.stop(self._scan_items[i]["address"])

    def disconnect_all(self):
        for a in list(self.hub.links):
            self.hub.stop(a)

    def _start_demo(self):
        for k in range(self.demo_n):
            name = f"demo{k + 1:02d}"
            link = self.hub.add(name, f"demo-{k}")
            self.order.append(link.address)
            f = DemoFeeder(link, bpm=62 + (k * 7) % 40, seed=k, speed=self.demo_speed)
            f.start()
            self.feeders.append(f)

    def save_csv(self):
        if not self.hub.links:
            return
        d = filedialog.askdirectory(title="保存先のフォルダ")
        if not d:
            return
        n = 0
        for l in self.hub.links.values():
            p = l.proc
            with p.lock:
                rows = list(zip(p.t, p.rri, p.hr, p.rir, p.sumrir, p.la))
            if not rows:
                continue
            with open(Path(d) / f"{l.name}_{time.strftime('%Y%m%d_%H%M%S')}.csv", "w",
                      encoding="utf-8-sig") as f:
                f.write("経過秒,RRI_ms,HR_bpm,RiR,sumrir,La\n")
                for r in rows:
                    f.write(",".join("" if (isinstance(v, float) and math.isnan(v)) else f"{v:.4f}"
                                     for v in r) + "\n")
            n += 1
        messagebox.showinfo("保存", f"{n}台ぶんを保存しました。\n{d}")

    # ---- 描画 ----
    def _layout(self):
        n = len(self.order)
        self.fig.clf()
        self.tiles.clear()
        if n == 0:
            self.canvas.draw_idle()
            self._layout_n = 0
            return
        cols = max(1, min(n, math.ceil(math.sqrt(n * 1.5))))
        rows = math.ceil(n / cols)
        outer = self.fig.add_gridspec(rows, cols, hspace=0.55, wspace=0.28,
                                      left=0.04, right=0.99, top=0.96, bottom=0.05)
        for k, addr in enumerate(self.order):
            r, c = divmod(k, cols)
            inner = outer[r, c].subgridspec(2, 1, hspace=0.12)
            ax1 = self.fig.add_subplot(inner[0])
            ax2 = self.fig.add_subplot(inner[1], sharex=ax1)
            l1, = ax1.plot([], [], color="#d32f2f", lw=0.9)
            l2, = ax2.plot([], [], color="#1565c0", lw=0.9)
            ax1.set_ylim(40, 200)
            ax2.set_ylim(0, 1)
            ax1.tick_params(labelsize=6, labelbottom=False)
            ax2.tick_params(labelsize=6)
            ax1.grid(alpha=.3); ax2.grid(alpha=.3)
            title = ax1.set_title("", fontsize=8, loc="left", pad=2)
            self.tiles[addr] = (ax1, ax2, l1, l2, title)
        self._layout_n = n
        self.canvas.draw_idle()

    def _update_tiles(self):
        for addr in self.order:
            link = self.hub.links[addr]
            ax1, ax2, l1, l2, title = self.tiles[addr]
            s = link.proc.snapshot()
            st = link.live_status()
            t = s["t"] / 60.0
            if len(t):
                l1.set_data(t, s["hr"]); l2.set_data(t, s["rir"])
                lo, hi = t[0], max(t[-1], t[0] + 1.0)
                ax1.set_xlim(lo, hi)
                hr_ok = s["hr"][s["hr"] > 0]
                if len(hr_ok):
                    ax1.set_ylim(max(30, np.percentile(hr_ok, 1) - 10), min(230, np.percentile(hr_ok, 99) + 10))
            hr = f"{s['hr'][-1]:.0f}" if len(s["hr"]) else "-"
            rv = s["rir"][-1] if len(s["rir"]) else float("nan")
            rr = "-" if math.isnan(rv) else f"{rv:.2f}"
            title.set_text(f"{link.name}  {st}  HR {hr}  RiR {rr}")
            title.set_color(COLORS.get(st, "#000000"))
        self.canvas.draw_idle()

    def _tick(self):
        try:
            self._refresh_list()
            if self.hub.scanning:
                self.status.config(text="探しています…")
            elif self.hub.scan_error:
                self.status.config(text="探せませんでした: " + self.hub.scan_error)
            n_rx = sum(1 for l in self.hub.links.values() if l.live_status() == "受信中")
            if not self.hub.scanning and not self.hub.scan_error:
                self.status.config(text=f"受信中 {n_rx} / {len(self.hub.links)} 台")
            if self._layout_n != len(self.order):
                self._layout()
            if self.order:
                self._update_tiles()
            if self.detail is not None and self.detail.alive:
                self.detail.update()
        except Exception as e:  # 画面更新の失敗で止めない
            self.status.config(text=f"表示エラー: {type(e).__name__}")
        self.root.after(REFRESH_MS, self._tick)

    def _on_click(self, ev):
        for addr, (ax1, ax2, *_r) in self.tiles.items():
            if ev.inaxes in (ax1, ax2):
                self.open_detail(addr)
                return

    def open_detail(self, addr):
        if self.detail is not None and self.detail.alive:
            self.detail.win.destroy()
        self.detail = Detail(self, self.hub.links[addr])

    def quit(self):
        try:
            for f in self.feeders:
                f.stop_flag = True
            if self.hub:
                self.hub.shutdown()   # 全台を切断してから終わる
        finally:
            self.root.destroy()


class Detail:
    def __init__(self, app: App, link):
        from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
        from matplotlib.figure import Figure
        self.link, self.alive = link, True
        self.win = tk.Toplevel(app.root)
        self.win.title(f"{link.name} 詳細")
        self.win.geometry("1000x760")
        self.win.protocol("WM_DELETE_WINDOW", self.close)
        self.fig = Figure(figsize=(10, 7), dpi=100)
        self.axs = self.fig.subplots(4, 1)
        self.fig.subplots_adjust(hspace=0.55, left=0.07, right=0.98, top=0.95, bottom=0.06)
        self.canvas = FigureCanvasTkAgg(self.fig, master=self.win)
        self.canvas.get_tk_widget().pack(fill="both", expand=True)
        self.update()

    def close(self):
        self.alive = False
        self.win.destroy()

    def update(self):
        s = self.link.proc.snapshot()
        a0, a1, a2, a3 = self.axs
        for a in self.axs:
            a.clear(); a.grid(alpha=.3); a.tick_params(labelsize=8)
        e = s["ecg"]
        a0.plot(np.arange(len(e)) / core.FS, e, lw=0.6, color="#333")
        a0.set_title(f"心電(直近10秒)   受信パケット {s['packets']}  取りこぼし {s['lost']}  検出拍 {s['beats']}", fontsize=9)
        t = s["t"] / 60.0
        a1.plot(t, s["hr"], color="#d32f2f", lw=0.9); a1.set_title("心拍 HR [bpm]", fontsize=9)
        a2.plot(t, s["rir"], color="#1565c0", lw=0.9); a2.set_ylim(0, 1); a2.set_title("RiR", fontsize=9)
        a3.plot(t, s["la"], color="#6a1b9a", lw=0.9); a3.set_title("疲労度 La", fontsize=9)
        a3.set_xlabel("経過 [分]", fontsize=8)
        self.canvas.draw_idle()


# ----------------------------------------------------------------------------
def selftest() -> int:
    """exe化の確認用: 解析部の読み込み・合成データの解析・Bluetooth部品の読み込みを調べる。
    画面なしのexeでも結果を読めるよう --selftest-out <ファイル> に書く。"""
    import traceback
    lines, code = [], 0
    try:
        v = core.load_viewer()
        lines.append("viewer_core: OK")
        x, beats = core.synth_ecg(400, bpm=75, seed=1)
        p = core.DeviceProcessor(viewer=v)
        for i in range(0, len(x) - 49, 50):
            p.add_packet(core.encode_packet(10000 + i / core.FS, x[i:i + 50]))
        s = p.snapshot()
        hr = float(np.nanmedian(s["hr"])) if len(s["hr"]) else float("nan")
        n_rir = int(np.isfinite(s["rir"]).sum())
        lines.append(f"解析: 検出 {s['beats']}/{len(beats)} 拍, HR中央値 {hr:.1f} (期待75), RiR有効 {n_rir} 点")
        if not (abs(hr - 75) < 3 and s["beats"] > 0.95 * len(beats) and n_rir > 100):
            code = 1; lines.append("解析の結果が期待と違います")
        import tkinter  # noqa
        import matplotlib.backends.backend_tkagg  # noqa
        lines.append("tkinter / matplotlib: OK")
        import bleak  # noqa
        lines.append(f"bleak: {getattr(bleak, '__version__', '?')}")
        if sys.platform == "win32":
            from bleak.backends.winrt.client import BleakClientWinRT  # noqa
            from bleak.backends.winrt.scanner import BleakScannerWinRT  # noqa
            lines.append("bleak WinRT バックエンド: OK")
    except BaseException:
        code = 1
        lines.append("selftest failed:\n" + traceback.format_exc())
    msg = "\n".join(lines)
    try:
        print(msg)
    except Exception:
        pass
    if "--selftest-out" in sys.argv:
        try:
            out = sys.argv[sys.argv.index("--selftest-out") + 1]
            Path(out).write_text(f"exit={code}\n{msg}\n", encoding="utf-8")
        except Exception:
            pass
    return code


def main():
    multiprocessing.freeze_support()
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    _dpi_aware()
    demo, speed = 0, 1.0
    if "--demo" in sys.argv:
        i = sys.argv.index("--demo")
        demo = int(sys.argv[i + 1]) if i + 1 < len(sys.argv) and sys.argv[i + 1].isdigit() else 4
    if "--speed" in sys.argv:
        speed = float(sys.argv[sys.argv.index("--speed") + 1])
    root = tk.Tk()
    App(root, demo=demo, speed=speed)
    root.mainloop()


if __name__ == "__main__":
    main()
