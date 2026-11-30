#!/usr/bin/env python3
"""
simulate_lab.py - Run the lab test plan on simulated sensor data, offline.

Use it to understand what each test should look like, and to check the detector
before touching hardware. No MQTT or sensors needed.

  python3 simulate_lab.py              # full test plan, two tanks (test + control)
  python3 simulate_lab.py --one-tank   # same plan with a single tank (rule E unavailable)
  python3 simulate_lab.py --csv sim.csv  # also save every reading for plotting
  python3 simulate_lab.py --no-correction  # same plan, but ignore the water probe
  python3 simulate_lab.py --warm-test      # false alarms on warm afternoons, with vs without correction

Simulated setup: 10 L mock tanks at 180 ppm (at 25 degC), sensor noise about 1.5 ppm,
one reading every 10 s, "dirty" water at 600 ppm, "rainwater" at 20 ppm. The simulated
TDS sensor is uncorrected: it reads ~2% high per degC above 25, like the real one.
"""
import math
import argparse
import csv
import random

from tank_detector import Fleet

BASE_PPM = 180.0
DIRTY_PPM = 600.0
RAIN_PPM = 20.0
NOISE_PPM = 1.5
STEP_S = 10
MIX_S = 40          # time for added water to mix (seconds, exponential)


def mix(base, added_ppm, fraction):
    """TDS after part of the tank becomes added water."""
    return base + (added_ppm - base) * fraction


def scenario():
    """List of (minute, action, tank, args, label). 'test' = tank under test, 'ctrl' = control."""
    return [
        (20, "mix", "test", (DIRTY_PPM, 0.02), "Leak test 1: 2% dirty water"),
        (30, "refill", "test", (), "Refill with stock water"),
        (35, "mix", "test", (DIRTY_PPM, 0.05), "Leak test 2: 5% dirty water"),
        (45, "refill", "test", (), "Refill with stock water"),
        (50, "mix", "test", (DIRTY_PPM, 0.10), "Leak test 3: 10% dirty water"),
        (60, "refill", "test", (), "Refill with stock water"),
        (65, "mix", "test", (DIRTY_PPM, 0.20), "Leak test 4: 20% dirty water"),
        (75, "refill", "test", (), "Refill with stock water"),
        (80, "drip", "test", (DIRTY_PPM, 0.001), "Slow drip: 10 mL/min of dirty water into 10 L"),
        (100, "stopdrip", "test", (), "Drip stopped"),
        (101, "refill", "test", (), "Refill with stock water"),
        (106, "mix", "test", (RAIN_PPM, 0.15), "Rainwater test: 15% low-TDS water"),
        (116, "refill", "test", (), "Refill with stock water"),
        (126, "source", "both", (30.0,), "Source change: both tanks +30 ppm"),
        (136, "refill", "both", (), "Refill both with stock water"),
        (141, "probe_out", "test", (True,), "Probe lifted out of water"),
        (143, "probe_out", "test", (False,), "Probe back in water"),
        (146, "wprobe", "test", (True,), "Water-temperature probe unplugged"),
        (148, "wprobe", "test", (False,), "Water-temperature probe reconnected"),
        (155, "note", "both", (), "Warm afternoon: water warms 25 -> 33 degC and back over 60 min"),
        (220, "end", None, (), "End"),
    ]


def water_temp_at(minute):
    """Water at 25 degC, except a warm 'afternoon' from minute 155 to 215 peaking at 33 degC."""
    if 155 <= minute <= 215:
        return 25.0 + 8.0 * math.sin(math.pi * (minute - 155) / 60)
    return 25.0


def run(one_tank=False, csv_path=None, seed=1, correct=True, quiet=False):
    rng = random.Random(seed)
    fleet = Fleet("lab")
    tanks = ["test"] if one_tank else ["test", "ctrl"]
    true_ppm = {t: BASE_PPM for t in tanks}
    target = dict(true_ppm)
    drip = {t: None for t in tanks}
    probe_out = {t: False for t in tanks}
    wprobe_out = {t: False for t in tanks}
    plan = scenario()
    end_min = plan[-1][0]
    writer = None
    if csv_path:
        f = open(csv_path, "w", newline="")
        writer = csv.writer(f)
        writer.writerow(["minute", "tank", "true_ppm_25c", "water_temp", "raw_reading", "tds_25c",
                         "baseline", "sigma", "z", "cusum_pos", "cusum_neg"])

    t0 = 1_760_000_000.0
    out = (lambda *a, **k: None) if quiet else print
    counts = {}
    out(f"{'time':>6}  {'tank':<5} {'rule':<6} {'level':<9} message")
    for step in range(int(end_min * 60 / STEP_S) + 1):
        sec = step * STEP_S
        minute = sec / 60
        # apply scheduled actions
        for (m, action, who, a, label) in plan:
            if abs(minute - m) < 1e-9:
                if action != "end":
                    out(f"{int(m):>3}:00  ----- {label}")
                targets = tanks if who == "both" else [who] if who in tanks else []
                for t in targets:
                    det = fleet.get(t)
                    if action == "mix":
                        target[t] = mix(target[t], a[0], a[1])
                    elif action == "refill":
                        target[t] = BASE_PPM
                        true_ppm[t] = BASE_PPM
                        det.pause(t0 + sec, 1.0)   # staff send "pause" while refilling...
                        det.reset()                # ...and "reset" after (same stock water)
                    elif action == "drip":
                        drip[t] = a
                    elif action == "stopdrip":
                        drip[t] = None
                    elif action == "source":
                        target[t] += a[0]
                    elif action == "probe_out":
                        probe_out[t] = a[0]
                    elif action == "wprobe":
                        wprobe_out[t] = a[0]
        # physics: mixing and drips
        for t in tanks:
            if drip[t]:
                target[t] = mix(target[t], drip[t][0], drip[t][1] * STEP_S / 60)
            true_ppm[t] += (target[t] - true_ppm[t]) * (1 - pow(2.718281828, -STEP_S / MIX_S))
            water = water_temp_at(minute)
            raw = true_ppm[t] * (1 + 0.02 * (water - 25.0))      # uncorrected sensor reads high when warm
            reading = 0.0 if probe_out[t] else round(raw + rng.gauss(0, NOISE_PPM), 1)
            probe_value = -127.0 if wprobe_out[t] else round(water + rng.gauss(0, 0.05), 2)
            events, state = fleet.update(t, t0 + sec, reading,
                                         water_temp=probe_value if correct else None)
            for e in events:
                mm, ss = divmod(int(sec), 60)
                counts[(e["rule"], e["level"])] = counts.get((e["rule"], e["level"]), 0) + 1
                out(f"{mm:>3}:{ss:02d}  {e['tank']:<5} {e['rule']:<6} {e['level']:<9} {e['message']}")
            if writer:
                writer.writerow([round(minute, 2), t, round(true_ppm[t], 1), round(water, 2), reading,
                                 state.get("tds25"), state.get("baseline"), state.get("sigma"), state.get("z"),
                                 state.get("cusum_pos"), state.get("cusum_neg")])
    return counts


def warm_test(seeds=10):
    """Quiet tanks (nothing added) through repeated warm afternoons: count false alarms."""
    print("Quiet tanks, 4 h each, water warming 25 -> 33 degC and back twice; nothing is added.")
    for correct in (True, False):
        total, hot = 0, 0
        for seed in range(1, seeds + 1):
            rng = random.Random(seed)
            fleet = Fleet("lab")
            for step in range(4 * 360):
                minute = step * STEP_S / 60
                water = 25.0 + 8.0 * max(0.0, math.sin(math.pi * (minute - 30) / 60)) if 30 <= minute <= 210 else 25.0
                for t in ("a", "b"):
                    raw = BASE_PPM * (1 + 0.02 * (water - 25.0)) + rng.gauss(0, NOISE_PPM)
                    ev, _ = fleet.update(t, 1e9 + step * STEP_S, round(raw, 1),
                                         water_temp=round(water, 2) if correct else None)
                    total += sum(1 for e in ev if e["level"] in ("warning", "critical"))
                    hot += sum(1 for e in ev if e["rule"] == "HOT" and e["level"] == "watch")
        label = "WITH 25 degC correction   " if correct else "WITHOUT correction (no probe)"
        print(f"  {label}: {total} false water-quality warnings/criticals in {seeds} runs x 2 tanks; "
              f"HOT notices: {hot}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--one-tank", action="store_true")
    ap.add_argument("--csv")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--no-correction", action="store_true", help="ignore the water-temperature probe")
    ap.add_argument("--warm-test", action="store_true", help="compare false alarms with and without correction")
    args = ap.parse_args()
    if args.warm_test:
        warm_test()
    else:
        run(args.one_tank, args.csv, args.seed, correct=not args.no_correction)
