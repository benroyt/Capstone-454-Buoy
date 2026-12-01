#!/usr/bin/env python3
"""Methylmercury screening from the buoy's pH and water-temperature readings.

TREND_ALGORITHM.md walks through all of this in plain language. In short, every time a
reading arrives the whole recent history is re-checked:

  1. CLEAN   drop readings that are physically impossible, isolated spikes, and runs
             where the sensor is stuck on one value.
  2. CHANGE  last day vs the week before, and last week vs the month before. A change is
             "unusual" when it is bigger than sigma_multiplier x the normal day-to-day
             spread in the earlier window (never less than min_change).
  3. LEVEL   most of the last 24 h past a risk level (warm or acidic water).
  4. EVENTS  a recorded mercury test silences flags for a while; a recorded pH
             calibration stops the calibration jump from looking like lake change.

Any flag means a mercury test is recommended.

Usage:
    python trends.py                          # print the current status
    python trends.py --plot plots/trend.png   # plot the readings with the status
    python trends.py --simulate 45 --drift    # write fake history to data/buoy_readings_sim.csv
    python trends.py --log data/buoy_readings_sim.csv --plot plots/trend_sim.png
    python trends.py --test-done              # record that a mercury test was done now
    python trends.py --calibrated             # record that the pH probe was calibrated now
"""
import argparse
import csv
import json
import math
import random
import sys
from bisect import bisect_right
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
SETTINGS_FILE = HERE / "trend_settings.json"
DATA_DIR = HERE / "data"
LOG_FILE = DATA_DIR / "buoy_readings.csv"
DEMO_LOG_FILE = DATA_DIR / "buoy_readings_demo.csv"
SIM_LOG_FILE = DATA_DIR / "buoy_readings_sim.csv"

LOG_FIELDS = ["time", "source", "pH", "pH_V", "pH_ADC", "water_C", "air_C", "hum", "lux", "LED"]
TRACKED = ("water_C", "pH")
DAY = 86400.0

EVENT_HG_TEST = "hg_test"               # a mercury test was done
EVENT_PH_CAL = "ph_calibration"         # the pH probe was calibrated
EVENT_FLAG = "test_recommended"         # the checks recommended a mercury test (logged by the GUI)


# =====================================================================================
# settings
# =====================================================================================
def load_settings(path=SETTINGS_FILE):
    """Read trend_settings.json and check the fields the code relies on."""
    cfg = json.loads(Path(path).read_text(encoding="utf-8"))
    for key in TRACKED:
        s = cfg["sensors"][key]
        for field in ("min_change", "fallback_change"):
            missing = [c for c in cfg["comparisons"] if c not in s[field]]
            if missing:
                raise ValueError(f"{key}: no {field} for {', '.join(missing)}")
        if s.get("direction", "both") not in ("up", "down", "both"):
            raise ValueError(f"{key}: direction must be up, down or both")
        lvl = s.get("risk_level")
        if lvl and lvl.get("side") not in ("above", "below"):
            raise ValueError(f"{key}: risk_level side must be above or below")
        lo, hi = s["valid_range"]
        if lo >= hi:
            raise ValueError(f"{key}: valid_range must be [low, high]")
    return cfg


# =====================================================================================
# reading log (data/buoy_readings.csv)
# =====================================================================================
def append_reading(data, when=None, path=LOG_FILE, source=""):
    """Append one parsed reading (dict of strings, as the GUI has it) to the CSV log.

    time is the local date and time of the reading; source is 'auto' or 'manual'.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    new_file = not path.exists() or path.stat().st_size == 0
    fields = LOG_FIELDS
    if not new_file:                            # keep the columns of an existing log
        with path.open(newline="", encoding="utf-8") as f:
            fields = next(csv.reader(f), None) or LOG_FIELDS
    row = {k: data.get(k, "") for k in LOG_FIELDS}
    row["time"] = (when or datetime.now()).isoformat(timespec="seconds")
    row["source"] = source
    with path.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        if new_file:
            w.writeheader()
        w.writerow(row)


def load_readings(path=LOG_FILE):
    """All logged rows as dicts with 'time' parsed to datetime, oldest first."""
    path = Path(path)
    if not path.exists():
        return []
    rows = []
    with path.open(newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            try:
                row["time"] = datetime.fromisoformat(row["time"])
            except (KeyError, TypeError, ValueError):
                continue
            rows.append(row)
    rows.sort(key=lambda r: r["time"])
    return rows


def _num(x):
    """'4.12' -> 4.12; '', 'ERR', None, nan -> None."""
    if x is None or x == "":
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


# =====================================================================================
# events (mercury tests, pH calibrations) - data/buoy_readings_events.csv
# =====================================================================================
def events_file(log_path=LOG_FILE):
    log_path = Path(log_path)
    return log_path.with_name(log_path.stem + "_events.csv")


def record_event(kind, when=None, note="", log_path=LOG_FILE):
    path = events_file(log_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    new_file = not path.exists() or path.stat().st_size == 0
    with path.open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new_file:
            w.writerow(["time", "event", "note"])
        w.writerow([(when or datetime.now()).isoformat(timespec="seconds"), kind, note])


def load_events(log_path=LOG_FILE):
    """{event kind: [datetime, ...] oldest first}."""
    path = events_file(log_path)
    out = {}
    if not path.exists():
        return out
    with path.open(newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            try:
                out.setdefault(row["event"], []).append(datetime.fromisoformat(row["time"]))
            except (KeyError, TypeError, ValueError):
                continue
    for times in out.values():
        times.sort()
    return out


def last_event(events, kind, now):
    """Most recent event of this kind at or before `now`, or None."""
    times = (events or {}).get(kind, [])
    i = bisect_right(times, now)
    return times[i - 1] if i else None


# =====================================================================================
# step 1: clean
# =====================================================================================
def clean(rows, key, s, start=None, end=None):
    """Split one sensor's readings in (start, end] into good and rejected.

    Returns (good, rejected): good = [(time, value)], rejected = [(time, value, reason)].
    Reasons: 'out of range' (outside valid_range), 'stuck' (the same value
    stuck_readings times in a row), 'spike' (one reading that jumps more than
    spike_limit away from both neighbours while the neighbours agree with each other).
    The newest reading has no next neighbour yet, so it can't be called a spike until
    the following reading arrives.
    """
    lo, hi = s["valid_range"]
    pts, rejected = [], []
    for r in rows:
        t = r["time"]
        if (start and t <= start) or (end and t > end):
            continue
        v = _num(r.get(key))
        if v is None:
            continue                            # ERR / missing: not a reading at all
        if not lo <= v <= hi:
            rejected.append((t, v, "out of range"))
        else:
            pts.append((t, v))

    bad = [None] * len(pts)

    n_stuck = s.get("stuck_readings")
    if n_stuck:
        i = 0
        while i < len(pts):
            j = i
            while j + 1 < len(pts) and pts[j + 1][1] == pts[i][1]:
                j += 1
            if j - i + 1 >= n_stuck:
                for k in range(i, j + 1):
                    bad[k] = "stuck"
            i = j + 1

    lim = s.get("spike_limit")
    if lim:
        gap = timedelta(hours=s.get("spike_max_gap_hours", 3))
        for i in range(1, len(pts) - 1):
            if bad[i]:
                continue
            (tp, vp), (t, v), (tn, vn) = pts[i - 1], pts[i], pts[i + 1]
            if t - tp > gap or tn - t > gap:
                continue                        # neighbours too far away to judge
            if abs(v - vp) > lim and abs(v - vn) > lim and abs(vn - vp) <= lim:
                bad[i] = "spike"

    good = []
    for p, b in zip(pts, bad):
        if b:
            rejected.append((p[0], p[1], b))
        else:
            good.append(p)
    rejected.sort(key=lambda x: x[0])
    return good, rejected


def _window(pts, times, start, end):
    """Readings with start < time <= end (pts sorted by time, times = their times)."""
    return pts[bisect_right(times, start):bisect_right(times, end)]


def _mean(pts):
    return sum(v for _, v in pts) / len(pts)


def daily_sigma(pts, end, min_per_day, min_days):
    """Spread (standard deviation) of the 24-hour averages in a window that ends at `end`.

    The window is cut into 24 h blocks counting back from `end`, so each block covers a
    whole day-night cycle. Blocks with fewer than min_per_day readings are skipped.
    Returns (sigma, number of blocks used); sigma is None with fewer than min_days blocks.
    """
    blocks = {}
    for t, v in pts:
        blocks.setdefault(int((end - t).total_seconds() // DAY), []).append(v)
    means = [sum(b) / len(b) for b in blocks.values() if len(b) >= min_per_day]
    if len(means) < max(2, min_days):
        return None, len(means)
    m = sum(means) / len(means)
    return math.sqrt(sum((x - m) ** 2 for x in means) / (len(means) - 1)), len(means)


def _fmt(v, unit, d, sign=False):
    return f"{v:{'+' if sign else ''}.{d}f}{(' ' + unit) if unit else ''}"


def _dec(key):
    return 2 if key == "pH" else 1


# =====================================================================================
# step 2: change checks
# =====================================================================================
def compare(cfg, key, comp_id, pts, times, now, tested=None, calibrated=None):
    """Recent-window average vs baseline-window average for one sensor.

    status: 'ok' | 'flag' | 'nodata' | 'tested'.
    """
    s = cfg["sensors"][key]
    c = cfg["comparisons"][comp_id]
    d = _dec(key)
    recent_start = now - timedelta(days=c["recent_days"])
    base_start = recent_start - timedelta(days=c["baseline_days"])
    out = {"id": comp_id, "label": c["label"], "status": "nodata", "recent_mean": None,
           "baseline_mean": None, "change": None, "threshold": None,
           "basis": None, "sigma": None, "n_recent": 0, "n_baseline": 0, "risk": False,
           "message": None, "note": None}

    # A pH calibration shifts the readings. Only compare readings taken after it.
    r_start = recent_start
    if calibrated and s.get("reset_on_calibration") and calibrated > base_start:
        base_start = min(calibrated, recent_start)
        r_start = max(recent_start, calibrated)
        out["note"] = f"recalibrated {calibrated:%b %d %H:%M}"

    recent = _window(pts, times, r_start, now)
    base = _window(pts, times, base_start, recent_start)
    out["n_recent"], out["n_baseline"] = len(recent), len(base)
    if len(recent) < cfg["min_recent_readings"] or len(base) < cfg["min_baseline_readings"]:
        return out

    r_mean, b_mean = _mean(recent), _mean(base)
    change = r_mean - b_mean
    # the spread is only trusted once the baseline covers enough of its window; with a short
    # baseline a steady seasonal trend looks like a jump (see TREND_ALGORITHM.md)
    need_days = max(cfg["min_baseline_days"],
                    math.ceil(c["baseline_days"] * cfg.get("min_baseline_coverage", 0.5)))
    sigma, _ = daily_sigma(base, recent_start, cfg["min_readings_per_day"], need_days)
    k = cfg["sigma_multiplier"]
    floor = s["min_change"][comp_id]
    if sigma is None:
        threshold, basis = s["fallback_change"][comp_id], "fixed (not enough full days yet)"
    elif k * sigma >= floor:
        threshold, basis = k * sigma, f"{k:g} x normal spread {sigma:.{d + 1}f}"
    else:
        threshold, basis = floor, "minimum change"
    out.update(recent_mean=r_mean, baseline_mean=b_mean, change=change,
               threshold=threshold, basis=basis, sigma=sigma)

    if tested and tested > recent_start:
        out["status"] = "tested"                # tested since this window began
        return out

    direction = s.get("direction", "both")
    unusual = ((direction in ("up", "both") and change > threshold) or
               (direction in ("down", "both") and change < -threshold))
    out["status"] = "flag" if unusual else "ok"
    if unusual:
        risk_dir = s.get("risk_direction", direction)
        out["risk"] = (risk_dir == "up" and change > 0) or (risk_dir == "down" and change < 0)
        word = "rose" if change > 0 else "fell"
        msg = (f"{s['label']} {word} {_fmt(abs(change), s['unit'], d)} ({c['label']}: "
               f"{_fmt(b_mean, s['unit'], d)} → {_fmt(r_mean, s['unit'], d)}; "
               f"limit {threshold:.{d}f} = {basis})")
        if out["risk"]:
            msg += f", {s.get('risk_note', 'methylation risk')}"
        out["message"] = msg
    return out


# =====================================================================================
# step 3: level check
# =====================================================================================
def level_check(cfg, key, pts, times, now, tested=None):
    """Has most of the last window_hours been past the risk level?

    status: 'ok' | 'flag' | 'nodata' | 'tested'; None if the sensor has no risk_level.
    """
    s = cfg["sensors"][key]
    lvl = s.get("risk_level")
    if not lvl:
        return None
    d = _dec(key)
    hours = lvl["window_hours"]
    recent = _window(pts, times, now - timedelta(hours=hours), now)
    out = {"id": "level", "label": f"last {hours:g} h vs risk level", "status": "nodata",
           "value": lvl["value"], "side": lvl["side"], "fraction": None, "n": len(recent),
           "risk": False, "message": None}
    if len(recent) < lvl.get("min_readings", 12):
        return out
    if lvl["side"] == "above":
        beyond = sum(1 for _, v in recent if v >= lvl["value"])
    else:
        beyond = sum(1 for _, v in recent if v <= lvl["value"])
    out["fraction"] = beyond / len(recent)
    if out["fraction"] < lvl["fraction"]:
        out["status"] = "ok"
        return out
    if tested and tested > now - timedelta(days=lvl["retest_days"]):
        out["status"] = "tested"                # tested recently; ask again after retest_days
        return out
    out["status"] = "flag"
    out["risk"] = True
    out["message"] = (f"{s['label']} has been {lvl['side']} {_fmt(lvl['value'], s['unit'], d)} for "
                      f"{out['fraction']:.0%} of the last {hours:g} h "
                      f"({s.get('risk_note', 'methylation risk')})")
    return out


# =====================================================================================
# putting it together
# =====================================================================================
def evaluate_sensor(cfg, key, rows, now=None, events=None):
    now = now or datetime.now()
    s = cfg["sensors"][key]
    tested = last_event(events, EVENT_HG_TEST, now)
    calibrated = last_event(events, EVENT_PH_CAL, now) if s.get("reset_on_calibration") else None

    longest = max(c["recent_days"] + c["baseline_days"] for c in cfg["comparisons"].values())
    pts, rejected = clean(rows, key, s, now - timedelta(days=longest + 1), now)
    times = [t for t, _ in pts]

    checks = [compare(cfg, key, cid, pts, times, now, tested, calibrated) for cid in cfg["comparisons"]]
    level = level_check(cfg, key, pts, times, now, tested)
    all_checks = checks + ([level] if level else [])

    # warnings: things to look at that are not a reason for a mercury test
    warnings = []
    day_ago = now - timedelta(days=1)
    last_day = Counter(reason for t, _, reason in rejected if t > day_ago)
    if last_day["stuck"]:
        warnings.append(f"{s['label']} sensor looks stuck ({last_day['stuck']} identical readings "
                        f"in the last 24 h were ignored)")
    if last_day["out of range"] >= 3:
        warnings.append(f"{s['label']} gave {last_day['out of range']} impossible readings in the "
                        f"last 24 h; check the sensor")
    remind = s.get("calibration_reminder_days")
    if remind:
        if calibrated is None:
            warnings.append(f"{s['label']} calibration not recorded yet; press 'pH calibrated' "
                            f"after calibrating")
        elif now - calibrated > timedelta(days=remind):
            warnings.append(f"{s['label']} probe calibration due (last {calibrated:%b %d}, "
                            f"{(now - calibrated).days} days ago)")

    statuses = {c["status"] for c in all_checks}
    status = next((st for st in ("flag", "ok", "tested") if st in statuses), "nodata")
    return {"key": key, "label": s["label"], "unit": s["unit"], "status": status,
            "checks": checks, "level": level,
            "messages": [c["message"] for c in all_checks if c["message"]],
            "risk": any(c["risk"] for c in all_checks),
            "rejected": Counter(reason for _, _, reason in rejected),
            "warnings": warnings}


def evaluate(cfg, rows, now=None, events=None):
    """({sensor key: result}, mercury_test_recommended)."""
    now = now or datetime.now()
    results = {k: evaluate_sensor(cfg, k, rows, now, events) for k in TRACKED}
    return results, any(r["status"] == "flag" for r in results.values())


# =====================================================================================
# simulation (for trying the CLI without a lake; test_scenarios.py does the real testing)
# =====================================================================================
def simulate(days, drift=False, every_hours=0.5, path=SIM_LOG_FILE, seed=1):
    """Write fake readings for the last `days` days: slow autumn cooling, a daily cycle and
    noise. With drift, the last 4 days warm up and acidify quickly."""
    rng = random.Random(seed)
    now = datetime.now().replace(microsecond=0)
    t = now - timedelta(days=days)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if events_file(path).exists():              # start fresh: no old events
        events_file(path).unlink()
    rows = []
    while t <= now:
        days_left = (now - t).total_seconds() / DAY
        hour_angle = 2 * math.pi * (t.hour + t.minute / 60) / 24
        temp = 4.0 + 0.05 * days_left + 0.3 * math.sin(hour_angle - 2) + rng.gauss(0, 0.25)
        ph = 7.2 + rng.gauss(0, 0.04)
        if drift and days_left < 4:
            temp += 0.8 * (4 - days_left)       # +0.8 °C/day
            ph -= 0.07 * (4 - days_left)        # -0.07 pH/day
        rows.append({"time": t.isoformat(timespec="seconds"), "source": "sim",
                     "pH": f"{ph:.4f}", "water_C": f"{temp:.2f}"})
        t += timedelta(hours=every_hours)
    with path.open("w", newline="", encoding="utf-8") as f:   # one write, not one per row
        w = csv.DictWriter(f, fieldnames=LOG_FIELDS, restval="")
        w.writeheader()
        w.writerows(rows)
    return path


# =====================================================================================
# plot
# =====================================================================================
def plot(cfg, rows, out_path, days=45, events=None):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.dates as mdates

    # same palette/surfaces as plot_results.py
    BLUE, ERRC = "#2a78d6", "#e34948"
    SURFACE, INK, INK2, MUTED, GRID, BAND = "#fcfcfb", "#0b0b0b", "#52514e", "#9a9893", "#e3e2de", "#ecebe7"
    plt.rcParams.update({
        "figure.facecolor": SURFACE, "axes.facecolor": SURFACE, "savefig.facecolor": SURFACE,
        "text.color": INK, "axes.labelcolor": INK2, "xtick.color": INK2, "ytick.color": INK2,
        "axes.edgecolor": GRID, "axes.grid": True, "grid.color": GRID, "grid.linewidth": 0.8,
        "axes.spines.top": False, "axes.spines.right": False, "font.size": 11,
        "axes.titlesize": 13, "axes.titleweight": "bold", "axes.titlelocation": "left",
    })

    end = max([r["time"] for r in rows], default=datetime.now())
    start = end - timedelta(days=days)
    if rows and rows[0]["time"] - timedelta(days=1) > start:
        start = rows[0]["time"] - timedelta(days=1)
    results, test_rec = evaluate(cfg, rows, now=end, events=events)
    fig, axes = plt.subplots(len(TRACKED), 1, figsize=(11, 3.9 * len(TRACKED)), sharex=True)

    for ax, key in zip(axes, TRACKED):
        s = cfg["sensors"][key]
        d = _dec(key)
        ax.axvspan(end - timedelta(days=7), end, color=BAND, linewidth=0, label="last 7 days")
        good, rejected = clean(rows, key, s, start, end)
        if good:
            ax.plot([p[0] for p in good], [p[1] for p in good], color=BLUE, linewidth=0,
                    marker="o", markersize=3, label="reading")
            by_day = {}
            for t, v in good:
                by_day.setdefault(t.date(), []).append(v)
            days_sorted = sorted(by_day)
            ax.plot([datetime.combine(dd, datetime.min.time()) + timedelta(hours=12) for dd in days_sorted],
                    [sum(by_day[dd]) / len(by_day[dd]) for dd in days_sorted],
                    color=INK2, linewidth=2, label="daily average")
        lo, hi = s["valid_range"]
        shown = [(t, v) for t, v, _ in rejected if lo <= v <= hi]   # off-scale ones would flatten the plot
        if shown:
            ax.plot([p[0] for p in shown], [p[1] for p in shown], color=MUTED, linewidth=0,
                    marker="x", markersize=6, label="ignored (spike/stuck)")
        # risk level: only drawn when it is near the data, so it doesn't squash the readings
        lvl = s.get("risk_level")
        if lvl and good:
            vals = [v for _, v in good]
            span = max(vals) - min(vals) or 1
            if min(vals) - span <= lvl["value"] <= max(vals) + span:
                ax.axhline(lvl["value"], color=ERRC, linewidth=1, linestyle=":",
                           label=f"risk level {lvl['value']:g}")
        styles = {EVENT_FLAG: ("test recommended", ":", ERRC), EVENT_HG_TEST: ("Hg test", "-", INK2),
                  EVENT_PH_CAL: ("pH calibration", "--", INK2)}
        for kind, (name, ls, colour) in styles.items():
            if kind == EVENT_PH_CAL and not s.get("reset_on_calibration"):
                continue
            first = True
            for t in (events or {}).get(kind, []):
                if start <= t <= end:
                    ax.axvline(t, color=colour, linewidth=1, linestyle=ls, label=name if first else None)
                    first = False
        r = results[key]
        tag = {"ok": "normal", "flag": "MERCURY TEST RECOMMENDED", "nodata": "not enough history",
               "tested": "recently tested"}[r["status"]]
        unit = f" ({s['unit']})" if s["unit"] else ""
        ax.set_title(f"{s['label']}{unit}: {tag}", color=ERRC if r["status"] == "flag" else INK, pad=22)
        parts = [f"{c['label']}: {c['change']:+.{d}f} (limit ±{c['threshold']:.{d}f})"
                 for c in r["checks"] if c["change"] is not None]
        if parts:
            ax.text(0, 1.02, "   ·   ".join(parts), transform=ax.transAxes, fontsize=9,
                    color=INK2, va="bottom")
        ax.legend(loc="lower left", frameon=False, fontsize=9, ncol=4)

    axes[-1].xaxis.set_major_formatter(mdates.DateFormatter("%b %d"))
    fig.suptitle("Methylmercury indicators" + ("  ·  mercury test recommended" if test_rec else ""),
                 x=0.01, ha="left", fontsize=14, fontweight="bold", color=ERRC if test_rec else INK)
    fig.tight_layout()
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=150)
    plt.close(fig)


# =====================================================================================
# command line
# =====================================================================================
def print_report(results, test_rec, events, now):
    tested = last_event(events, EVENT_HG_TEST, now)
    if tested:
        print(f"(last mercury test {tested:%Y-%m-%d %H:%M})")
    for r in results.values():
        d = _dec(r["key"])
        print(f"{r['label']:<11} {r['status'].upper()}")
        for c in r["checks"]:
            if c["change"] is None:
                why = c["note"] or "not enough history"
                print(f"    {c['label']:<28} {why} ({c['n_recent']} recent / {c['n_baseline']} baseline readings)")
            else:
                print(f"    {c['label']:<28} {c['baseline_mean']:.{d}f} -> {c['recent_mean']:.{d}f} "
                      f"({c['change']:+.{d}f}, limit ±{c['threshold']:.{d}f} [{c['basis']}])  {c['status']}")
        lv = r["level"]
        if lv:
            frac = "n/a" if lv["fraction"] is None else f"{lv['fraction']:.0%}"
            print(f"    {lv['label']:<28} {frac} of readings {lv['side']} {lv['value']:g}  {lv['status']}")
        if r["rejected"]:
            print("    ignored readings: " + ", ".join(f"{n} {why}" for why, n in r["rejected"].items()))
        for m in r["messages"]:
            print(f"    ! {m}")
        for w in r["warnings"]:
            print(f"    ~ {w}")
    print("\nMERCURY TEST RECOMMENDED" if test_rec else "\nNo mercury test needed yet")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--log", type=Path, default=LOG_FILE, help="readings CSV (default data/buoy_readings.csv)")
    ap.add_argument("--plot", type=Path, help="save a plot of the readings to this PNG")
    ap.add_argument("--days", type=int, default=45, help="days shown on the plot (default 45)")
    ap.add_argument("--simulate", type=int, metavar="DAYS", help="write DAYS of fake readings to --log "
                    "(defaults to data/buoy_readings_sim.csv, never the real log)")
    ap.add_argument("--drift", action="store_true", help="with --simulate: add a fast warm/acidic change at the end")
    ap.add_argument("--test-done", action="store_true", help="record a mercury test now")
    ap.add_argument("--calibrated", action="store_true", help="record a pH probe calibration now")
    args = ap.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8")       # ± and ° on the Windows console
    except (AttributeError, ValueError):
        pass

    cfg = load_settings()
    if args.simulate:
        if args.log == LOG_FILE:
            args.log = SIM_LOG_FILE
        print(f"wrote {simulate(args.simulate, args.drift, path=args.log)}")
    if args.test_done:
        record_event(EVENT_HG_TEST, log_path=args.log)
        print("recorded a mercury test")
    if args.calibrated:
        record_event(EVENT_PH_CAL, log_path=args.log)
        print("recorded a pH calibration")

    rows = load_readings(args.log)
    events = load_events(args.log)
    now = max([r["time"] for r in rows] + [datetime.now()])
    results, test_rec = evaluate(cfg, rows, now=now, events=events)
    print_report(results, test_rec, events, now)
    if args.plot:
        plot(cfg, rows, args.plot, days=args.days, events=events)
        print(f"plot saved to {args.plot}")


if __name__ == "__main__":
    main()
