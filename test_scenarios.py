#!/usr/bin/env python3
"""Check the trend logic (trends.py) against simulated lake scenarios.

Each scenario builds 60 days of fake 30-minute readings, then replays them the way the
GUI would see them: every 6 hours the checks run on the data received so far. When
a mercury test is recommended, the simulated operator does the test right away
(records an Hg test event), the same as a real user pressing "Hg test done".

Reported per scenario:
  tests       how many mercury tests were recommended
  false       recommendations before the real change started (or any, if there is none)
  delay       time from the start of the real change to the first recommendation
  ignored     readings thrown out by the cleaning step
  PASS/FAIL   against what that scenario should do

Usage:
    python test_scenarios.py            # all scenarios
    python test_scenarios.py --plots plots/scenarios   # also save one plot per scenario
"""
import argparse
import math
import random
import sys
from bisect import bisect_right
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

import trends

START = datetime(2026, 1, 1)
STEP = timedelta(minutes=30)                    # buoy reading interval
EVAL_EVERY = timedelta(hours=6)                 # how often the replay runs the checks
DAYS = 60

PH_SLOPE, PH_OFFSET = -0.1708, 5.4627            # same calibration curve as buoy_gui.py


def quantize_temp(c):
    return round(c / 0.0625) * 0.0625            # DS18B20 resolution


def quantize_ph(ph):
    adc = round((PH_SLOPE * ph + PH_OFFSET) * 1023 / 5)    # 10-bit ADC on the pH voltage
    return (adc * 5 / 1023 - PH_OFFSET) / PH_SLOPE


def ramp(base, rate, start_day, length_days=None):
    """base until start_day, then changing by `rate` per day (for length_days, then holding)."""
    def f(day):
        dt = max(0.0, day - start_day)
        if length_days is not None:
            dt = min(dt, length_days)
        return base + rate * dt
    return f


def make_rows(temp_fn, ph_fn, seed, glitch=None):
    rng = random.Random(seed)
    rows, t = [], START
    while t < START + timedelta(days=DAYS):
        day = (t - START).total_seconds() / 86400
        diurnal = 0.3 * math.sin(2 * math.pi * (t.hour + t.minute / 60) / 24 - 2)
        temp = quantize_temp(temp_fn(day) + diurnal + rng.gauss(0, 0.15))
        ph = quantize_ph(ph_fn(day) + rng.gauss(0, 0.03))
        rows.append({"time": t, "water_C": temp, "pH": ph})
        t += STEP
    if glitch:
        glitch(rows, rng)
    return rows


def sensor_glitches(rows, rng):
    """Random spikes, DS18B20 power-on 85 °C readings, and a 30 h stuck temperature."""
    for i in range(1, len(rows) - 1):
        x = rng.random()
        if x < 0.01:
            rows[i]["water_C"] += rng.choice((-1, 1)) * 5
        elif x < 0.02:
            rows[i]["pH"] += rng.choice((-1, 1)) * 1.5
        elif x < 0.025:
            rows[i]["water_C"] = 85.0
    stuck_from = 30 * 48
    for i in range(stuck_from, stuck_from + 60):
        rows[i]["water_C"] = rows[stuck_from]["water_C"]


SCENARIOS = [
    # name, temp_fn, ph_fn, events [(day, kind)], change_start_day, expect_flag, max_delay_days, glitch, note
    dict(name="Stable winter lake (noise only)",
         temp=ramp(4.0, 0, 0), ph=ramp(7.2, 0, 0), expect=False),
    dict(name="Normal spring warm-up (2 -> 14 °C)",
         temp=ramp(2.0, 0.2, 0), ph=ramp(7.1, 0.004, 0), expect=False),
    dict(name="Normal autumn cool-down (14 -> 4 °C)",
         temp=ramp(14.0, -0.17, 0), ph=ramp(7.4, -0.003, 0), expect=False),
    dict(name="Sudden warming (+0.8 °C/day, 4 days)",
         temp=ramp(4.0, 0.8, 45, 4), ph=ramp(7.2, 0, 0), start=45, expect=True, max_delay=3),
    dict(name="Sudden pH drop (-0.07/day, 4 days)",
         temp=ramp(4.0, 0, 0), ph=ramp(7.2, -0.07, 45, 4), start=45, expect=True, max_delay=3),
    dict(name="Warm summer (22 °C all along)",
         temp=ramp(22.0, 0, 0), ph=ramp(7.6, 0, 0), start=0, expect=True, max_delay=1),
    dict(name="Sensor glitches on a stable lake",
         temp=ramp(4.0, 0, 0), ph=ramp(7.2, 0, 0), glitch=sensor_glitches, expect=False),
    dict(name="pH recalibration jump, calibration logged",
         temp=ramp(4.0, 0, 0), ph=lambda d: 7.2 - 0.005 * d + (0.25 if d >= 40 else 0),
         events=[(0, trends.EVENT_PH_CAL), (40, trends.EVENT_PH_CAL)], expect=False),
    dict(name="pH recalibration jump, NOT logged",
         temp=ramp(4.0, 0, 0), ph=lambda d: 7.2 - 0.005 * d + (0.25 if d >= 40 else 0),
         events=[(0, trends.EVENT_PH_CAL)], expect=True, start=40, max_delay=2,
         note="shows why calibrations must be logged"),
    dict(name="Slow pH probe drift (-0.01/day)",
         temp=ramp(4.0, 0, 0), ph=ramp(7.2, -0.01, 0), expect=False,
         note="known limitation: slow drift is not flagged; calibration reminders cover it"),
]


def run(cfg, sc, seed):
    rows = make_rows(sc["temp"], sc["ph"], seed, sc.get("glitch"))
    times = [r["time"] for r in rows]
    events = {}
    for day, kind in sc.get("events", []):
        events.setdefault(kind, []).append(START + timedelta(days=day))
    longest = max(c["recent_days"] + c["baseline_days"] for c in cfg["comparisons"].values()) + 2

    recs, checks_hit, warn_kinds = [], Counter(), set()
    now = START + EVAL_EVERY
    end = START + timedelta(days=DAYS)
    while now <= end:
        lo = bisect_right(times, now - timedelta(days=longest))
        hi = bisect_right(times, now)
        results, test_rec = trends.evaluate(cfg, rows[lo:hi], now=now, events=events)
        for r in results.values():
            for w in r["warnings"]:
                warn_kinds.add(w.split(" (")[0].split(";")[0])
        if test_rec:
            recs.append(now)
            for r in results.values():
                for c in r["checks"] + ([r["level"]] if r["level"] else []):
                    if c["status"] == "flag":
                        checks_hit[f"{r['label']} {c['id']}"] += 1
            events.setdefault(trends.EVENT_HG_TEST, []).append(now)    # operator tests right away
            events[trends.EVENT_HG_TEST].sort()
        now += EVAL_EVERY

    final, _ = trends.evaluate(cfg, rows, now=end, events=events)
    ignored = sum(sum(r["rejected"].values()) for r in final.values())

    start = sc.get("start")
    change_at = START + timedelta(days=start) if start is not None else None
    false = [t for t in recs if change_at is None or t < change_at]
    after = [t for t in recs if change_at is not None and t >= change_at]
    delay = (after[0] - change_at).total_seconds() / 86400 if after else None

    if sc["expect"]:
        ok = not false and delay is not None and delay <= sc.get("max_delay", 99)
    else:
        ok = not recs
    return dict(tests=len(recs), false=len(false), delay=delay, ignored=ignored, ok=ok,
                checks=checks_hit, warnings=sorted(warn_kinds), rows=rows, events=events)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--plots", type=Path, help="folder to save one plot per scenario")
    ap.add_argument("--seeds", type=int, default=3, help="random seeds per scenario (default 3)")
    args = ap.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    cfg = trends.load_settings()

    print(f"{'scenario':<44} {'expect':<7} {'tests':>5} {'false':>5} {'delay':>8} {'ignored':>7}  result")
    print("-" * 92)
    all_ok = True
    for i, sc in enumerate(SCENARIOS):
        outs = [run(cfg, sc, seed) for seed in range(1, args.seeds + 1)]
        ok = all(o["ok"] for o in outs)
        all_ok &= ok
        delays = [o["delay"] for o in outs if o["delay"] is not None]
        delay = f"{max(delays):.1f} d" if delays else "-"
        print(f"{sc['name']:<44} {'flag' if sc['expect'] else 'quiet':<7} "
              f"{max(o['tests'] for o in outs):>5} {max(o['false'] for o in outs):>5} {delay:>8} "
              f"{max(o['ignored'] for o in outs):>7}  {'PASS' if ok else 'FAIL'}")
        hit = sum((o["checks"] for o in outs), Counter())
        if hit:
            print(f"{'':<4}flagged by: " + ", ".join(f"{k}" for k in hit))
        warns = sorted({w for o in outs for w in o["warnings"]} - {"pH calibration not recorded yet"})
        if warns:
            print(f"{'':<4}warnings: " + "; ".join(warns))
        if sc.get("note"):
            print(f"{'':<4}note: {sc['note']}")
        if args.plots:
            o = outs[0]
            trends.plot(cfg, o["rows"], args.plots / f"{i + 1:02d}.png", days=DAYS, events=o["events"])
    print("-" * 92)
    print(f"(worst case over {args.seeds} random seeds; delay = time from the real change to the first flag)")
    print("ALL PASS" if all_ok else "SOME SCENARIOS FAILED")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
