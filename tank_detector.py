#!/usr/bin/env python3
"""
tank_detector.py - TDS early-warning detector for drinking-water tanks.

Runs on the MEC server VM. Subscribes to sensor readings over MQTT, learns each
tank's normal TDS, and publishes alerts. The detection logic (TankDetector and
Fleet) has no network code, so simulate_lab.py can test it offline.

The default broker is broker.emqx.io, the public broker the lab's sensor nodes use (as in
final1.py). Pass --broker to use another one, e.g. --broker localhost for a Mosquitto on this VM.

Run (readings from publish_readings.py, JSON):
  python3 tank_detector.py --mode lab
  python3 tank_detector.py --mode field

Run (readings straight from the lab's sensor nodes, plain numbers like final1.py uses):
  python3 tank_detector.py --discover 'iot/Node-4/#'     # find the topics
  python3 tank_detector.py --node "t1 tds=iot/Node-4/tds air=iot/Node-4/temp" --set sample_s=5

MQTT topics (prefix set with --prefix, default "bitsgoa/tanks", unique on the shared public broker):
  <prefix>/<tank>/reading  in   {"ts": 1729760000, "tds": 182.4, "water_temp": 28.6,
                                 "tds_compensated": false, "temp": 29.1}
  <prefix>/<tank>/cmd      in   {"cmd": "pause", "minutes": 2} | {"cmd": "reset"} | {"cmd": "relearn"}
  <prefix>/<tank>/alert    out  {"tank": ..., "rule": "C", "level": "warning", "message": ..., ...}

Before any rule runs, each TDS reading is corrected to its 25 degC value using the
water-temperature probe (about 2% per degC), so a warm afternoon isn't read as contamination.

Rules (see the lab manual):
  WTEMP   water-temperature probe missing or giving impossible values (TDS left uncorrected)
  HOT     tank water (or air, if no water probe) warmer than hot_c for a while
  SENSOR  TDS probe dry/disconnected, stuck, noisy, or no data
  A       fixed limit: above 500 ppm (BIS acceptable), or at the sensor's 1000 ppm limit
  B       sudden change over a short window
  C       reading far from this tank's normal (z score)
  D       slow creep (CUSUM)
  E       one tank changing while the others on the same supply stay normal
"""
import argparse
import csv
import json
import math
import os
import statistics
import time
from collections import deque

# ---------------------------------------------------------------- settings
PRESETS = {
    # Lab: one reading every 10 s, short learning so experiments fit in a session.
    # cusum_k is raised from the textbook 0.5 to 0.75 because room temperature drifts
    # a few ppm during a lab session; at 0.5 that drift alone set off rule D in testing.
    "lab": dict(sample_s=10, learn_n=90, baseline_tau_s=1800, sigma_window_n=90,
                change_window_s=120, stale_s=60, stuck_n=60,
                clear_n=12, cooldown_s=300, cusum_k=0.75, hot_s=120),
    # Field: one reading a minute, 14 days learning, baseline adapts over ~3 days.
    "field": dict(sample_s=60, learn_n=20160, baseline_tau_s=3 * 86400, sigma_window_n=10080,
                  change_window_s=1800, stale_s=300, stuck_n=60,
                  clear_n=30, cooldown_s=3600, hot_s=1800),
}

THRESHOLDS = dict(
    fixed_warn=500.0,     # rule A warning (BIS IS 10500 acceptable limit, mg/L ~ ppm)
    sensor_max=990.0,     # at/above this the sensor is at its 1000 ppm limit
    sensor_min=5.0,       # at/below this the probe is probably out of water
    z_warn=4.0,           # rule C warning
    z_crit=8.0,           # rule C critical
    z_consec=5,           # rule C: readings in a row before alarming
    change_sigma=4.0,     # rule B: change must exceed this many sigma...
    change_min_ppm=15.0,  # ...and at least this many ppm
    cusum_k=0.5,          # rule D allowance
    cusum_h=5.0,          # rule D threshold
    sigma_floor=2.0,      # never assume the sensor is steadier than this (ppm)
    e_alone=4.0,          # rule E: this tank's |z| above...
    e_others=1.5,         # ...while the others' median |z| stays below this
    temp_coeff=0.02,      # TDS reading changes ~2% per degC (DFRobot GravityTDS formula)
    water_min_c=0.0,      # water-probe readings outside this range are treated as faults
    water_max_c=55.0,     # (55 degC is also the TDS probe's rated maximum)
    hot_c=30.0,           # HOT alert above this; a placeholder to agree with the estate office
)

LEVELS = {"watch": 1, "warning": 2, "critical": 3}
WATER_RULES = ("A", "B", "C", "D", "E")
# Values a DS18B20 probe reports when it is faulty: 85 = reset value, -127 = disconnected
DS18B20_ERRORS = (85.0, -127.0)


def _median(values):
    return statistics.median(values) if values else None


def correct_to_25c(tds, water_temp_c, coeff=0.02):
    """Convert a TDS reading taken at water_temp_c to what it would read at 25 degC.

    Warm water conducts better, so an uncorrected sensor reads about 2% higher for
    every degC above 25 (and lower below). Dividing by the same factor removes that.
    """
    return tds / (1.0 + coeff * (water_temp_c - 25.0))


class TankDetector:
    """Learns one tank's normal TDS and raises alerts. Feed it one reading at a time."""

    def __init__(self, tank_id, mode="lab", **overrides):
        self.tank = tank_id
        self.cfg = dict(PRESETS[mode])
        self.th = dict(THRESHOLDS)
        for key in [k for k in self.cfg if k in THRESHOLDS]:   # preset may tune a threshold
            self.th[key] = self.cfg.pop(key)
        for key, value in overrides.items():
            (self.cfg if key in self.cfg else self.th)[key] = value
        self.relearn()
        self.paused_until = 0.0
        self.last_seen = None
        self.hot_since = None

    # ------------------------------------------------------------ commands
    def relearn(self):
        """Forget everything: use after the tank holds genuinely different water."""
        self.baseline = None
        self.n_learned = 0
        self.residuals = deque(maxlen=self.cfg["sigma_window_n"])
        self.history = deque(maxlen=2000)          # (ts, tds) for rule B and sensor checks
        self.last_ts = None
        self.reset()

    def reset(self):
        """Clear alarms and running totals but keep the learned normal.
        Use after refilling the tank with the same stock water."""
        self.cusum_pos = 0.0
        self.cusum_neg = 0.0
        self.c_count = 0
        self.ccrit_count = 0
        self.b_count = 0
        self.a_count = 0
        self.e_count = 0
        self.alarms = {}       # rule -> dict(level, normal, raised_ts)
        self.last_raised = {}  # rule -> (ts, level)  for cooldown
        self.history.clear() if hasattr(self, "history") else None

    def pause(self, now, minutes):
        """Suspend change alarms while the tank is refilled or water is mixing."""
        self.paused_until = now + 60.0 * minutes

    # ------------------------------------------------------------ helpers
    @property
    def learning(self):
        return self.n_learned < self.cfg["learn_n"]

    @property
    def sigma(self):
        if len(self.residuals) < 10:
            return self.th["sigma_floor"]
        med = statistics.median(self.residuals)
        mad = statistics.median(abs(r - med) for r in self.residuals)
        return max(self.th["sigma_floor"], 1.4826 * mad)

    @property
    def frozen(self):
        return any(r in self.alarms for r in WATER_RULES) or "SENSOR" in self.alarms

    def _event(self, now, rule, level, message, **extra):
        e = dict(tank=self.tank, ts=now, rule=rule, level=level, message=message)
        e.update(extra)
        return e

    def _judge(self, now, rule, level, message, events, **extra):
        """Raise, escalate or clear one rule's alarm. level=None means 'normal now'."""
        state = self.alarms.get(rule)
        if level:
            if state is None:
                last = self.last_raised.get(rule)
                quiet = last and now - last[0] < self.cfg["cooldown_s"] and LEVELS[level] <= LEVELS[last[1]]
                self.alarms[rule] = dict(level=level, normal=0, raised_ts=now)
                self.last_raised[rule] = (now, level)
                if not quiet:
                    events.append(self._event(now, rule, level, message, **extra))
            else:
                state["normal"] = 0
                if LEVELS[level] > LEVELS[state["level"]]:
                    state["level"] = level
                    self.last_raised[rule] = (now, level)
                    events.append(self._event(now, rule, level, message, escalated=True, **extra))
        elif state is not None:
            state["normal"] += 1
            if state["normal"] >= self.cfg["clear_n"]:
                del self.alarms[rule]
                events.append(self._event(now, rule, "cleared", f"{rule}: back to normal"))

    def _value_ago(self, now, seconds):
        """Median of the readings around `seconds` ago (None if not enough history)."""
        target = now - seconds
        near = [v for (t, v) in self.history if abs(t - target) <= 1.5 * self.cfg["sample_s"]]
        return _median(near)

    # ------------------------------------------------------------ main step
    def update(self, now, tds, temp=None, water_temp=None, compensated=False):
        """Process one reading. Returns (events, state).

        tds          TDS in ppm as the sensor reported it
        water_temp   water temperature in degC from the probe beside the TDS probe (or None)
        compensated  True if the sensor already corrected tds to 25 degC itself
        temp         air temperature in degC from the AHT25 (or None)
        """
        events = []
        self.last_seen = now
        th, cfg = self.th, self.cfg

        # ---- step 0: correct TDS to 25 degC before any rule runs
        tds_raw = tds
        water_ok = (water_temp is not None and water_temp not in DS18B20_ERRORS
                    and th["water_min_c"] <= water_temp <= th["water_max_c"])
        corrected = False
        if tds is not None and not compensated and water_ok:
            tds = correct_to_25c(tds, water_temp, th["temp_coeff"])
            corrected = True
        if water_temp is None:
            w_msg = None   # no probe fitted: nothing to report, TDS simply stays uncorrected
        elif not water_ok:
            w_msg = (f"Water temperature probe reads {water_temp} degC, which is impossible here: "
                     "check the probe; TDS is not temperature-corrected meanwhile")
        else:
            w_msg = None
        self._judge(now, "WTEMP", "watch" if w_msg else None, w_msg or "", events)

        # ---- HOT: warm water lets bacteria grow faster (water probe, else air temperature)
        heat = water_temp if water_ok else temp
        if heat is not None and heat > th["hot_c"]:
            self.hot_since = self.hot_since or now
            hot_for = now - self.hot_since
            h_level = "watch" if hot_for >= cfg["hot_s"] else None
            src = "water" if water_ok else "air"
            self._judge(now, "HOT", h_level,
                        f"Tank {src} at {heat:.1f} degC, above {th['hot_c']:.0f} degC for {hot_for / 60:.0f} min",
                        events)
        else:
            self.hot_since = None
            if "HOT" in self.alarms:
                self.alarms["HOT"]["normal"] = cfg["clear_n"] - 1
            self._judge(now, "HOT", None, "", events)

        # ---- sensor health first
        fault = None
        recent = [v for (_, v) in list(self.history)[-cfg["stuck_n"]:]]
        if tds is None:
            fault = "no TDS value in reading"
        elif tds <= th["sensor_min"]:
            fault = f"TDS {tds:.0f} ppm: probe out of water or disconnected"
        elif len(recent) >= cfg["stuck_n"] and len(set(recent)) == 1 and recent[-1] == tds:
            fault = f"TDS stuck at {tds:.1f} ppm for {cfg['stuck_n']} readings"
        elif not self.learning and len(self.history) >= 20:
            last20 = [v for (_, v) in list(self.history)[-20:]] + [tds]
            jumpiness = _median([abs(b - a) for a, b in zip(last20, last20[1:])])
            if jumpiness > max(6 * self.sigma, 20.0):
                fault = f"readings swinging by ~{jumpiness:.0f} ppm each step: loose wire or fouled probe"
        self._judge(now, "SENSOR", "warning" if fault else None, fault or "", events)
        if fault:
            state = dict(tds_raw=tds_raw, tds25=None, water_temp=water_temp, corrected=corrected,
                         baseline=self.baseline, sigma=self.sigma, z=None, learning=self.learning,
                         frozen=True, cusum_pos=self.cusum_pos, cusum_neg=self.cusum_neg)
            return events, state

        # ---- rule A: fixed limits (always on, even while learning)
        if tds >= th["sensor_max"]:
            self.a_count += 1
            a_level = "critical"
            a_msg = f"TDS {tds:.0f} ppm: at the sensor's 1000 ppm limit; water may be far saltier"
        elif tds > th["fixed_warn"]:
            self.a_count += 1
            a_level = "warning"
            a_msg = f"TDS {tds:.0f} ppm: above the BIS acceptable limit of 500 mg/L"
        else:
            self.a_count = 0
            a_level, a_msg = None, ""
        self._judge(now, "A", a_level if self.a_count >= 3 else None, a_msg, events)

        # ---- normal-level model
        if self.baseline is None:
            self.baseline = tds
        dt = (now - self.last_ts) if self.last_ts else cfg["sample_s"]
        self.last_ts = now
        sigma = self.sigma
        resid = tds - self.baseline
        z = resid / sigma
        paused = now < self.paused_until
        active = not self.learning and not paused

        # ---- rule B: sudden change
        b_level, b_msg = None, ""
        ago = self._value_ago(now, cfg["change_window_s"])
        if active and ago is not None:
            now_med = _median([v for (_, v) in list(self.history)[-2:]] + [tds])
            delta = now_med - ago
            limit = max(th["change_sigma"] * sigma, th["change_min_ppm"])
            self.b_count = self.b_count + 1 if abs(delta) > limit else 0
            if self.b_count >= 2:
                b_level = "warning"
                b_msg = (f"TDS {'rose' if delta > 0 else 'fell'} {abs(delta):.0f} ppm in "
                         f"{cfg['change_window_s'] / 60:.0f} min (limit {limit:.0f})")
        self._judge(now, "B", b_level, b_msg, events, delta_window_s=cfg["change_window_s"])

        # ---- rule C: far from normal
        c_level, c_msg = None, ""
        if active:
            self.c_count = self.c_count + 1 if abs(z) > th["z_warn"] else 0
            self.ccrit_count = self.ccrit_count + 1 if abs(z) > th["z_crit"] else 0
            if self.ccrit_count >= 2:
                c_level = "critical"
            elif self.c_count >= th["z_consec"]:
                c_level = "warning"
            if c_level:
                c_msg = (f"TDS {tds:.0f} ppm vs normal {self.baseline:.0f} +/- {sigma:.1f}: "
                         f"z = {z:+.1f} ({'higher' if z > 0 else 'lower'} than normal)")
        self._judge(now, "C", c_level, c_msg, events, z=round(z, 2))

        # ---- rule D: slow creep (CUSUM, both directions)
        d_level, d_msg = None, ""
        if active:
            self.cusum_pos = max(0.0, self.cusum_pos + z - th["cusum_k"])
            self.cusum_neg = max(0.0, self.cusum_neg - z - th["cusum_k"])
            if self.cusum_pos > th["cusum_h"] or self.cusum_neg > th["cusum_h"]:
                d_level = "warning"
                d_msg = (f"Small but lasting {'rise' if self.cusum_pos > self.cusum_neg else 'fall'} "
                         f"in TDS (CUSUM {max(self.cusum_pos, self.cusum_neg):.1f} > {th['cusum_h']})")
        self._judge(now, "D", d_level, d_msg, events)

        # ---- learn (only from normal water)
        self.history.append((now, tds))
        if not self.frozen and not paused:
            alpha = 1.0 - math.exp(-dt / cfg["baseline_tau_s"])
            if self.learning:
                # learn quickly at first, then settle into the slow average
                alpha = max(alpha, 1.0 / (self.n_learned + 1))
            self.baseline += alpha * (tds - self.baseline)
            self.residuals.append(tds - self.baseline)
            self.n_learned += 1

        state = dict(tds_raw=tds_raw, tds25=round(tds, 1), water_temp=water_temp, corrected=corrected,
                     baseline=round(self.baseline, 2), sigma=round(sigma, 2), z=round(z, 2),
                     learning=self.learning, frozen=self.frozen, paused=paused,
                     cusum_pos=round(self.cusum_pos, 2), cusum_neg=round(self.cusum_neg, 2))
        return events, state

    def check_stale(self, now):
        """Call regularly: raises a SENSOR alert when readings stop arriving."""
        events = []
        if self.last_seen and now - self.last_seen > self.cfg["stale_s"] and "SENSOR" not in self.alarms:
            self._judge(now, "SENSOR", "warning",
                        f"No data for {now - self.last_seen:.0f} s: check power, sensor box or 5G link", events)
            self.alarms["SENSOR"]["kind"] = "stale"
        return events


class Fleet:
    """Several tanks on the same supply. Adds rule E and source-change detection."""

    def __init__(self, mode="lab", **overrides):
        self.mode, self.overrides = mode, overrides
        self.tanks = {}
        self.latest = {}          # tank -> (ts, z)
        self.source_shift = False
        self.source_normal = 0

    def get(self, tank):
        if tank not in self.tanks:
            self.tanks[tank] = TankDetector(tank, self.mode, **self.overrides)
        return self.tanks[tank]

    def _fresh_z(self, now, exclude=None):
        det_any = next(iter(self.tanks.values()))
        window = 3 * det_any.cfg["sample_s"]
        return {t: z for t, (ts, z) in self.latest.items()
                if t != exclude and z is not None and now - ts <= window and not self.tanks[t].learning}

    def update(self, tank, now, tds, temp=None, water_temp=None, compensated=False):
        det = self.get(tank)
        events, state = det.update(now, tds, temp, water_temp, compensated)
        z = state.get("z")
        self.latest[tank] = (now, z)
        others = self._fresh_z(now, exclude=tank)

        # source change: most tanks shifted the same way at once
        allz = dict(others)
        if z is not None and not state["learning"]:
            allz[tank] = z
        shifted = [t for t, v in allz.items() if abs(v) > det.th["z_warn"]]
        signs = {math.copysign(1, allz[t]) for t in shifted}
        shift_now = len(allz) >= 2 and len(shifted) > len(allz) / 2 and len(signs) == 1
        if shift_now and not self.source_shift:
            events.append(dict(tank="ALL", ts=now, rule="SOURCE", level="watch",
                               message=f"{len(shifted)} of {len(allz)} tanks shifted together: "
                                       "supply probably changed; check the source"))
        if shift_now:
            self.source_normal = 0
            self.source_shift = True
        elif self.source_shift:
            # clear only after clear_n readings in a row without a shared shift, so it doesn't flicker
            self.source_normal += 1
            if self.source_normal >= det.cfg["clear_n"]:
                self.source_shift = False
                events.append(dict(tank="ALL", ts=now, rule="SOURCE", level="cleared",
                                   message="Tanks no longer shifted together"))
        if self.source_shift:
            for e in events:
                if e["rule"] in ("B", "C", "D") and e["level"] in ("warning", "critical"):
                    e["level"] = "watch"
                    e["message"] += " [all tanks shifted: likely a source change]"

        # rule E: this tank alone
        e_level, e_msg = None, ""
        if others and z is not None and not state["learning"] and not state.get("paused"):
            med_others = statistics.median(abs(v) for v in others.values())
            if abs(z) > det.th["e_alone"] and med_others < det.th["e_others"]:
                det.e_count += 1
            else:
                det.e_count = 0
            if det.e_count >= det.th["z_consec"]:
                e_level = "critical"
                e_msg = (f"Only this tank changed (z = {z:+.1f}) while {len(others)} other tank(s) "
                         f"stay normal (median |z| {med_others:.1f}): problem inside this tank")
        det._judge(now, "E", e_level, e_msg, events)
        return events, state


# ---------------------------------------------------------------- MQTT service
def parse_number(payload):
    """Turn an MQTT payload into a number.

    The lab's sensor nodes send a plain number as text, e.g. b'24.5' on topic
    iot/Node-4/temp (that is how final1.py reads them). JSON such as
    {"value": 24.5} or {"tds": 182} is accepted too, in case a node sends that instead.
    """
    text = payload.decode("utf-8").strip()
    try:
        return float(text)
    except ValueError:
        data = json.loads(text)
        if isinstance(data, (int, float)):
            return float(data)
        if isinstance(data, dict):
            for key in ("value", "tds", "ppm", "temp", "temperature"):
                if key in data:
                    return float(data[key])
        raise ValueError(f"no number in {text[:60]!r}")


def parse_node_spec(spec):
    """'t1 tds=iot/Node-4/tds air=iot/Node-4/temp' -> ('t1', {'tds': ..., 'air': ...}).
    Keys: tds (required), water (water-temperature topic), air (air-temperature topic)."""
    parts = spec.split()
    if len(parts) < 2:
        raise ValueError(f"--node needs a tank name and at least tds=<topic>: {spec!r}")
    tank, topics = parts[0], {}
    for part in parts[1:]:
        key, _, topic = part.partition("=")
        if key not in ("tds", "water", "air") or not topic:
            raise ValueError(f"unknown part {part!r} in --node {spec!r} (use tds=, water=, air=)")
        topics[key] = topic
    if "tds" not in topics:
        raise ValueError(f"--node {spec!r} has no tds=<topic>")
    return tank, topics


def parse_overrides(items):
    """--set sample_s=5 --set hot_c=32  ->  {'sample_s': 5.0, 'hot_c': 32.0}"""
    out = {}
    for item in items or []:
        key, _, value = item.partition("=")
        if key not in THRESHOLDS and key not in PRESETS["lab"]:
            raise ValueError(f"unknown setting {key!r} in --set")
        number = float(value)
        out[key] = int(number) if number.is_integer() else number   # counts must stay whole numbers
    return out


def make_client(args, name):
    import paho.mqtt.client as mqtt
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"{name}-{os.getpid()}-{int(time.time())}")
    if args.user:
        client.username_pw_set(args.user, args.password)
    client.reconnect_delay_set(min_delay=1, max_delay=30)
    return client


def run_discover(args):
    """Print every topic and message under a pattern, to find out what the sensor nodes send."""
    client = make_client(args, "tank-discover")

    def on_connect(client, userdata, flags, reason_code, properties):
        print(f"Connected to {args.broker} ({reason_code}); showing everything on {args.discover}. Ctrl+C to stop.",
              flush=True)
        client.subscribe(args.discover)

    def on_message(client, userdata, msg):
        print(f"[{time.strftime('%H:%M:%S')}] {msg.topic}  ->  {msg.payload[:80]!r}", flush=True)

    client.on_connect, client.on_message = on_connect, on_message
    client.connect_async(args.broker, args.port, 60)
    client.loop_start()
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        client.loop_stop()
        client.disconnect()


def run_service(args):
    fleet = Fleet(args.mode, **parse_overrides(args.set))

    # --node: read the lab's sensor nodes directly (plain-number topics, as in final1.py)
    nodes = dict(parse_node_spec(spec) for spec in (args.node or []))
    topic_map = {}                                   # topic -> (tank, "tds" | "water" | "air")
    for tank, topics in nodes.items():
        for kind, topic in topics.items():
            topic_map[topic] = (tank, kind)
    latest = {tank: {} for tank in nodes}            # tank -> {"water": (time, value), "air": (...)}

    os.makedirs(args.logdir, exist_ok=True)
    alert_path = os.path.join(args.logdir, "alerts.csv")
    new_file = not os.path.exists(alert_path)
    alert_file = open(alert_path, "a", newline="")
    alert_csv = csv.writer(alert_file)
    if new_file:
        alert_csv.writerow(["time", "tank", "rule", "level", "message"])
    reading_files = {}

    def log_reading(tank, now, temp, state):
        if tank not in reading_files:
            path = os.path.join(args.logdir, f"readings_{tank}.csv")
            f = open(path, "a", newline="")
            w = csv.writer(f)
            if os.path.getsize(path) == 0:
                w.writerow(["time", "tds_raw", "water_temp", "tds_25c", "corrected", "air_temp",
                            "baseline", "sigma", "z", "cusum_pos", "cusum_neg", "learning", "frozen"])
            reading_files[tank] = (f, w)
        f, w = reading_files[tank]
        w.writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)), state.get("tds_raw"),
                    state.get("water_temp"), state.get("tds25"), state.get("corrected"), temp,
                    state.get("baseline"), state.get("sigma"), state.get("z"),
                    state.get("cusum_pos"), state.get("cusum_neg"), state.get("learning"), state.get("frozen")])
        f.flush()

    def publish_events(client, events):
        for e in events:
            stamp = time.strftime("%H:%M:%S", time.localtime(e["ts"]))
            print(f"[{stamp}] {e['tank']:>10}  {e['rule']:<6} {e['level'].upper():<8} {e['message']}", flush=True)
            alert_csv.writerow([stamp, e["tank"], e["rule"], e["level"], e["message"]])
            alert_file.flush()
            client.publish(f"{args.prefix}/{e['tank']}/alert", json.dumps(e), qos=1)

    def process_reading(client, tank, now, tds, air, water, compensated):
        """Shared by both input styles: run the detector on one TDS reading, log it, send alerts."""
        events, state = fleet.update(tank, now, tds, air, water_temp=water, compensated=compensated)
        log_reading(tank, now, air, state)
        if args.verbose:
            print(f"           {tank:>10}  raw={tds} water={water}C tds25={state.get('tds25')} "
                  f"baseline={state.get('baseline')} sigma={state.get('sigma')} z={state.get('z')} "
                  f"learning={state.get('learning')}", flush=True)
        publish_events(client, events)

    def on_connect(client, userdata, flags, reason_code, properties):
        if reason_code != 0:
            print(f"Connection refused by {args.broker}: {reason_code}", flush=True)
            return
        print(f"Connected to {args.broker} ({reason_code})", flush=True)
        if nodes:
            for topic, (tank, kind) in topic_map.items():
                client.subscribe(topic, qos=1)
                print(f"  listening on {topic}  ({kind} for tank {tank})", flush=True)
        else:
            client.subscribe(f"{args.prefix}/+/reading", qos=1)
            print(f"  listening on {args.prefix}/+/reading", flush=True)
        client.subscribe(f"{args.prefix}/+/cmd", qos=1)     # pause / reset / relearn commands

    def on_disconnect(client, userdata, flags, reason_code, properties):
        print(f"Disconnected from broker ({reason_code}); retrying automatically", flush=True)

    def handle_node_message(client, msg):
        tank, kind = topic_map[msg.topic]
        value = parse_number(msg.payload)
        now = time.time()
        if kind != "tds":                     # remember the latest temperature; it rides with the next TDS
            latest[tank][kind] = (now, value)
            return
        max_age = 5 * fleet.get(tank).cfg["sample_s"]

        def fresh(k):
            item = latest[tank].get(k)
            return item[1] if item and now - item[0] <= max_age else None

        process_reading(client, tank, now, value, fresh("air"), fresh("water"), args.tds_compensated)

    def handle_command(msg, tank):
        data = json.loads(msg.payload.decode())
        det = fleet.get(tank)
        cmd = data.get("cmd")
        if cmd == "pause":
            det.pause(time.time(), float(data.get("minutes", 2)))
        elif cmd == "reset":
            det.reset()
        elif cmd == "relearn":
            det.relearn()
        print(f"[{time.strftime('%H:%M:%S')}] {tank:>10}  command: {data}", flush=True)

    def on_message(client, userdata, msg):
        try:
            if msg.topic in topic_map:
                handle_node_message(client, msg)
                return
            parts = msg.topic.split("/")
            tank, kind = parts[-2], parts[-1]
            if kind == "cmd":
                handle_command(msg, tank)
                return
            # JSON reading from publish_readings.py
            data = json.loads(msg.payload.decode())
            # Use the server's clock by default: the sensor box's clock may be wrong.
            now = float(data["ts"]) if args.sensor_time and data.get("ts") else time.time()
            tds = data.get("tds")
            tds = None if tds is None else float(tds)
            wt = data.get("water_temp")
            wt = None if wt is None else float(wt)
            process_reading(client, tank, now, tds, data.get("temp"), wt, bool(data.get("tds_compensated")))
        except Exception as exc:  # keep the service alive on a bad message
            print(f"Bad message on {msg.topic}: {msg.payload[:60]!r} ({exc})", flush=True)

    client = make_client(args, "tank-detector")
    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_message = on_message
    client.connect_async(args.broker, args.port, 60)   # keeps retrying if the broker isn't reachable yet
    client.loop_start()
    try:
        while True:
            time.sleep(5)
            now = time.time()
            for det in list(fleet.tanks.values()):
                publish_events(client, det.check_stale(now))
    except KeyboardInterrupt:
        pass
    finally:
        client.loop_stop()
        client.disconnect()


def main():
    p = argparse.ArgumentParser(
        description="TDS early-warning detector (MQTT service)",
        epilog="Lab sensor nodes (plain numbers, as in final1.py), on broker.emqx.io by default:\n"
               "  python3 tank_detector.py --node \"t1 tds=iot/Node-4/tds air=iot/Node-4/temp\" --set sample_s=5\n"
               "Find the topics first:\n"
               "  python3 tank_detector.py --discover 'iot/Node-4/#'",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    # Same broker as the lab's sensor nodes (final1.py). Public: no password, anyone can read it.
    p.add_argument("--broker", default="broker.emqx.io")
    p.add_argument("--port", type=int, default=1883)
    p.add_argument("--user")
    p.add_argument("--password")
    p.add_argument("--prefix", default="bitsgoa/tanks", help="topic prefix for alerts, commands and JSON readings")
    p.add_argument("--mode", choices=list(PRESETS), default="lab")
    p.add_argument("--logdir", default="logs")
    p.add_argument("--verbose", action="store_true", help="print every reading")
    p.add_argument("--sensor-time", action="store_true",
                   help="use the 'ts' in each JSON reading instead of the time it arrives (only if the box's clock is synced)")
    p.add_argument("--node", action="append",
                   help="read a lab sensor node directly: \"TANK tds=TOPIC [water=TOPIC] [air=TOPIC]\" (repeat for more tanks)")
    p.add_argument("--tds-compensated", action="store_true",
                   help="with --node: the node's TDS is already corrected to 25 degC")
    p.add_argument("--set", action="append", metavar="KEY=VALUE",
                   help="override a setting, e.g. --set sample_s=5 --set hot_c=32")
    p.add_argument("--discover", metavar="PATTERN",
                   help="just print every topic and message matching PATTERN (e.g. 'iot/#'), to find the node topics")
    args = p.parse_args()
    if args.discover:
        run_discover(args)
    else:
        run_service(args)


if __name__ == "__main__":
    main()
