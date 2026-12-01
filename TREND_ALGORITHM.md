# How the methylmercury trend checks work

The buoy can't measure mercury. It measures two things that affect how fast bacteria turn
mercury into **methylmercury**, the toxic form that builds up in fish:

- **Water temperature.** Warmer water means faster methylation.
- **pH.** More acidic water (lower pH) generally means more methylation.

The software watches these two readings and says **"mercury test recommended"** when they
look like conditions for methylation have changed or become favourable. It is a
**screening tool**: it tells you *when to go and test*. It can't tell you how much
methylmercury there is. Other drivers (low oxygen near the bottom, sulfate, dissolved
organic carbon) are not measured.

---

## The files

| File | What it is |
|---|---|
| `buoy_gui.py` | The base-station GUI. Reads the buoy every 30 min, saves each reading, runs the checks, shows the results. |
| `trends.py` | All the checking logic (this document describes it). Can also be run on its own. |
| `trend_settings.json` | Every threshold and window length. **Tune the numbers here, not in the code.** |
| `test_scenarios.py` | Runs the checks over simulated lake situations to show they behave correctly. |
| `data/buoy_readings.csv` | Every reading: date/time, auto or manual, and the sensor values. |
| `data/buoy_readings_events.csv` | Logged events: mercury tests, pH calibrations, and every time a test was recommended. |

---

## Overview

Every 30 minutes:

```
 buoy ──"read"──► GUI ──► append row to buoy_readings.csv
                          │
                          ▼
            run the checks on the stored history
                          │
   ┌──────────────────────┼──────────────────────────┐
   ▼                      ▼                          ▼
 STEP 1  CLEAN       STEP 2  CHANGE             STEP 3  LEVEL
 throw out bad       is the last day / week     has the water been
 readings            unusually different from   warm or acidic for
                     the time before it?        most of the last day?
   └──────────────────────┼──────────────────────────┘
                          ▼
            STEP 4  EVENTS: tested recently? pH just calibrated?
                          ▼
           any flag left?  ──yes──►  "Mercury test recommended"
                                     (banner, sound, logged to events file)
```

The checks don't keep a running state. Each time, they look back over the saved
history (the last ~36 days) and work everything out from scratch, so restarting the GUI
loses nothing.

---

## Step 0: collecting the data

- While the GUI is connected, it sends `read` to the buoy at **:00 and :30 past every
  hour**. Using the same clock times every day means each day's readings line up with
  the previous days'.
- If the buoy doesn't reply, the GUI retries twice, 20 s apart, then waits for the next
  slot. A missed slot is just a gap in the CSV; the checks cope with gaps.
- Each reading is a row in `data/buoy_readings.csv`:

  ```
  time,source,pH,pH_V,pH_ADC,water_C,air_C,hum,lux,LED
  2026-11-26T14:30:00,auto,7.2012,4.233,866,4.12,...
  ```

That's 48 readings a day, 336 a week.

---

## Step 1: clean the readings

Bad readings would cause false alarms, so each sensor's history is filtered first.
A reading is **ignored** if:

| Rule | Example | Setting |
|---|---|---|
| **Out of range:** physically impossible | water at 85 °C (the DS18B20 sends 85 when it glitches at power-up), pH 14 | `valid_range` |
| **Spike:** one reading jumps far from *both* neighbours, while the neighbours agree with each other | 4.0, 4.1, **9.2**, 4.0 °C | `spike_limit` (2 °C, 0.5 pH) |
| **Stuck:** exactly the same value many times in a row | the same 3.6250 °C for 24 h | `stuck_readings` (48 = 24 h) |

Points to note:

- **A real jump isn't a spike.** If the water really jumps and stays there, the next
  reading agrees with the jump, so it doesn't count as a spike.
- **The newest reading can't be judged yet.** It has no "next" neighbour, so it's
  accepted for now. One possible spike out of 48 readings barely moves a daily average.
- **Problems the GUI shows as warnings.** A stuck sensor, or several impossible readings
  in the last day, shows up as a ⚠ note on the card. These are not reasons for a mercury
  test, just signs to check the hardware.

---

## Step 2: the change checks

This is the core of the method. It asks: **"Is the recent water different from the
water just before it, by more than the lake normally varies?"**

### Two comparisons

| Check | Recent window | Compared with (baseline) | Catches |
|---|---|---|---|
| **Day** | last 24 h | the 7 days before that | sudden events |
| **Week** | last 7 days | the 28 days before that | slower, sustained shifts |

```
  ◄──────────── baseline: 28 days ─────────────►◄─ recent: 7 days ─►
  |─────────────────────────────────────────────|───────────────────|
 35 days ago                                 7 days ago            now
```

The windows **slide**: every 30 minutes they move forward 30 minutes and the check runs
again. They are not fixed calendar weeks.

### The calculation

For each check, for each sensor:

1. **Average the recent window**, e.g. last 24 h of water temp = 4.8 °C.
2. **Average the baseline window**, e.g. the 7 days before = 4.0 °C.
3. **Change** = recent − baseline = **+0.8 °C**.
4. **Work out how big a change is unusual (the limit)**:
   1. Cut the baseline window into 24-hour blocks and average each block. For the day
      check that gives 7 daily averages, e.g. 4.02, 3.97, 4.05, 3.99, 4.01, 3.96, 4.03.
   2. Take the **standard deviation σ** of those daily averages: how much one day
      normally differs from another. Here σ ≈ 0.03 °C.
   3. **limit = 3 × σ** (`sigma_multiplier`) = 0.09 °C.
   4. But never less than a **minimum change** (`min_change`: 0.5 °C day / 1.0 °C week
      for temp; 0.10 / 0.15 for pH). Here 0.09 < 0.5, so **limit = 0.5 °C**.
5. **Compare**: +0.8 > 0.5, so this is **unusual** and gets flagged.

Why each piece is there:

- **Averages, not single readings.** Noise cancels out; 48 readings per day make the
  daily average very stable.
- **24-hour blocks.** Water warms every afternoon and cools every night. Each block
  covers one full day-night cycle, so that daily swing cancels out and doesn't look like
  a change.
- **3 × σ instead of a fixed number.** The limit adapts to the lake. In a calm winter
  it's tight; in a season where the water is changing day to day it loosens
  automatically. "3σ" is the usual statistical meaning of "well outside normal".
- **The minimum change.** Under ice the lake can be so steady that σ is almost zero,
  and 3σ would flag a 0.05 °C wobble. The minimum stops that.

### Which direction counts

- **Water temperature: only rises** (`"direction": "up"`). Cooling slows methylation.
- **pH: either direction** (`"both"`). A drop is noted as the risky direction, since
  more acidic water favours methylation. A sudden rise is still flagged, because it
  usually means something unusual happened (or a sensor problem).

### Why normal seasonal change does not set it off

A steady trend (the water warming 0.2 °C every day in spring) makes the recent window
higher than the baseline. But the same steady trend also spreads out the baseline's
daily averages, which makes σ bigger. Working it through for a straight-line trend,
the change always comes out at about **2 × σ**, below the 3 × σ limit, **however fast
the trend is**. So:

- **A steady seasonal trend** is not flagged.
- **Something that speeds up or jumps** compared with what was already happening is
  flagged.

That's what "changing by an unexpected amount" means here.

**The baseline must be long enough first.** With only a few days of baseline, the
argument above breaks down and a steady trend *can* look like a jump. The scenario
tests caught exactly this: a false alarm in spring when the week check had only ~4 days
of baseline. So 3 × σ is only used once the baseline has at least **half its window**
of full days (`min_baseline_coverage` = 0.5: 4 days for the day check, 14 for the week
check). Until then a fixed, generous limit is used instead (`fallback_change`: 1.5 °C /
3.0 °C, 0.20 / 0.30 pH).

### Needs enough data

A check is skipped ("building history", "n/a") until it has at least 3 recent readings
and 5 baseline readings. In practice:

- **The day check** works after about **1 day** with the fixed limit, and after about
  **5 days** with the 3 × σ limit.
- **The week check** works after about **8 days** with the fixed limit, and after about
  **3 weeks** with the 3 × σ limit.

---

## Step 3: the level check

The change checks have a blind spot: **water that stays warm**. Six steady weeks at
22 °C in summer is the peak methylation period, but nothing is *changing*, so the
change checks stay quiet. The level check covers that:

> Flag if **at least half of the readings in the last 24 h** are past the risk level.

| Sensor | Risk level | Setting |
|---|---|---|
| Water temp | **at or above 15 °C** | `risk_level.value`, `side: "above"` |
| pH | **at or below 6.5** | `side: "below"` |

These two numbers are rough placeholders. Check them against the literature or with
your supervisor.

"Half of the last 24 h" (`fraction` = 0.5) means one warm afternoon on its own doesn't
trigger it, but a warm day does.

---

## Step 4: events

Use the two **LOG EVENT** buttons along the bottom of the GUI whenever you do these
things in the field:

### "Hg test done"

After you test, you don't want the same situation to keep asking you to test again.

- **Change checks** stay quiet until their recent window contains only readings from
  after the test: 24 h for the day check, 7 days for the week check. If the change is
  still going on after that, they flag again.
- **The level check** stays quiet for `retest_days` (14 days). In a long warm summer you
  are asked to re-test every two weeks, not every 30 minutes.

### "pH calibrated"

Calibrating the pH probe makes the readings jump (e.g. from 6.95 back to 7.20). Without
this button that jump looks exactly like a sudden pH change and **would be flagged**;
the scenario tests show it. With it:

- **pH comparisons only use readings taken after the calibration**, so the jump is
  never compared across.
- **pH change checks show "n/a"** until new readings build up again (about a day for
  the day check).
- **A reminder appears** on the pH card if no calibration has been logged for 30 days
  (`calibration_reminder_days`). That reminder is the defence against **slow probe
  drift**, which the checks themselves can't tell apart from slow lake change (see
  Limitations).

### Flags are logged automatically

Every time the GUI starts recommending a test, it writes a `test_recommended` row (with
the reasons) to the events file. If nobody is watching the screen, the record is still
there. This matters because a long-lasting event gradually becomes part of the
baseline. The flag is raised early (about 1–2 days in), but if it's missed, the checks
can go quiet again a few days later.

---

## The final decision

Each sensor ends up with a status:

| Status | Meaning |
|---|---|
| **TEST RECOMMENDED** | at least one check (day, week or level) flagged |
| **normal** | at least one check ran and none flagged |
| **recently tested** | the only thing holding a flag back is a recent Hg test |
| **building history** | not enough data yet for any check |

If either sensor is flagged, the banner says **"Mercury test recommended"**, lists the
reasons, beeps once, and the flag is logged to the events file.

---

## How it was tested: `test_scenarios.py`

There's no real Clay Lake data yet, so the logic was tested on simulated situations.
Each scenario is 60 days of 30-minute readings with realistic features:

- **Day-night cycle:** ±0.3 °C.
- **Sensor noise:** 0.15 °C for temperature, 0.03 for pH.
- **Real sensor resolution:** 0.0625 °C steps for the DS18B20, and the 10-bit ADC for
  pH.

The script replays the data as the GUI would see it, running the checks every 6 hours
on the data received so far. When a test is recommended, the simulated operator tests
immediately (presses "Hg test done"). Each scenario runs with 3 random seeds; the table
shows the worst case.

| Scenario | Should | Tests | False | Delay | Ignored | Result | Flagged by |
|---|---|---|---|---|---|---|---|
| Stable winter lake (noise only) | stay quiet | 0 | 0 | – | 0 | PASS | – |
| Normal spring warm-up (2 → 14 °C) | stay quiet | 0 | 0 | – | 0 | PASS | – |
| Normal autumn cool-down (14 → 4 °C) | stay quiet | 0 | 0 | – | 0 | PASS | – |
| Sudden warming (+0.8 °C/day for 4 days) | flag | 4 | 0 | 1.2 d | 0 | PASS | temp day + week |
| Sudden pH drop (−0.07/day for 4 days) | flag | 3 | 0 | 2.2 d | 0 | PASS | pH day + week |
| Warm summer (22 °C throughout) | flag | 5 | 0 | 0.2 d | 0 | PASS | temp level (re-asks every 14 days) |
| Sensor glitches on a stable lake (spikes, 85 °C errors, 30 h stuck) | stay quiet | 0 | 0 | – | 108 | PASS | – (warning: sensor stuck) |
| pH recalibration jump, calibration logged | stay quiet | 0 | 0 | – | 0 | PASS | – |
| pH recalibration jump, **not** logged | flags (shows why to log it) | 2 | 0 | 0.5 d | 0 | PASS | pH day |
| Slow pH probe drift (−0.01/day) | stays quiet (known limitation) | 0 | 0 | – | 0 | PASS | – |

In the sudden-warming case, 4 tests were recommended: the operator tests, but the water
keeps warming, so the day check asks again a day later. Then the week check catches the
overall shift once its window has moved past the test.

- **tests:** how many mercury tests were recommended over the 60 days.
- **false:** recommendations made before the real change started (or any, in scenarios
  with no change).
- **delay:** time from the start of the real change to the first recommendation.
- **ignored:** readings thrown out by the cleaning step.

Run it yourself with `python test_scenarios.py` (add `--plots plots/scenarios` to save a
graph of each scenario). It takes a few minutes.

---

## Limitations (worth stating in the report)

1. **Slow, steady change is not flagged by the change checks.** A pH that falls
   0.01 per day for two months never looks "unusual" day to day. Two reasons this was
   accepted:
   - **Slow sensor drift looks identical.** Cheap pH probes drift slowly, and there's no
     way to tell probe drift from lake drift with one probe. Flagging it would mostly
     produce false alarms.
   - **Real slow change is caught elsewhere:**
     - by the **level check** once pH actually gets low;
     - by the **calibration reminder**: after recalibrating, the history restarts from
       true values.
2. **Placeholder numbers.** All thresholds and risk levels are educated guesses. Once
   there's a season of real data, look at the logged changes and σ values and adjust
   `trend_settings.json`.
3. **A long event becomes "normal".** After several days, a sustained change is part of
   the baseline and the change checks stop flagging it. That's why flags are logged and
   should be acted on when raised.
4. **Only temperature and pH.** Methylation also depends on oxygen, sulfate and organic
   carbon, which the buoy doesn't measure. The output is a "conditions changed, go
   test" signal, not a methylmercury measurement.
5. **pH may have a real daily cycle.** In productive lakes, photosynthesis raises pH in
   the afternoon. The 24-hour blocks handle that the same way as the temperature cycle,
   but if it's large, the minimum pH changes may need raising.

---

## Settings reference (`trend_settings.json`)

| Setting | Default | Meaning |
|---|---|---|
| `min_recent_readings` | 3 | readings needed in the recent window |
| `min_baseline_readings` | 5 | readings needed in the baseline window |
| `min_readings_per_day` | 12 | a 24 h block needs this many readings to count toward σ |
| `min_baseline_days` | 3 | at least this many full blocks to compute σ |
| `min_baseline_coverage` | 0.5 | and at least this fraction of the baseline window |
| `sigma_multiplier` | 3.0 | limit = this × σ |
| `comparisons.*` | 1/7 and 7/28 days | recent and baseline window lengths |
| `direction` | temp `up`, pH `both` | which way a change has to go to count |
| `min_change` | 0.5/1.0 °C, 0.10/0.15 pH | smallest limit ever used (day/week) |
| `fallback_change` | 1.5/3.0 °C, 0.20/0.30 pH | limit while the baseline is too short for σ |
| `risk_level.value` | 15 °C, pH 6.5 | level check threshold |
| `risk_level.fraction` | 0.5 | share of the last 24 h that must be past the level |
| `risk_level.retest_days` | 14 | how long an Hg test silences the level check |
| `valid_range` | −2–40 °C, pH 2–12 | readings outside are ignored |
| `spike_limit` | 2 °C, 0.5 pH | jump size for the spike rule |
| `stuck_readings` | 48 | identical readings in a row = stuck |
| `calibration_reminder_days` | 30 | pH calibration reminder |

## Command-line use

```
python trends.py                              # status of the real log
python trends.py --plot plots/trend.png       # graph of the last 45 days
python trends.py --simulate 45 --drift        # make fake data (data/buoy_readings_sim.csv)
python trends.py --log data/buoy_readings_sim.csv --plot plots/sim.png
python trends.py --test-done                  # log a mercury test
python trends.py --calibrated                 # log a pH calibration
python test_scenarios.py                      # run the scenario tests
```
