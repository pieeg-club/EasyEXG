#!/usr/bin/env python3
"""
EasyEXG Studio
==============

A window for viewing EasyEXG data from the Arduino (EasyEXG_WiFi.ino, over Wi-Fi).

  1. Pick what you measure: EEG, EOG, EMG or ECG.
     The band-pass filter, gain and time window are set for that signal,
     and the window shows how to set the JP1 jumper and where the electrodes go.
  2. Top graph:    raw signal (what the board sends)
     Bottom graph: the same signal after the band-pass filter
  3. You can change the filter edges, notch, gain and window yourself,
     and record everything to a CSV file.

Install once:
    pip install matplotlib numpy scipy

Run:
    python easyexg_studio.py           (or open it in IDLE and press F5)

"Demo" in the Source list shows a fake signal for each mode, so you can try the
window without the board.

Safety: while electrodes are on a person, run the laptop on battery (charger unplugged).
"""

import csv
import queue
import socket
import threading
import time
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

import numpy as np
from scipy import signal as sps

import matplotlib
matplotlib.use("TkAgg")
from matplotlib.figure import Figure
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg

# --------------------------------------------------------------------------- #
# Settings you might want to change
# --------------------------------------------------------------------------- #
BOARD_IP = "auto"     # "auto" finds the board, or put the IP from the Serial Monitor
UDP_PORT = 5005
VREF = 5.0            # ADC reference voltage: 5.0 for UNO R4 on 5 V, 3.3 for ESP32
MAINS_HZ = 50         # 50 in UK / Europe, 60 in USA

GAINS = {"JP1 open: 221×": 221.0, "JP1 bridged: 1048×": 1048.0}

MODES = {
    "EEG": dict(
        name="Brain (EEG)", band=(1.0, 40.0), gain="JP1 bridged: 1048×", window=5,
        place="IN+ forehead above left eye · IN− left earlobe · REF mid-forehead",
        tip="Close your eyes: the 8-12 Hz alpha rhythm should grow."),
    "EOG": dict(
        name="Eyes (EOG)", band=(0.1, 10.0), gain="JP1 open: 221×", window=10,
        place="Outer corners of both eyes (or above/below one eye) · REF forehead",
        tip="Look left / right (or up / down): the trace steps. Blinks give spikes."),
    "EMG": dict(
        name="Muscle (EMG)", band=(20.0, 240.0), gain="JP1 open: 221×", window=3,
        place="IN+ and IN− on the muscle 2-3 cm apart · REF on a bony spot (elbow)",
        tip="Clench your fist: bursts appear; the orange line is muscle activity (RMS)."),
    "ECG": dict(
        name="Heart (ECG)", band=(0.5, 40.0), gain="JP1 bridged: 1048×", window=5,
        place="IN+ left chest · IN− right chest · REF right lower abdomen",
        tip="Sit still and relax. Heart rate is shown below the graphs."),
}

MAGIC = b"EXG1"
HEADER_BYTES = 16


# --------------------------------------------------------------------------- #
# Data sources (background threads -> queue)
# --------------------------------------------------------------------------- #
class WifiSource(threading.Thread):
    """Says HELLO to the board and receives its UDP sample packets."""

    def __init__(self, host, port, out_q):
        super().__init__(daemon=True)
        self.host, self.port, self.q = host, port, out_q
        self.running = True

    def stop(self):
        self.running = False

    def run(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.bind(("", 0))
        sock.settimeout(0.2)
        targets = ["192.168.4.1", "255.255.255.255"] if self.host == "auto" else [self.host]
        self.q.put(("status", f"Looking for the board at {' / '.join(targets)} ..."))
        last_hello, got_data, t0, warned = 0.0, False, time.time(), False
        while self.running:
            now = time.time()
            if now - last_hello > 1.0:
                for t in targets:
                    try:
                        sock.sendto(b"HELLO", (t, self.port))
                    except OSError:
                        pass
                last_hello = now
            if not got_data and not warned and now - t0 > 6:
                self.q.put(("status", "No data yet: check the PC and board are on the same Wi-Fi, "
                                      "the board IP, and the Windows firewall (allow Python)."))
                warned = True
            try:
                data, addr = sock.recvfrom(4096)
            except (socket.timeout, OSError):
                continue
            if len(data) < HEADER_BYTES or data[:4] != MAGIC:
                continue
            first = int.from_bytes(data[4:8], "little")
            count = int.from_bytes(data[8:10], "little")
            fs = int.from_bytes(data[10:12], "little")
            bits = data[12]
            if len(data) < HEADER_BYTES + count * 8:
                continue
            arr = np.frombuffer(data, dtype="<f4", count=count * 2, offset=HEADER_BYTES).reshape(-1, 2)
            if not got_data:
                got_data = True
                if self.host == "auto":
                    targets = [addr[0]]
                self.q.put(("status", f"Connected to board {addr[0]}  ({fs} Hz, {bits}-bit ADC)"))
            self.q.put(("data", first, fs, bits, arr[:, 0].astype(float)))
        sock.close()


def _g(x, mu, s):
    return np.exp(-0.5 * ((x - mu) / s) ** 2)


class DemoSource(threading.Thread):
    """Fake board: makes a typical signal for the selected mode, in ADC counts."""

    def __init__(self, get_mode, out_q, fs=500, bits=10):
        super().__init__(daemon=True)
        self.get_mode, self.q, self.fs, self.bits = get_mode, out_q, fs, bits
        self.running = True

    def stop(self):
        self.running = False

    def run(self):
        rng = np.random.default_rng()
        idx, n = 0, 25
        self.q.put(("status", "Demo: fake signal, no board needed"))
        t_next = time.perf_counter()
        while self.running:
            mode = self.get_mode()
            t = (idx + np.arange(n)) / self.fs
            if mode == "EEG":
                alpha = ((t % 8) < 4) * 25 * np.sin(2 * np.pi * 10 * t)          # eyes closed half the time
                uv = alpha + 6 * np.sin(2 * np.pi * 5.5 * t) + rng.normal(0, 6, n) + 30 * np.sin(2 * np.pi * 0.3 * t)
            elif mode == "ECG":
                p = t % 0.83                                                      # 72 bpm
                mv = (0.15 * _g(p, 0.16, 0.025) - 0.12 * _g(p, 0.25, 0.01) + 1.1 * _g(p, 0.27, 0.011)
                      - 0.3 * _g(p, 0.29, 0.01) + 0.3 * _g(p, 0.50, 0.04))
                uv = mv * 1000 + 150 * np.sin(2 * np.pi * 0.25 * t) + rng.normal(0, 15, n)
            elif mode == "EMG":
                active = (t % 3) < 1.2
                uv = rng.normal(0, 1, n) * np.where(active, 350, 12) + 200 * np.sin(2 * np.pi * 0.2 * t)
            else:  # EOG
                level = np.array([0, -300, 0, 300])[(t // 2).astype(int) % 4]
                blink = 500 * _g(t % 3.7, 0.2, 0.06)
                uv = level + blink + rng.normal(0, 8, n) + 100 * np.sin(2 * np.pi * 0.05 * t)
            gain = GAINS[MODES[mode]["gain"]]
            counts = uv * 1e-6 * gain / (VREF / (2 ** self.bits - 1))
            self.q.put(("data", idx, self.fs, self.bits, counts))
            idx += n
            t_next += n / self.fs
            time.sleep(max(0.0, t_next - time.perf_counter()))


# --------------------------------------------------------------------------- #
# The window
# --------------------------------------------------------------------------- #
class Studio:
    def __init__(self, root):
        self.root = root
        root.title("EasyEXG Studio")
        root.geometry("1250x820")
        self.q = queue.Queue()
        self.source = None
        self.fs, self.bits = 500, 10
        self.next_index = None
        self.received = 0
        self.lost = 0
        self.rate_hist = []
        self.csv_file = self.csv_writer = None
        self.rec_t0_index = None
        self.ylims = {}
        self.last_stats = 0.0

        self.mode = tk.StringVar(value="EMG")
        self.mode_now = "EMG"     # plain copy for the background thread (threads must not touch Tk)
        self.src = tk.StringVar(value="Wi-Fi")
        self.host = tk.StringVar(value=BOARD_IP)
        self.lo = tk.StringVar()
        self.hi = tk.StringVar()
        self.notch_on = tk.BooleanVar(value=True)
        self.mains = tk.StringVar(value=str(MAINS_HZ))
        self.gain = tk.StringVar()
        self.window = tk.StringVar()

        self._build_controls()
        self._build_status()      # before the plot, so the graphs can't push it off the window
        self._build_plot()
        self.set_mode()                       # apply the EMG preset
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.after(40, self.tick)

    # ---------- layout ----------
    def _build_controls(self):
        top = ttk.Frame(self.root, padding=(10, 8))
        top.pack(side=tk.TOP, fill=tk.X)

        # row 1: measurement type
        r1 = ttk.Frame(top)
        r1.pack(fill=tk.X)
        ttk.Label(r1, text="Measurement:", font=("Segoe UI", 12, "bold")).pack(side=tk.LEFT, padx=(0, 8))
        for key in MODES:
            tk.Radiobutton(r1, text=key, variable=self.mode, value=key, indicatoron=False,
                           width=7, font=("Segoe UI", 12, "bold"), selectcolor="#cfe3ff",
                           command=self.set_mode).pack(side=tk.LEFT, padx=2)
        self.btn_rec = ttk.Button(r1, text="● Record CSV", command=self.toggle_record)
        self.btn_rec.pack(side=tk.RIGHT, ipady=4)
        self.info = ttk.Label(r1, text="", justify=tk.LEFT, foreground="#333")
        self.info.pack(side=tk.LEFT, padx=16)

        # row 2: connection + filter settings
        r2 = ttk.Frame(top)
        r2.pack(fill=tk.X, pady=(8, 0))
        ttk.Label(r2, text="Source").pack(side=tk.LEFT)
        ttk.Combobox(r2, textvariable=self.src, values=["Wi-Fi", "Demo"], width=6,
                     state="readonly").pack(side=tk.LEFT, padx=(4, 8))
        ttk.Label(r2, text="Board IP").pack(side=tk.LEFT)
        ttk.Entry(r2, textvariable=self.host, width=13).pack(side=tk.LEFT, padx=(4, 4))
        self.btn_conn = ttk.Button(r2, text="Connect", command=self.toggle_connect)
        self.btn_conn.pack(side=tk.LEFT, padx=(0, 16))

        ttk.Label(r2, text="Band-pass").pack(side=tk.LEFT)
        e_lo = ttk.Entry(r2, textvariable=self.lo, width=6)
        e_lo.pack(side=tk.LEFT, padx=(4, 2))
        ttk.Label(r2, text="–").pack(side=tk.LEFT)
        e_hi = ttk.Entry(r2, textvariable=self.hi, width=6)
        e_hi.pack(side=tk.LEFT, padx=(2, 2))
        ttk.Label(r2, text="Hz").pack(side=tk.LEFT)
        ttk.Button(r2, text="Apply", command=self.rebuild_filter).pack(side=tk.LEFT, padx=(4, 12))
        for e in (e_lo, e_hi):
            e.bind("<Return>", lambda _e: self.rebuild_filter())

        ttk.Checkbutton(r2, text="Notch", variable=self.notch_on,
                        command=self.rebuild_filter).pack(side=tk.LEFT)
        cb = ttk.Combobox(r2, textvariable=self.mains, values=["50", "60"], width=3, state="readonly")
        cb.pack(side=tk.LEFT, padx=(2, 2))
        cb.bind("<<ComboboxSelected>>", lambda _e: self.rebuild_filter())
        ttk.Label(r2, text="Hz").pack(side=tk.LEFT, padx=(0, 12))

        ttk.Label(r2, text="Gain").pack(side=tk.LEFT)
        cg = ttk.Combobox(r2, textvariable=self.gain, values=list(GAINS), width=16, state="readonly")
        cg.pack(side=tk.LEFT, padx=(4, 12))
        cg.bind("<<ComboboxSelected>>", lambda _e: self.reset_buffers())

        ttk.Label(r2, text="Window").pack(side=tk.LEFT)
        sp = ttk.Spinbox(r2, textvariable=self.window, values=(2, 3, 5, 10, 20, 30), width=4,
                         command=self.reset_buffers)
        sp.pack(side=tk.LEFT, padx=(4, 2))
        sp.bind("<Return>", lambda _e: self.reset_buffers())
        ttk.Label(r2, text="s").pack(side=tk.LEFT, padx=(0, 12))

    def _build_plot(self):
        self.fig = Figure(figsize=(12, 6.5), dpi=100)
        self.ax_raw = self.fig.add_subplot(2, 1, 1)
        self.ax_flt = self.fig.add_subplot(2, 1, 2, sharex=self.ax_raw)
        (self.l_raw,) = self.ax_raw.plot([], [], lw=0.8, color="#2a6fdb")
        (self.l_flt,) = self.ax_flt.plot([], [], lw=0.9, color="#16a085")
        (self.l_env,) = self.ax_flt.plot([], [], lw=1.6, color="#e67e22")
        for ax in (self.ax_raw, self.ax_flt):
            ax.grid(alpha=0.3)
            ax.set_ylabel("µV at electrodes")
        self.ax_flt.set_xlabel("Time (s)")
        self.fig.subplots_adjust(left=0.07, right=0.985, top=0.95, bottom=0.08, hspace=0.3)
        self.canvas = FigureCanvasTkAgg(self.fig, master=self.root)
        self.canvas.get_tk_widget().pack(side=tk.TOP, fill=tk.BOTH, expand=True)

    def _build_status(self):
        bar = ttk.Frame(self.root, padding=(10, 4))
        bar.pack(side=tk.BOTTOM, fill=tk.X)
        self.status = ttk.Label(bar, text="Not connected. Press Connect (or choose Demo).")
        self.status.pack(side=tk.LEFT)
        self.stats = ttk.Label(bar, text="", font=("Segoe UI", 11, "bold"))
        self.stats.pack(side=tk.RIGHT)

    # ---------- settings ----------
    def set_mode(self):
        self.mode_now = self.mode.get()
        m = MODES[self.mode_now]
        self.lo.set(f"{m['band'][0]:g}")
        self.hi.set(f"{m['band'][1]:g}")
        self.gain.set(m["gain"])
        self.window.set(str(m["window"]))
        self.info.config(text=f"{m['name']}:  set {m['gain']}\n"
                              f"Electrodes: {m['place']}\n{m['tip']}")
        self.reset_buffers()

    def reset_buffers(self):
        try:
            win = max(1.0, float(self.window.get()))
        except ValueError:
            win = 5.0
        self.n = int(win * self.fs)
        self.raw = np.full(self.n, np.nan)
        self.flt = np.full(self.n, np.nan)
        self.t = (np.arange(self.n) - self.n + 1) / self.fs
        self.ax_raw.set_xlim(self.t[0], 0)
        self.ylims.clear()
        self.rebuild_filter()

    def rebuild_filter(self):
        nyq = self.fs / 2
        try:
            lo = float(self.lo.get())
            hi = float(self.hi.get())
        except ValueError:
            messagebox.showerror("Band-pass", "Enter numbers for the filter edges, e.g. 1 and 40.")
            return
        hi = min(hi, nyq * 0.96)
        if lo >= hi:
            messagebox.showerror("Band-pass", f"Low edge must be below high edge (max {nyq * 0.96:g} Hz).")
            return
        if lo > 0:
            sos = sps.butter(4, [lo, hi], btype="bandpass", fs=self.fs, output="sos")
        else:
            sos = sps.butter(4, hi, btype="lowpass", fs=self.fs, output="sos")
        parts = [sos]
        if self.notch_on.get():
            f0 = float(self.mains.get())
            f = f0
            while f < min(hi * 1.1, nyq * 0.98):          # mains and its harmonics inside the band
                if f >= lo * 0.9:
                    b, a = sps.iirnotch(f, Q=30, fs=self.fs)
                    parts.append(sps.tf2sos(b, a))
                f += f0
        self.sos = np.vstack(parts)
        self.zi = np.zeros((self.sos.shape[0], 2))
        self.flt[:] = np.nan
        notch = f", notch {self.mains.get()} Hz" if self.notch_on.get() else ""
        self.ax_raw.set_title(f"{self.mode.get()} · raw signal", loc="left", fontsize=11)
        self.ax_flt.set_title(f"{self.mode.get()} · band-pass {lo:g}–{hi:g} Hz{notch}"
                              + ("   (orange: activity RMS)" if self.mode.get() == "EMG" else ""),
                              loc="left", fontsize=11)
        self.l_env.set_visible(self.mode.get() == "EMG")

    # ---------- connect / record ----------
    def toggle_connect(self):
        if self.source:
            self.source.stop()
            self.source = None
            self.btn_conn.config(text="Connect")
            self.status.config(text="Disconnected.")
            return
        self.next_index = None
        self.received = self.lost = 0
        if self.src.get() == "Demo":
            self.source = DemoSource(lambda: self.mode_now, self.q)
        else:
            self.source = WifiSource(self.host.get().strip() or "auto", UDP_PORT, self.q)
        self.source.start()
        self.btn_conn.config(text="Disconnect")

    def toggle_record(self):
        if self.csv_file:
            self.csv_file.close()
            self.csv_file = self.csv_writer = None
            self.btn_rec.config(text="● Record CSV")
            return
        name = filedialog.asksaveasfilename(
            defaultextension=".csv", filetypes=[("CSV", "*.csv")],
            initialfile=f"easyexg_{self.mode.get()}_{time.strftime('%Y%m%d_%H%M%S')}.csv")
        if not name:
            return
        self.csv_file = open(name, "w", newline="")
        self.csv_writer = csv.writer(self.csv_file)
        self.csv_writer.writerow(["time_s", "raw_uV", "filtered_uV", "mode", "band_Hz", "gain"])
        self.rec_t0_index = None
        self.btn_rec.config(text="■ Stop recording")

    # ---------- data ----------
    def uv_per_count(self):
        return VREF / (2 ** self.bits - 1) / GAINS[self.gain.get()] * 1e6

    def handle_chunk(self, first, fs, bits, counts):
        if fs != self.fs or bits != self.bits:
            self.fs, self.bits = fs, bits
            self.reset_buffers()
        # lost packets -> gap in the plot, keeps the time axis honest
        if self.next_index is not None:
            gap = (first - self.next_index) & 0xFFFFFFFF
            if 0 < gap < 10 * self.fs:
                self.lost += gap
                self._append(np.full(min(gap, self.n), np.nan), np.full(min(gap, self.n), np.nan))
        self.next_index = (first + len(counts)) & 0xFFFFFFFF

        raw_uv = counts * self.uv_per_count()
        flt_uv, self.zi = sps.sosfilt(self.sos, raw_uv, zi=self.zi)
        self._append(raw_uv, flt_uv)
        self.received += len(counts)
        self.rate_hist.append((time.time(), len(counts)))

        if self.csv_writer:
            if self.rec_t0_index is None:
                self.rec_t0_index = first
            band = f"{self.lo.get()}-{self.hi.get()}"
            g = GAINS[self.gain.get()]
            for i, (r, f) in enumerate(zip(raw_uv, flt_uv)):
                self.csv_writer.writerow([f"{(first - self.rec_t0_index + i) / self.fs:.4f}",
                                          f"{r:.3f}", f"{f:.3f}", self.mode.get(), band, f"{g:g}"])

    def _append(self, raw_new, flt_new):
        k = len(raw_new)
        if k >= self.n:
            self.raw[:] = raw_new[-self.n:]
            self.flt[:] = flt_new[-self.n:]
        else:
            self.raw[:-k] = self.raw[k:]; self.raw[-k:] = raw_new
            self.flt[:-k] = self.flt[k:]; self.flt[-k:] = flt_new

    # ---------- drawing ----------
    def _autoscale(self, ax, data, key, symmetric):
        d = data[np.isfinite(data)]
        if d.size < 10:
            return
        if symmetric:
            m = max(np.percentile(np.abs(d), 99.5) * 1.25, 1e-3)
            lo, hi = -m, m
        else:
            a, b = np.percentile(d, [0.5, 99.5])
            pad = max((b - a) * 0.15, 1e-3)
            lo, hi = a - pad, b + pad
        old = self.ylims.get(key)
        if old:  # grow at once, shrink slowly: less jumpy
            lo = lo if lo < old[0] else old[0] * 0.9 + lo * 0.1
            hi = hi if hi > old[1] else old[1] * 0.9 + hi * 0.1
        self.ylims[key] = (lo, hi)
        ax.set_ylim(lo, hi)

    def _stats(self):
        mode = self.mode.get()
        x = self.flt[-int(self.fs):]
        x = x[np.isfinite(x)]
        if x.size < self.fs // 2:
            return ""
        txt = f"RMS (1 s): {np.sqrt(np.mean(x ** 2)):.1f} µV"
        if mode == "ECG":
            y = self.flt[-int(5 * self.fs):]
            y = y[np.isfinite(y)]
            if y.size > 2 * self.fs:
                y = y if y.max() >= -y.min() else -y         # works with either polarity
                peaks, _ = sps.find_peaks(y, distance=int(0.3 * self.fs),
                                          prominence=0.5 * (np.percentile(y, 99.5) - np.median(y)))
                if len(peaks) >= 2:
                    bpm = 60.0 / (np.median(np.diff(peaks)) / self.fs)
                    if 30 < bpm < 220:
                        txt += f"     ♥ Heart rate: {bpm:.0f} bpm"
        elif mode == "EEG":
            y = self.flt[-int(4 * self.fs):]
            y = y[np.isfinite(y)]
            if y.size > 2 * self.fs:
                f, p = sps.welch(y, fs=self.fs, nperseg=int(2 * self.fs))
                total = p[(f >= 1) & (f <= 40)].sum()
                if total > 0:
                    txt += f"     Alpha (8-12 Hz): {100 * p[(f >= 8) & (f <= 12)].sum() / total:.0f}% of power"
        return txt

    def tick(self):
        t_start = time.perf_counter()
        try:
            while True:
                msg = self.q.get_nowait()
                if msg[0] == "status":
                    self.status.config(text=msg[1])
                else:
                    self.handle_chunk(*msg[1:])
        except queue.Empty:
            pass

        self.l_raw.set_data(self.t, self.raw)
        self.l_flt.set_data(self.t, self.flt)
        self._autoscale(self.ax_raw, self.raw, "raw", symmetric=False)
        self._autoscale(self.ax_flt, self.flt, "flt", symmetric=True)
        if self.mode.get() == "EMG":
            w = max(1, int(0.1 * self.fs))                 # 100 ms moving RMS
            sq = np.nan_to_num(self.flt) ** 2
            env = np.sqrt(np.convolve(sq, np.ones(w) / w, mode="same"))
            env[~np.isfinite(self.flt)] = np.nan
            self.l_env.set_data(self.t, env)

        now = time.time()
        if now - self.last_stats > 0.5:
            self.last_stats = now
            self.rate_hist = [(t, k) for t, k in self.rate_hist if now - t < 2.0]
            rate = sum(k for _, k in self.rate_hist) / 2.0
            rec = "   ● REC" if self.csv_writer else ""
            extra = f"   {rate:.0f} samples/s   lost {self.lost}" if self.source else ""
            self.stats.config(text=self._stats() + extra + rec)

        self.canvas.draw()
        # schedule the next frame after this one is finished (about 25 frames/s,
        # fewer on a slow PC, so the window always stays responsive)
        spent_ms = int((time.perf_counter() - t_start) * 1000)
        self.root.after(max(15, 40 - spent_ms), self.tick)

    def on_close(self):
        if self.source:
            self.source.stop()
        if self.csv_file:
            self.csv_file.close()
        self.root.destroy()


def main():
    root = tk.Tk()
    try:
        ttk.Style().theme_use("vista" if root.tk.call("tk", "windowingsystem") == "win32" else "clam")
    except tk.TclError:
        pass
    Studio(root)
    root.mainloop()


if __name__ == "__main__":
    main()
