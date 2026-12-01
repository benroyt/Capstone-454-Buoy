#!/usr/bin/env python3
"""Desktop GUI for Transciever/communication.ino.

Click READ -> sends "read" over the base-station radio (E32 on the FT232 adapter),
waits for the buoy's reply line and fills in each sensor field.

Reply format expected from the buoy (one line):
    pH_ADC=512,pH_V=2.502,water_C=21.50,air_C=22.00,hum=45.00,lux=123.4,LED=OFF
(air_C, pH_V and pH_ADC are still accepted but not shown as cards. pH is calculated from pH_V.)

Usage:
    python buoy_gui.py              # pick the COM port in the window
    python buoy_gui.py --port COM5  # preselect a port
    python buoy_gui.py --demo       # fake buoy, no hardware needed
    python buoy_gui.py --demo --interval 0.5   # auto-read every 30 s (for testing)

While connected, the GUI also reads automatically every 30 minutes, on the clock
(:00 and :30), so every day has readings at the same times. The Auto button turns it
off and on. A missed auto read is retried twice, 20 s apart.

Every reading is logged to data/buoy_readings.csv (demo readings go to
data/buoy_readings_demo.csv). pH and water temperature are screened for conditions that
raise methylmercury production (see TREND_ALGORITHM.md): unusual changes compared with
the previous week / month, and long periods of warm or acidic water. A flag makes the
banner recommend a mercury test. Use "Hg test done" and "pH calibrated" to log those
events; the checks take them into account.
"""
import argparse
import json
import queue
import random
import re
import threading
import time
import tkinter as tk
from datetime import datetime, timedelta
from pathlib import Path
from tkinter import messagebox, ttk

import trends                           # seasonal trend tracking / mercury-test flags

try:
    import serial                       # pip install pyserial
    from serial.tools import list_ports
except ImportError:                     # still lets --demo run
    serial = None
    list_ports = None

BAUD = 9600
REPLY_TIMEOUT_S = 4.0                   # DS18B20 conversion + DHT + radio airtime
AUTO_READ_MINUTES = 30                  # automatic read interval, aligned to the clock
AUTO_RETRY_S = 20                       # wait before retrying a failed auto read
AUTO_RETRIES = 2                        # retries per scheduled auto read
DEMO_PORT = "DEMO (fake buoy)"
LIMITS_FILE = Path(__file__).with_name("buoy_alerts.json")   # saved alert limits

# pH calibration from the MVP calibration curve:  V = PH_SLOPE * pH + PH_OFFSET
# (fitted on pH 3 - 8.5; readings outside that range are extrapolated)
PH_SLOPE = -0.1708
PH_OFFSET = 5.4627

# Limits used when no saved limits exist (delete buoy_alerts.json or press "Defaults" to restore):
DEFAULT_LIMITS = {
    "pH":      {"min": 4.0,  "max": 8.0},
    "water_C": {"min": 15.0, "max": 30.0},
}
CARD_COLUMNS = 2

# colours
BG = "#0b1622"
PANEL = "#12212f"
CARD = "#172a3b"
BORDER = "#22394f"
TEXT = "#e6eef5"
MUTED = "#7f95a8"
ACCENT = "#2bb3c0"
ACCENT_HOVER = "#36c8d6"
OK = "#3ecf8e"
WARN = "#f0b429"
ERR = "#ef5d5d"

# (reply key, card title, unit, decimals, accent colour)
FIELDS = [
    ("water_C", "Water temp", "°C", 2, "#4aa3ff"),
    ("pH",      "pH",         "",   2, "#ff9f4a"),    # calculated here from pH_V
    ("hum",     "Humidity",   "%",  2, "#7ad3ff"),
    ("lux",     "Light",      "lux", 1, "#ffd84a"),
]


# Human-readable labels some buoy firmware sends -> reply keys
# e.g. "PACKET = 1, pH ADC = 817, pH Voltage =  = 3.993 V, Water Temperature =  = 24.81 degrees C, ..."
LABEL_KEYS = {
    "packet": "packet",
    "ph adc": "pH_ADC",
    "ph voltage": "pH_V",
    "water temperature": "water_C",
    "air temperature": "air_C",
    "humidity": "hum",
    "ambient light": "lux",
    "led": "LED",
}
NUM_RE = re.compile(r"[-+]?\d+(?:\.\d+)?")


def parse_reply(line):
    """Parse a sensor reply into {'pH_V': '3.993', 'water_C': '24.81', ..., 'LED': 'OFF'}.

    Accepts the compact format  'pH_ADC=512,pH_V=2.502,...,LED=OFF'
    and the verbose format      'PACKET = 1, pH ADC = 817, pH Voltage = 3.993 V, ...'.
    Returns None if the line is not a sensor reply.
    """
    if "pH_ADC=" not in line and "ph adc" not in line.lower():
        return None
    out = {}
    for part in line.strip().split(","):
        if "=" not in part:
            continue
        label, value = part.split("=", 1)
        label = label.strip()
        value = value.replace("=", " ").strip()        # tolerate 'Label =  = 3.993 V'
        key = LABEL_KEYS.get(label.lower(), label)
        if key == "LED" or value.upper().startswith("ERR"):
            out[key] = value.split()[0] if value else value
        else:
            m = NUM_RE.search(value)
            out[key] = m.group(0) if m else value
    return out


def fmt_num(x):
    return f"{x:g}"


def ph_from_voltage(volts):
    """pH from the sensor voltage using the calibration curve above."""
    return (volts - PH_OFFSET) / PH_SLOPE


def parse_limit(text):
    """'' -> None (no limit); '12.5' -> 12.5; anything else -> ValueError."""
    text = text.strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        raise ValueError(f"'{text}' is not a number")


def with_unit(text, unit):
    return f"{text} {unit}" if unit else text


def load_limits():
    """{'water_C': {'min': None, 'max': 50.0}, ...} from LIMITS_FILE (the defaults if missing/bad)."""
    try:
        raw = json.loads(LIMITS_FILE.read_text())
        keys = {f[0] for f in FIELDS}
        return {k: {"min": v.get("min"), "max": v.get("max")}
                for k, v in raw.items() if k in keys and isinstance(v, dict)}
    except (OSError, ValueError, AttributeError):
        return {k: dict(v) for k, v in DEFAULT_LIMITS.items()}


def save_limits(limits):
    LIMITS_FILE.write_text(json.dumps(limits, indent=2))


def check_value(value, lim):
    """Return an alert message if value breaks the limits, else None."""
    if lim.get("max") is not None and value > lim["max"]:
        return f"above max {fmt_num(lim['max'])}"
    if lim.get("min") is not None and value < lim["min"]:
        return f"below min {fmt_num(lim['min'])}"
    return None


class FakeBuoy:
    """Stands in for the serial port in --demo mode (late-autumn lake values)."""

    def __init__(self):
        self._pending = b""

    def write(self, data):
        if data.strip().lower() == b"read":
            time.sleep(random.uniform(0.4, 1.2))
            lux = random.uniform(0, 400)
            ph = random.gauss(7.2, 0.05)
            adc = round((PH_SLOPE * ph + PH_OFFSET) * 1023 / 5)
            temp = random.gauss(4.0, 0.4)
            water = "ERR" if random.random() < 0.1 else f"{temp:.2f}"
            self._pending = (
                f"pH_ADC={adc},pH_V={adc * 5 / 1023:.3f},water_C={water},"
                f"air_C={random.uniform(18, 24):.2f},hum={random.uniform(40, 70):.2f},"
                f"lux={lux:.1f},LED={'ON' if lux < 25 else 'OFF'}\r\n"
            ).encode()

    def readline(self):
        line, self._pending = self._pending, b""
        return line

    def reset_input_buffer(self):
        pass

    def close(self):
        pass


class SensorCard(tk.Frame):
    def __init__(self, master, title, unit, colour, on_limits=None):
        super().__init__(master, bg=CARD, highlightbackground=BORDER, highlightthickness=2)
        self.on_limits = on_limits          # called with (min_text, max_text); returns an error string or None
        tk.Frame(self, bg=colour, height=4).pack(fill="x")
        body = tk.Frame(self, bg=CARD, padx=16, pady=12)
        body.pack(fill="both", expand=True)
        tk.Label(body, text=title.upper(), bg=CARD, fg=MUTED,
                 font=("Segoe UI", 9, "bold")).pack(anchor="w")
        row = tk.Frame(body, bg=CARD)
        row.pack(anchor="w", pady=(6, 0))
        self.value = tk.Label(row, text="--", bg=CARD, fg=TEXT, font=("Segoe UI", 26, "bold"))
        self.value.pack(side="left")
        self.unit = tk.Label(row, text=unit, bg=CARD, fg=MUTED, font=("Segoe UI", 12))
        self.unit.pack(side="left", anchor="s", padx=(4, 0), pady=(0, 6))
        self.note = tk.Label(body, text="", bg=CARD, fg=MUTED, font=("Segoe UI", 9))
        self.note.pack(anchor="w", pady=(4, 0))
        self.trend = tk.Label(body, text="", bg=CARD, fg=MUTED, font=("Segoe UI", 9),
                              justify="left", anchor="w", wraplength=360)   # tracked sensors only
        self.warn = tk.Label(body, text="", bg=CARD, fg=WARN, font=("Segoe UI", 9),
                             justify="left", anchor="w", wraplength=360)

        # editable alert limits (blank = no limit); saved when you press Enter or click away
        box = tk.Frame(body, bg=CARD)
        box.pack(anchor="w", pady=(8, 0))
        self.min_var, self.max_var = tk.StringVar(), tk.StringVar()
        self.entries = []
        for label, var in (("Min", self.min_var), ("Max", self.max_var)):
            tk.Label(box, text=label, bg=CARD, fg=MUTED, font=("Segoe UI", 9)).pack(side="left")
            e = tk.Entry(box, textvariable=var, width=6, bg=BG, fg=TEXT, insertbackground=TEXT,
                         relief="flat", justify="center", font=("Segoe UI", 10),
                         highlightbackground=BORDER, highlightcolor=ACCENT, highlightthickness=1)
            e.pack(side="left", padx=(4, 12), ipady=2)
            e.bind("<Return>", self._commit)
            e.bind("<FocusOut>", self._commit)
            e.bind("<space>", lambda ev: "break")      # a space here must not trigger READ
            self.entries.append(e)

    def _commit(self, event=None):
        err = self.on_limits(self.min_var.get(), self.max_var.get()) if self.on_limits else None
        for e in self.entries:
            e.config(highlightbackground=ERR if err else BORDER)
        if err:
            self.note.config(text=f"⚠ {err}", fg=ERR, font=("Segoe UI", 9, "bold"))
        if event is not None and event.keysym == "Return":
            return "break"                              # don't also trigger READ

    def set_limit_fields(self, lim):
        """Show the configured limits in the boxes (blank = no limit)."""
        lo, hi = lim.get("min"), lim.get("max")
        self.min_var.set("" if lo is None else fmt_num(lo))
        self.max_var.set("" if hi is None else fmt_num(hi))
        for e in self.entries:
            e.config(highlightbackground=BORDER)

    def set(self, text, ok=True):
        self.value.config(text=text, fg=TEXT if ok else ERR)
        self.unit.config(fg=MUTED if ok else CARD)  # hide unit on ERR

    def set_trend(self, text, colour):
        """Seasonal-trend line under the limits (pH and water temp only)."""
        self.trend.config(text=text, fg=colour)
        if not self.trend.winfo_ismapped():
            self.trend.pack(anchor="w", pady=(2, 0), after=self.note)

    def set_warning(self, text):
        """Sensor-health note (stuck sensor, calibration due); hidden when empty."""
        self.warn.config(text=f"⚠ {text}" if text else "")
        if text and not self.warn.winfo_ismapped():
            self.warn.pack(anchor="w", pady=(2, 0), after=self.trend)
        elif not text and self.warn.winfo_ismapped():
            self.warn.pack_forget()

    def set_alert(self, alert, limit_text):
        """alert = message to show in red, or None to show the configured limits."""
        if alert:
            self.config(highlightbackground=ERR)
            self.note.config(text=f"⚠ {alert}", fg=ERR, font=("Segoe UI", 9, "bold"))
        else:
            self.config(highlightbackground=BORDER)
            self.note.config(text=limit_text, fg=MUTED, font=("Segoe UI", 9))


class BuoyGUI(tk.Tk):
    def __init__(self, port=None, demo=False, interval_min=AUTO_READ_MINUTES):
        super().__init__()
        self.title("Buoy Monitor")
        self.configure(bg=BG)
        self.minsize(820, 620)

        self.conn = None
        self.busy = False
        self.results = queue.Queue()
        self.limits = load_limits()
        self.last_data = None
        self._dlg = None
        self.interval_min = interval_min
        self.auto_on = True
        self._auto_job = None
        self._auto_read = False                 # the read in progress was started by the timer
        self._auto_tries = 0
        self.limit_alerts = []
        self.trend_msgs = []
        self.trend_warnings = set()
        self._settings_error = ""
        try:
            self.trend_cfg = trends.load_settings()
        except Exception as e:                  # trends off, the rest of the GUI still works
            self.trend_cfg = None
            self._settings_error = str(e)

        self._style()
        self._build()
        self._apply_limits()
        if self.trend_cfg is None:
            self.log_line(f"trend tracking off: could not load {trends.SETTINGS_FILE.name}: "
                          f"{self._settings_error}", "err")
        self._refresh_trends(trends.DEMO_LOG_FILE if demo else trends.LOG_FILE)
        self.refresh_ports()
        if demo:
            self.port_var.set(DEMO_PORT)
        elif port:
            self.port_var.set(port)

        self.bind("<Return>", lambda e: self.on_read())
        self.bind("<space>", lambda e: self.on_read())
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(100, self._poll_results)

    # ---------- layout ----------
    def _style(self):
        s = ttk.Style(self)
        s.theme_use("clam")
        s.configure("TCombobox", fieldbackground=CARD, background=PANEL, foreground=TEXT,
                    arrowcolor=TEXT, bordercolor=BORDER, lightcolor=CARD, darkcolor=CARD)
        s.map("TCombobox", fieldbackground=[("readonly", CARD)], foreground=[("readonly", TEXT)],
              selectbackground=[("readonly", CARD)], selectforeground=[("readonly", TEXT)])
        self.option_add("*TCombobox*Listbox.background", CARD)
        self.option_add("*TCombobox*Listbox.foreground", TEXT)
        self.option_add("*TCombobox*Listbox.selectBackground", ACCENT)

    def _button(self, parent, text, cmd, primary=False):
        bg = ACCENT if primary else PANEL
        hover = ACCENT_HOVER if primary else BORDER
        b = tk.Label(parent, text=text, bg=bg, fg="#06121c" if primary else TEXT,
                     font=("Segoe UI", 14 if primary else 10, "bold"),
                     padx=28 if primary else 12, pady=10 if primary else 5,
                     cursor="hand2", highlightbackground=BORDER, highlightthickness=0 if primary else 1)
        b.bind("<Button-1>", lambda e: cmd())
        b.bind("<Enter>", lambda e: b.config(bg=hover) if b.cget("cursor") else None)
        b.bind("<Leave>", lambda e: b.config(bg=bg) if b.cget("cursor") else None)
        b._bg = bg
        return b

    def _build(self):
        # header
        head = tk.Frame(self, bg=BG, padx=24, pady=18)
        head.pack(fill="x")
        self._head = head
        tk.Label(head, text="⚓  Buoy Monitor", bg=BG, fg=TEXT,
                 font=("Segoe UI", 20, "bold")).pack(side="left")
        self.status_dot = tk.Label(head, text="●", bg=BG, fg=MUTED, font=("Segoe UI", 14))
        self.status_dot.pack(side="right")
        self.status = tk.Label(head, text="Not connected", bg=BG, fg=MUTED, font=("Segoe UI", 10))
        self.status.pack(side="right", padx=(0, 6))

        # alert banner (only packed while something is out of range)
        self.banner = tk.Label(self, text="", bg=ERR, fg="white", font=("Segoe UI", 11, "bold"),
                               anchor="w", justify="left", padx=24, pady=8)

        # connection bar
        bar = tk.Frame(self, bg=PANEL, padx=24, pady=12)
        bar.pack(fill="x")
        tk.Label(bar, text="Port", bg=PANEL, fg=MUTED, font=("Segoe UI", 10)).pack(side="left")
        self.port_var = tk.StringVar()
        self.port_box = ttk.Combobox(bar, textvariable=self.port_var, state="readonly", width=34)
        self.port_box.pack(side="left", padx=8)
        self._button(bar, "↻", self.refresh_ports).pack(side="left")
        self.conn_btn = self._button(bar, "Connect", self.toggle_connect)
        self.conn_btn.pack(side="left", padx=8)
        self._button(bar, "⚠ Alerts…", self.open_alerts).pack(side="left")
        self.auto_btn = self._button(bar, self._auto_text(), self.toggle_auto)
        self.auto_btn.pack(side="left", padx=8)

        self.read_btn = self._button(bar, "READ", self.on_read, primary=True)
        self.read_btn.pack(side="right")

        # cards
        grid = tk.Frame(self, bg=BG, padx=18, pady=14)
        grid.pack(fill="both", expand=True)
        self.cards = {}
        for i, (key, title, unit, _, colour) in enumerate(FIELDS):
            c = SensorCard(grid, title, unit, colour,
                           on_limits=lambda lo, hi, k=key: self.set_card_limits(k, lo, hi))
            c.grid(row=i // CARD_COLUMNS, column=i % CARD_COLUMNS, sticky="nsew", padx=6, pady=6)
            self.cards[key] = c
        for col in range(CARD_COLUMNS):
            grid.columnconfigure(col, weight=1, uniform="c")
        for r in range((len(FIELDS) + CARD_COLUMNS - 1) // CARD_COLUMNS):
            grid.rowconfigure(r, weight=1)

        # LED + last update strip
        strip = tk.Frame(self, bg=BG, padx=24)
        strip.pack(fill="x")
        tk.Label(strip, text="LED", bg=BG, fg=MUTED, font=("Segoe UI", 10, "bold")).pack(side="left")
        self.led = tk.Label(strip, text="  --  ", bg=PANEL, fg=MUTED,
                            font=("Segoe UI", 10, "bold"), padx=10, pady=3)
        self.led.pack(side="left", padx=8)
        tk.Label(strip, text="LOG EVENT", bg=BG, fg=MUTED,
                 font=("Segoe UI", 10, "bold")).pack(side="left", padx=(18, 0))
        self._button(strip, "Hg test done", self.mark_test_done).pack(side="left", padx=(8, 0))
        self._button(strip, "pH calibrated", self.mark_calibrated).pack(side="left", padx=8)
        self.updated = tk.Label(strip, text="No readings yet", bg=BG, fg=MUTED, font=("Segoe UI", 10))
        self.updated.pack(side="right")
        self.next_read = tk.Label(strip, text="Auto read starts when connected", bg=BG, fg=MUTED,
                                  font=("Segoe UI", 10))
        self.next_read.pack(side="right", padx=(0, 18))

        # raw log
        logf = tk.Frame(self, bg=BG, padx=24, pady=12)
        logf.pack(fill="x")
        tk.Label(logf, text="RAW LOG", bg=BG, fg=MUTED, font=("Segoe UI", 9, "bold")).pack(anchor="w")
        self.log = tk.Text(logf, height=6, bg=PANEL, fg=MUTED, insertbackground=TEXT,
                           relief="flat", font=("Consolas", 9), padx=8, pady=6,
                           highlightbackground=BORDER, highlightthickness=1)
        self.log.pack(fill="x", pady=(4, 0))
        self.log.tag_config("tx", foreground=ACCENT)
        self.log.tag_config("rx", foreground=TEXT)
        self.log.tag_config("err", foreground=ERR)
        self.log.config(state="disabled")

    # ---------- helpers ----------
    def log_line(self, text, tag="rx"):
        self.log.config(state="normal")
        self.log.insert("end", f"{datetime.now():%H:%M:%S}  {text}\n", tag)
        self.log.see("end")
        self.log.config(state="disabled")

    def set_status(self, text, colour):
        self.status.config(text=text)
        self.status_dot.config(fg=colour)

    def set_read_enabled(self, on):
        self.read_btn.config(bg=ACCENT if on else BORDER, fg="#06121c" if on else MUTED,
                             cursor="hand2" if on else "")

    def refresh_ports(self):
        ports = [DEMO_PORT]
        if list_ports:
            ports = [f"{p.device} — {p.description}" for p in list_ports.comports()] + ports
        self.port_box["values"] = ports
        if not self.port_var.get() and ports:
            self.port_var.set(ports[0])

    # ---------- connection ----------
    def toggle_connect(self):
        if self.conn:
            self.conn.close()
            self.conn = None
            self.conn_btn.config(text="Connect")
            self.set_status("Not connected", MUTED)
            self.log_line("disconnected", "tx")
            self._schedule_auto()
            return

        choice = self.port_var.get()
        if not choice:
            return
        try:
            if choice == DEMO_PORT:
                self.conn = FakeBuoy()
            else:
                if serial is None:
                    raise RuntimeError("pyserial not installed (pip install pyserial)")
                dev = choice.split(" — ")[0]
                self.conn = serial.Serial(dev, BAUD, timeout=0.2)
        except Exception as e:
            self.set_status("Connect failed", ERR)
            self.log_line(f"connect failed: {e}", "err")
            return
        self.conn_btn.config(text="Disconnect")
        self.set_status(f"Connected · {choice.split(' — ')[0]}", OK)
        self.log_line(f"connected to {choice}", "tx")
        self._schedule_auto()

    # ---------- reading ----------
    def on_read(self, auto=False):
        if self.busy:
            return
        self._auto_read = auto
        if not self.conn:
            self.toggle_connect()
            if not self.conn:
                return
        self.busy = True
        self.set_read_enabled(False)
        self.read_btn.config(text="READING…")
        self.set_status("Waiting for buoy…", WARN)
        self.log_line("> read (auto)" if auto else "> read", "tx")
        threading.Thread(target=self._read_worker, args=(self.conn,), daemon=True).start()

    def _read_worker(self, conn):
        """Runs off the UI thread: send command, collect lines until a sensor reply or timeout."""
        try:
            conn.reset_input_buffer()
            conn.write(b"read\n")
            deadline = time.time() + REPLY_TIMEOUT_S
            buf = b""
            # The E32 radio delivers long replies in ~58-byte chunks with gaps between them,
            # so readline() can time out mid-line. Keep partial data until a newline arrives.
            while time.time() < deadline:
                buf += conn.readline()
                if not buf.endswith(b"\n"):
                    continue
                line = buf.decode("ascii", errors="replace").strip()
                buf = b""
                if not line:
                    continue
                data = parse_reply(line)
                self.results.put(("line", line))
                if data is not None:
                    self.results.put(("data", data))
                    return
            if buf.strip():
                line = buf.decode("ascii", errors="replace").strip()
                self.results.put(("line", line))
                data = parse_reply(line)
                if data is not None:
                    self.results.put(("data", data))
                    return
            self.results.put(("timeout", None))
        except Exception as e:
            self.results.put(("error", str(e)))

    def _poll_results(self):
        try:
            while True:
                kind, payload = self.results.get_nowait()
                if kind == "line":
                    self.log_line(payload, "rx")
                    continue
                if kind == "data":
                    self._show(payload)
                    self.set_status("Reading received", OK)
                elif kind == "timeout":
                    self.set_status("No reply from buoy", ERR)
                    self.log_line(f"no reply within {REPLY_TIMEOUT_S:.0f} s", "err")
                elif kind == "error":
                    self.set_status("Serial error", ERR)
                    self.log_line(f"error: {payload}", "err")
                self.busy = False
                self.set_read_enabled(True)
                self.read_btn.config(text="READ")
                if self._auto_read:
                    self._auto_read = False
                    self._auto_done(kind == "data")
        except queue.Empty:
            pass
        self.after(50, self._poll_results)

    def _show(self, data):
        data = dict(data)
        try:
            data["pH"] = f"{ph_from_voltage(float(data['pH_V'])):.4f}"
        except (KeyError, ValueError):
            data["pH"] = "ERR"                      # no usable pH voltage in this reply
        for key, _, _, decimals, _ in FIELDS:
            v = data.get(key)
            if v is None:
                self.cards[key].set("--", ok=False)
            elif v.upper() == "ERR":
                self.cards[key].set("ERR", ok=False)
            else:
                try:
                    self.cards[key].set(f"{float(v):.{decimals}f}")
                except ValueError:
                    self.cards[key].set(v, ok=False)

        led = data.get("LED", "--").upper()
        if led == "ON":
            self.led.config(text="  ON  ", bg=WARN, fg="#1a1200")
        elif led == "OFF":
            self.led.config(text="  OFF  ", bg=PANEL, fg=MUTED)
        else:
            self.led.config(text=f"  {led}  ", bg=PANEL, fg=ERR)
        self.updated.config(text=f"Last reading {datetime.now():%H:%M:%S}")

        self.last_data = data
        self._record_reading(data)
        alerts = self._check_alerts(data)
        if alerts:
            for a in alerts:
                self.log_line(f"ALERT: {a}", "err")
            self._alert_sound()

    # ---------- alerts ----------
    def _limit_text(self, key, unit):
        lim = self.limits.get(key, {})
        lo, hi = lim.get("min"), lim.get("max")
        if lo is not None and hi is not None:
            return with_unit(f"limits {fmt_num(lo)} – {fmt_num(hi)}", unit)
        if hi is not None:
            return with_unit(f"alert above {fmt_num(hi)}", unit)
        if lo is not None:
            return with_unit(f"alert below {fmt_num(lo)}", unit)
        return "no limits set"

    def _check_alerts(self, data):
        """Mark cards that break their limits; update the banner; return the alert messages."""
        alerts = []
        for key, title, unit, decimals, _ in FIELDS:
            card = self.cards[key]
            msg = None
            try:
                value = float(data.get(key, ""))
                msg = check_value(value, self.limits.get(key, {}))
            except ValueError:
                pass                                    # ERR / missing: no limit check
            card.set_alert(with_unit(msg, unit) if msg else None, self._limit_text(key, unit))
            if msg:
                alerts.append(f"{title} {with_unit(f'{value:.{decimals}f}', unit)} — {msg}")

        self.limit_alerts = alerts
        self._update_banner()
        return alerts

    def _update_banner(self):
        """Limit alerts (red) and the mercury-test recommendation share one banner."""
        lines = [f"⚠  {a}" for a in self.limit_alerts]
        if self.trend_msgs:
            lines.append("🧪  Mercury test recommended (methylmercury risk indicators):")
            lines += [f"      • {m}" for m in self.trend_msgs]
        if lines:
            self.banner.config(text="\n".join(lines), bg=ERR if self.limit_alerts else WARN,
                               fg="white" if self.limit_alerts else "#1a1200")
            self.banner.pack(fill="x", after=self._head)
        else:
            self.banner.pack_forget()

    # ---------- seasonal trends ----------
    def _log_path(self):
        return trends.DEMO_LOG_FILE if isinstance(self.conn, FakeBuoy) else trends.LOG_FILE

    def _record_reading(self, data):
        """Append the reading to the CSV log, then re-check the seasonal trend."""
        path = self._log_path()
        try:
            trends.append_reading(data, path=path, source="auto" if self._auto_read else "manual")
        except OSError as e:
            self.log_line(f"could not log reading: {e}", "err")
        self._refresh_trends(path)

    def _refresh_trends(self, path):
        if self.trend_cfg is None:
            return
        was_flagged = bool(self.trend_msgs)
        try:
            results, test_rec = trends.evaluate(self.trend_cfg, trends.load_readings(path),
                                                events=trends.load_events(path))
        except Exception as e:
            self.log_line(f"trend check failed: {e}", "err")
            return
        short = {"day": "24h", "week": "7d"}
        warnings = set()
        for key, r in results.items():
            d = 2 if key == "pH" else 1
            unit = f" {r['unit']}" if r["unit"] else ""
            parts = []
            for c in r["checks"]:
                name = short.get(c["id"], c["id"])
                if c["change"] is None:
                    parts.append(f"{name} n/a")
                else:
                    parts.append(f"{name} {c['change']:+.{d}f} (limit ±{c['threshold']:.{d}f})")
            lv = r["level"]
            if lv and lv["fraction"] is not None:
                parts.append(f"{lv['fraction']:.0%} of 24h {lv['side']} {lv['value']:g}{unit}")
            label, colour = {"ok": ("normal", OK), "flag": ("TEST RECOMMENDED", ERR),
                             "tested": ("recently tested", MUTED),
                             "nodata": ("building history", MUTED)}[r["status"]]
            self.cards[key].set_trend(f"{label}: " + " · ".join(parts), colour)
            self.cards[key].set_warning("\n".join(r["warnings"]))
            warnings.update(r["warnings"])
        for w in sorted(warnings - self.trend_warnings):
            self.log_line(f"sensor check: {w}", "err")
        self.trend_warnings = warnings
        self.trend_msgs = [m for r in results.values() if r["status"] == "flag" for m in r["messages"]]
        self._update_banner()
        if test_rec and not was_flagged:
            for m in self.trend_msgs:
                self.log_line(f"TREND: {m}", "err")
            self.log_line("mercury test recommended", "err")
            try:                                # keep a record even if nobody is watching
                trends.record_event(trends.EVENT_FLAG, note=" | ".join(self.trend_msgs), log_path=path)
            except OSError as e:
                self.log_line(f"could not record flag: {e}", "err")
            self._alert_sound()

    def mark_test_done(self):
        """Record a mercury test; the trend comparison restarts from now."""
        path = self._log_path()
        if not messagebox.askyesno("Mercury test", "Record that a mercury test was done now?\n\n"
                                   "Change flags stay quiet until a fresh window of readings comes in; "
                                   "the warm/acidic-water flag asks again after "
                                   "a couple of weeks if conditions continue.", parent=self):
            return
        self._log_event(trends.EVENT_HG_TEST, "mercury test")

    def mark_calibrated(self):
        """Record a pH probe calibration so its jump is not mistaken for a lake change."""
        if not messagebox.askyesno("pH calibration", "Record that the pH probe was calibrated now?\n\n"
                                   "pH comparisons will restart from this moment so the "
                                   "calibration jump is not flagged.", parent=self):
            return
        self._log_event(trends.EVENT_PH_CAL, "pH calibration")

    def _log_event(self, kind, name):
        path = self._log_path()
        try:
            trends.record_event(kind, log_path=path)
        except OSError as e:
            self.log_line(f"could not record {name}: {e}", "err")
            return
        self.log_line(f"{name} recorded ({trends.events_file(path).name})", "tx")
        self._refresh_trends(path)

    def _apply_limits(self):
        """Refresh card notes after limits change (re-checks the last reading if there is one)."""
        for key, card in self.cards.items():
            card.set_limit_fields(self.limits.get(key, {}))
        if self.last_data:
            self._check_alerts(self.last_data)
        else:
            for key, _, unit, _, _ in FIELDS:
                self.cards[key].set_alert(None, self._limit_text(key, unit))

    def set_card_limits(self, key, lo_text, hi_text):
        """A card's Min/Max boxes were edited. Returns an error message, or None when saved."""
        try:
            lo, hi = parse_limit(lo_text), parse_limit(hi_text)
        except ValueError as e:
            return str(e)
        if lo is not None and hi is not None and lo > hi:
            return "min is greater than max"
        current = self.limits.get(key, {})
        if (lo, hi) == (current.get("min"), current.get("max")) or (lo is None and hi is None and not current):
            return None                                 # nothing changed
        if lo is None and hi is None:
            self.limits.pop(key, None)
        else:
            self.limits[key] = {"min": lo, "max": hi}
        try:
            save_limits(self.limits)
        except OSError as e:
            self.log_line(f"could not save limits: {e}", "err")
        title = next(f[1] for f in FIELDS if f[0] == key)
        self.log_line(f"{title} limits: min {fmt_num(lo) if lo is not None else '-'}, "
                      f"max {fmt_num(hi) if hi is not None else '-'}", "tx")
        self._apply_limits()
        return None

    def _alert_sound(self):
        try:
            import winsound
            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        except Exception:
            self.bell()

    def open_alerts(self):
        if self._dlg and self._dlg.winfo_exists():
            self._dlg.lift()
            return
        d = tk.Toplevel(self, bg=BG, padx=24, pady=18)
        self._dlg = d
        d.title("Alert limits")
        d.transient(self)
        d.resizable(False, False)

        tk.Label(d, text="Alert limits", bg=BG, fg=TEXT,
                 font=("Segoe UI", 15, "bold")).grid(row=0, column=0, columnspan=4, sticky="w")
        tk.Label(d, text="Alert when a reading is below Min or above Max. Leave blank for no limit.",
                 bg=BG, fg=MUTED, font=("Segoe UI", 9)).grid(row=1, column=0, columnspan=4,
                                                            sticky="w", pady=(2, 12))
        for col, h in enumerate(["SENSOR", "MIN", "MAX"]):
            tk.Label(d, text=h, bg=BG, fg=MUTED, font=("Segoe UI", 9, "bold")).grid(
                row=2, column=col, sticky="w" if col == 0 else "", padx=6)

        entries = {}
        for i, (key, title, unit, _, colour) in enumerate(FIELDS, start=3):
            name = tk.Frame(d, bg=BG)
            name.grid(row=i, column=0, sticky="w", pady=4)
            tk.Label(name, text="●", bg=BG, fg=colour, font=("Segoe UI", 10)).pack(side="left")
            tk.Label(name, text=title, bg=BG, fg=TEXT, font=("Segoe UI", 10)).pack(side="left", padx=4)
            lim = self.limits.get(key, {})
            pair = []
            for col, which in ((1, "min"), (2, "max")):
                v = tk.StringVar(value="" if lim.get(which) is None else fmt_num(lim[which]))
                tk.Entry(d, textvariable=v, width=10, bg=CARD, fg=TEXT, insertbackground=TEXT,
                         relief="flat", justify="center", font=("Segoe UI", 10),
                         highlightbackground=BORDER, highlightcolor=ACCENT,
                         highlightthickness=1).grid(row=i, column=col, padx=6, ipady=4)
                pair.append(v)
            tk.Label(d, text=unit, bg=BG, fg=MUTED, font=("Segoe UI", 10)).grid(row=i, column=3, sticky="w")
            entries[key] = (title, *pair)

        error = tk.Label(d, text="", bg=BG, fg=ERR, font=("Segoe UI", 9))
        error.grid(row=len(FIELDS) + 3, column=0, columnspan=4, sticky="w", pady=(8, 0))

        def parse(title, s):
            s = s.strip()
            if not s:
                return None
            try:
                return float(s)
            except ValueError:
                raise ValueError(f"{title}: '{s}' is not a number")

        def save():
            new = {}
            try:
                for key, (title, lo_var, hi_var) in entries.items():
                    lo, hi = parse(title, lo_var.get()), parse(title, hi_var.get())
                    if lo is not None and hi is not None and lo > hi:
                        raise ValueError(f"{title}: min is greater than max")
                    if lo is not None or hi is not None:
                        new[key] = {"min": lo, "max": hi}
            except ValueError as e:
                error.config(text=str(e))
                return
            self.limits = new
            try:
                save_limits(new)
            except OSError as e:
                self.log_line(f"could not save limits: {e}", "err")
            self.log_line(f"alert limits updated ({len(new)} sensor(s))", "tx")
            self._apply_limits()
            d.destroy()

        def clear():
            for _, lo_var, hi_var in entries.values():
                lo_var.set("")
                hi_var.set("")

        def defaults():
            for key, (_, lo_var, hi_var) in entries.items():
                lim = DEFAULT_LIMITS.get(key, {})
                lo_var.set("" if lim.get("min") is None else fmt_num(lim["min"]))
                hi_var.set("" if lim.get("max") is None else fmt_num(lim["max"]))

        btns = tk.Frame(d, bg=BG)
        btns.grid(row=len(FIELDS) + 4, column=0, columnspan=4, sticky="ew", pady=(12, 0))
        self._button(btns, "Clear all", clear).pack(side="left")
        self._button(btns, "Defaults", defaults).pack(side="left", padx=8)
        save_btn = self._button(btns, "Save", save)
        save_btn.config(bg=ACCENT, fg="#06121c")
        save_btn.bind("<Leave>", lambda e: save_btn.config(bg=ACCENT))
        save_btn.bind("<Enter>", lambda e: save_btn.config(bg=ACCENT_HOVER))
        save_btn.pack(side="right")
        self._button(btns, "Cancel", d.destroy).pack(side="right", padx=8)
        d.bind("<Return>", lambda e: save())
        d.bind("<Escape>", lambda e: d.destroy())

    # ---------- automatic reads ----------
    def _auto_text(self):
        n = self.interval_min
        every = f"{n:g} min" if n >= 1 else f"{n * 60:g} s"
        return f"Auto {every}: {'ON' if self.auto_on else 'OFF'}"

    def toggle_auto(self):
        self.auto_on = not self.auto_on
        self.auto_btn.config(text=self._auto_text())
        self.log_line(f"automatic reads {'on' if self.auto_on else 'off'}", "tx")
        self._schedule_auto()

    def _schedule_auto(self, delay_s=None):
        """Plan the next automatic read. By default it lands on the next clock multiple of
        the interval (e.g. 14:00, 14:30) so readings line up day to day."""
        if self._auto_job:
            self.after_cancel(self._auto_job)
            self._auto_job = None
        if not self.auto_on:
            self.next_read.config(text="Auto read off")
            return
        if not self.conn:
            self.next_read.config(text="Auto read starts when connected")
            return
        now = datetime.now()
        if delay_s is None:
            self._auto_tries = 0
            period = self.interval_min * 60
            secs = now.hour * 3600 + now.minute * 60 + now.second + now.microsecond / 1e6
            delay_s = period - (secs % period)
            if delay_s < 1:
                delay_s += period
        due = now + timedelta(seconds=delay_s)
        self.next_read.config(text=f"Next auto read {due:%H:%M:%S}")
        self._auto_job = self.after(int(delay_s * 1000), self._auto_fire)

    def _auto_fire(self):
        self._auto_job = None
        if not self.conn or not self.auto_on:
            self._schedule_auto()
            return
        if self.busy:                           # a manual read is running, try again shortly
            self._schedule_auto(5)
            return
        self.on_read(auto=True)
        self.next_read.config(text="Auto read in progress…")

    def _auto_done(self, ok):
        if ok or self._auto_tries >= AUTO_RETRIES:
            if not ok:
                self.log_line(f"auto read failed after {AUTO_RETRIES} retries; "
                              "trying again at the next interval", "err")
            self._schedule_auto()
        else:
            self._auto_tries += 1
            self.log_line(f"retrying auto read in {AUTO_RETRY_S} s "
                          f"({self._auto_tries}/{AUTO_RETRIES})", "err")
            self._schedule_auto(AUTO_RETRY_S)

    def on_close(self):
        if self._auto_job:
            self.after_cancel(self._auto_job)
        if self.conn:
            self.conn.close()
        self.destroy()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", help="serial port of the base-station radio, e.g. COM5")
    ap.add_argument("--demo", action="store_true", help="use a fake buoy instead of hardware")
    ap.add_argument("--interval", type=float, default=AUTO_READ_MINUTES,
                    help=f"minutes between automatic reads (default {AUTO_READ_MINUTES})")
    args = ap.parse_args()
    if args.interval <= 0:
        ap.error("--interval must be positive")
    BuoyGUI(port=args.port, demo=args.demo, interval_min=args.interval).mainloop()


if __name__ == "__main__":
    main()