"""kokolog リアルタイム解析の「中身」(画面・Bluetoothなし)。

- 1台ぶんの心電サンプルを流し込むと、拍ごとの HR / RiR / ΣRiR / La を返す。
- RiR を出す部分(UnevenFilter / MovAveFilter / FatigueEstimator と拍ごとのループ)は
  20260901_viewer.py(viewer_core)のクラスをそのまま呼ぶだけで、計算式は変えない。
  ループの流れも analyze_single_ecg の "uneven" 経路と同じ(WaitForFirstR → … → OK)。
- R波検出と前処理(周辺機能)は、直近10秒の窓を毎秒切り出して検出し、
  ほぼ0.6秒遅れで確定する因果的(未来を見ない)な方式。
"""
from __future__ import annotations

import math
import struct
import sys
import threading
from pathlib import Path
from typing import List, Optional

import numpy as np
from scipy.signal import butter, find_peaks, sosfiltfilt

FS = 250
MASK14 = 0x3FFF
CENTER = 8192
PACKET_LEN = 105          # 4バイト時計 + 50サンプル(uint16 LE)
PACKET_SAMPLES = 50
BASE_UUID = "-ec52-42ce-9075-c027350fb893"


def uuid_of(short4: str) -> str:
    return f"0e97{short4}{BASE_UUID}"


ECG_CHAR = uuid_of("0011")   # 心電(通知)。受信のみ。0041(書き込み)には一切触れない。

WINDOW_SEC = 10.0         # R波検出の窓
DETECT_EVERY = FS         # 検出を走らせる間隔[サンプル] = 1秒
CONFIRM_DELAY = 0.6       # 窓の末尾からこの秒数より新しいピークは確定しない
CLIP_MARGIN = int(0.15 * FS)


def load_viewer():
    """解析部(20260901_viewer.py)を読み込む。exe では viewer_core として同梱される。"""
    try:
        import viewer_core  # type: ignore
        return viewer_core
    except ImportError as e:
        first = e
    import importlib.util
    here = Path(__file__).resolve().parent
    if not (here / "20260901_viewer.py").exists():
        raise ImportError(f"解析部(viewer_core)を読み込めません: {first}")
    spec = importlib.util.spec_from_file_location("viewer_core", here / "20260901_viewer.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["viewer_core"] = mod
    spec.loader.exec_module(mod)
    return mod


def decode_packet(data: bytes):
    """心電パケット(105バイト)を (本体時計[秒], サンプル配列int) にする。
    先頭4バイトは [時][分][秒][1/256秒] の時計で、連番ではない。"""
    if len(data) < 104:       # 実機は105バイト(末尾1バイトは未使用として無視)
        return None
    h, m, s, f = data[0], data[1], data[2], data[3]
    clock = h * 3600 + m * 60 + s + f / 256.0
    vals = np.frombuffer(data, dtype="<u2", count=PACKET_SAMPLES, offset=4) & MASK14
    return clock, vals.astype(np.int32)


def encode_packet(clock: float, vals) -> bytes:
    """試験・デモ用: decode_packet の逆。"""
    c = clock % 86400.0
    h = int(c // 3600); m = int((c % 3600) // 60); s = int(c % 60)
    f = int((c - int(c)) * 256) & 0xFF
    return bytes([h, m, s, f]) + np.asarray(vals, dtype="<u2").tobytes()


class DeviceProcessor:
    """1台ぶんの逐次処理。add_packet / add_samples はスレッドから呼んでよい。"""

    def __init__(self, hr0=60.0, int_span=180.0, valid_span=120.0, sumrir_span=120.0,
                 viewer=None, record_raw=None):
        self.v = viewer or load_viewer()
        self.hr0, self.int_span, self.valid_span, self.sumrir_span = hr0, int_span, valid_span, sumrir_span
        self.lock = threading.Lock()
        self.record_raw = record_raw          # 生データ保存用のファイルオブジェクト(任意)
        # 波形
        self.buf = np.zeros(0, dtype=np.int32)    # 直近 WINDOW_SEC+α 秒
        self.buf_start = 0                       # buf[0] の通し番号
        self.n_total = 0                         # これまでに受けたサンプル総数(欠損補充込み)
        self._since_detect = 0
        self.last_clock: Optional[float] = None
        self.lost_packets = 0
        self.n_packets = 0
        self.ecg_tail = np.zeros(0)              # 画面用(直近約10秒)
        # R波
        self.last_peak = -10 ** 9                 # 直近に確定したピークの通し番号
        self.ema_rr: Optional[float] = None
        self.recent_rr: List[float] = []          # 補正の判定に使う直近の正常RRI[ms]
        self.last_good_rri: Optional[float] = None
        self.n_replaced = 0
        self.consec_replaced = 0
        # RiR 状態機械
        self.state = "WaitForFirstR"
        self.ll = self.hh = self.vv = None
        self.lf = self.hf = self.vf = None
        self.fe = None
        # 結果
        self.t: List[float] = []
        self.hr: List[float] = []
        self.rir: List[float] = []
        self.sumrir: List[float] = []
        self.la: List[float] = []
        self.t_recv: List[float] = []
        self.rri: List[float] = []
        self.n_peaks = 0
        self.n_clip_rejected = 0
        self.n_short_rejected = 0
        self._sos = butter(3, [5.0 / (FS / 2), 25.0 / (FS / 2)], btype="band", output="sos")

    # ---- 入力 ----
    def add_packet(self, data: bytes) -> bool:
        d = decode_packet(data)
        if d is None:
            return False
        clock, vals = d
        with self.lock:
            if self.last_clock is not None:
                dt = (clock - self.last_clock) % 86400.0
                expect = PACKET_SAMPLES / FS
                if dt > expect * 1.5 and dt < 30.0:
                    # 取りこぼし: 時間が進んだぶんだけ中央値で埋めて、拍の時刻がずれないようにする
                    miss = int(round(dt * FS)) - PACKET_SAMPLES
                    if miss > 0:
                        self.lost_packets += int(round(miss / PACKET_SAMPLES))
                        self._push(np.full(miss, CENTER, dtype=np.int32))
                elif dt >= 30.0:
                    self.state = "WaitForFirstR"   # 長い欠測は解析をやり直す
                    self.last_peak = -10 ** 9
                    self.recent_rr.clear()
            self.last_clock = clock
            self.n_packets += 1
            self._push(vals)
        if self.record_raw is not None:
            try:
                self.record_raw.write(struct.pack("<d", clock) + vals.astype("<u2").tobytes())
            except Exception:
                pass
        return True

    def add_samples(self, vals):
        with self.lock:
            self._push(np.asarray(vals, dtype=np.int32))

    def _push(self, vals):
        self.buf = np.concatenate([self.buf, vals])
        self.n_total += len(vals)
        self._since_detect += len(vals)
        keep = int((WINDOW_SEC + 2) * FS)
        if len(self.buf) > keep:
            cut = len(self.buf) - keep
            self.buf = self.buf[cut:]
            self.buf_start += cut
        self.ecg_tail = self.buf[-int(10 * FS):]
        while self._since_detect >= DETECT_EVERY:
            self._since_detect -= DETECT_EVERY
            self._detect()

    # ---- R波検出(因果的) ----
    def _detect(self):
        n = min(len(self.buf), int(WINDOW_SEC * FS))
        if n < int(5 * FS):
            return
        seg = self.buf[-n:].astype(np.float64)
        base = self.n_total - n               # seg[0] の通し番号
        x = seg - np.mean(seg)
        try:
            f = sosfiltfilt(self._sos, x)
        except Exception:
            return
        med = np.median(f)
        mad = np.median(np.abs(f - med)) or 1.0
        pk, _ = find_peaks(f, distance=int(FS * 60.0 / 230), prominence=mad * 4.0)
        lim = n - int(CONFIRM_DELAY * FS)
        edge = int(0.5 * FS)
        for p in pk:
            if p < edge or p > lim:
                continue
            ap = base + int(p)
            if ap <= self.last_peak + int(FS * 60.0 / 230):
                continue
            # ①センサー瞬断(ADC値が0/上限に張り付く)の前後は偽ピークとして除く
            lo, hi = max(0, p - CLIP_MARGIN), min(n, p + CLIP_MARGIN + 1)
            w = seg[lo:hi]
            if np.any(w <= 0) or np.any(w >= MASK14):
                self.n_clip_rejected += 1
                continue
            self._accept_peak(ap)

    def _accept_peak(self, ap: int):
        if self.last_peak < 0:
            self.last_peak = ap
            self.ema_rr = None
            self.n_peaks += 1
            self._beat(ap, None)
            return
        rr = (ap - self.last_peak) / FS
        # ②局所平均に対して極端に短い間隔を作る偽ピークは捨てる(EMA基準)
        if self.ema_rr is not None and rr < 0.55 * self.ema_rr and rr < 60.0 / 230 * 1.5:
            self.n_short_rejected += 1
            return
        if rr < 60.0 / 230:
            self.n_short_rejected += 1
            return
        self.ema_rr = rr if self.ema_rr is None else self.ema_rr + 0.15 * (rr - self.ema_rr)
        self.last_peak = ap
        self.n_peaks += 1
        self._beat(ap, rr * 1000.0)

    # ---- ③RRI補正(因果的: 直前の正常値を保持)と RiR ----
    def _repair(self, rri: float) -> float:
        if len(self.recent_rr) >= 5:
            med = float(np.median(self.recent_rr[-10:]))
            ratio = rri / med
            if (ratio < 0.6 or ratio > 1.5) and self.consec_replaced < 5 and self.last_good_rri:
                self.n_replaced += 1
                self.consec_replaced += 1
                return self.last_good_rri
        self.consec_replaced = 0
        self.recent_rr.append(rri)
        self.recent_rr = self.recent_rr[-30:]
        self.last_good_rri = rri
        return rri

    def _beat(self, ap: int, rri_raw: Optional[float]):
        v = self.v
        rtime = ap / FS
        if rri_raw is None:
            # 最初の拍: RRIがまだ無いので、時刻の基準だけ作って次の拍を待つ
            self._first_time = rtime
            self.state = "WaitForFirstR"
            self._pending_first = True
            return
        rri = self._repair(rri_raw)
        if self.state == "WaitForFirstR" and getattr(self, "_pending_first", False):
            # 基準プログラムの WaitForFirstR: この拍の時刻と RRI でフィルタを作る
            self._pending_first = False
            self.ll = v.UnevenFilter(v.LF_POLES, v.LF_GAINS, rtime, rri)
            self.hh = v.UnevenFilter(v.HF_POLES, v.HF_GAINS, rtime, rri)
            self.vv = v.UnevenFilter(v.VF_POLES, v.VF_GAINS, rtime, rri)
            self.state = "WaitForFilterOutput"
            return
        if self.state == "WaitForFirstR":
            return
        self.ll.filter(rtime, rri); self.hh.filter(rtime, rri); self.vv.filter(rtime, rri)
        if self.ll.y < 0:
            return
        if self.state == "WaitForFilterOutput":
            kw = dict(int_span=self.int_span, valid_span=self.valid_span)
            self.lf = v.MovAveFilter(rtime, self.ll.y, rri, **kw)
            self.hf = v.MovAveFilter(rtime, self.hh.y, rri, **kw)
            self.vf = v.MovAveFilter(rtime, self.vv.y, rri, **kw)
            self.state = "WaitForFirstRir"
            return
        self.lf.filter(rtime, self.ll.y, rri)
        self.hf.filter(rtime, self.hh.y, rri)
        self.vf.filter(rtime, self.vv.y, rri)
        valid = not (self.lf.power < 0 or self.hf.power < 0 or self.vf.power < 0)
        rir = sumr = la = trecv = float("nan")
        if valid:
            tot = self.lf.power + self.hf.power + self.vf.power
            rir = self.vf.power / tot if tot != 0 else 0.0
            if self.state == "WaitForFirstRir":
                self.fe = v.FatigueEstimator(self.hr0, sumrir_span=self.sumrir_span)
                self.state = "OK"
            self.fe.estimate(rtime, rir, rri)
            sumr, la, trecv = self.fe.sumrir, self.fe.La, self.fe.t_recv
        self.t.append(rtime); self.rri.append(rri)
        self.hr.append(60000.0 / rri if rri > 0 else 0.0)
        self.rir.append(rir); self.sumrir.append(sumr); self.la.append(la); self.t_recv.append(trecv)

    # ---- 読み出し ----
    def snapshot(self, last_sec: Optional[float] = None):
        with self.lock:
            t = np.array(self.t); hr = np.array(self.hr); rir = np.array(self.rir)
            la = np.array(self.la)
            if last_sec and len(t):
                m = t >= t[-1] - last_sec
                t, hr, rir, la = t[m], hr[m], rir[m], la[m]
            return {"t": t, "hr": hr, "rir": rir, "la": la, "ecg": self.ecg_tail.copy(),
                    "elapsed": self.n_total / FS, "packets": self.n_packets,
                    "lost": self.lost_packets, "beats": self.n_peaks}


# ----------------------------------------------------------------------------
# デモ・試験用の合成心電
# ----------------------------------------------------------------------------
def synth_ecg(seconds: float, bpm=72.0, hrv=0.05, seed=0, noise=15.0):
    """QRSだけの簡単な心電。RRIは 0.25Hz(呼吸性)で ±hrv 割ゆらす。"""
    rng = np.random.default_rng(seed)
    n = int(seconds * FS)
    x = np.zeros(n)
    t = 0.3
    beats = []
    while t < seconds - 0.2:
        beats.append(t)
        rr = 60.0 / bpm * (1 + hrv * math.sin(2 * math.pi * 0.25 * t))
        t += rr
    k = np.arange(-40, 41)
    qrs = np.exp(-(k / 5.0) ** 2) * 2500 + np.exp(-((k - 30) / 12.0) ** 2) * 150   # R波とT波
    for b in beats:
        i = int(b * FS)
        a, c = max(0, i - 40), min(n, i + 41)
        x[a:c] += qrs[a - (i - 40): c - (i - 40)]
    x += 400 * np.sin(2 * np.pi * 0.2 * np.arange(n) / FS)   # 基線ゆれ
    x += rng.normal(0, noise, n)
    return np.clip(CENTER + x, 1, MASK14 - 1).astype(np.int32), np.array(beats)
