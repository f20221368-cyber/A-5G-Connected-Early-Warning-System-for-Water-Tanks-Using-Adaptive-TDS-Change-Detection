# Hostel Water-Tank Early-Warning System

Watches the TDS (total dissolved solids) of a water tank over the campus 5G network and raises an
alert when the water stops behaving the way that tank normally does: a leak, contamination,
dilution, or a sensor problem.

```
TDS probe → sensor node (Node-4) → RUTX50 gateway → 5G → MQTT broker (broker.emqx.io)
        → tank_detector.py on the VM → terminal, logs/*.csv, alert topic → alert_popup.py
```

TDS cannot detect bacteria. An alert means "go and check this tank" (chlorine / bacteria test),
not "the water is unsafe".

---

## 1. Files

| File | What it does | Run it? |
|---|---|---|
| `tank_detector.py` | Main program. Receives readings, learns normal, runs all alert rules, logs everything | **Yes, always** |
| `alert_popup.py` | Shows a pop-up window (with a beep) for each alert | Yes for getting alerts, second tab |
| `simulate_lab.py` | Runs the whole test plan on simulated data. No sensor or network needed | To check the code |
| `mix_calc.py` | Works out how many mL of salt water to add for each leak test | Before lab tests |
| `publish_readings.py` | Sensor-box program for a Raspberry Pi with its own TDS sensor | **Not needed**: Node-4 already publishes |

---

## 2. Setup (once per VM)

```bash
cd ~/tank_tds                                  # the folder with the .py files
sudo apt update
sudo apt install -y python3-venv python3-tk    # venv tool + window library for pop-ups
python3 -m venv venv                           # create the virtual environment
source venv/bin/activate                       # turn it on: prompt starts with (venv)
pip install paho-mqtt                          # MQTT library
```

Warnings about `deb.anydesk.com` during `apt update` are harmless (they are about AnyDesk).

**Every new terminal tab**, before running anything:

```bash
cd ~/tank_tds
source venv/bin/activate
```

If you forget, you get `ModuleNotFoundError: No module named 'paho'`.

---

## 3. Quick start (a lab session)

| Tab | Command | Purpose |
|---|---|---|
| 1 | `python3 tank_detector.py --discover 'iot/Node-4/tds'` | Check the sensor gives real values (Ctrl+C to stop) |
| 1 | `python3 tank_detector.py --node "t1 tds=iot/Node-4/tds air=iot/Node-4/temp" --set sample_s=13 --set learn_n=20 --verbose` | Start the detector |
| 2 | `python3 alert_popup.py` | Pop-ups for warnings and criticals |
| 3 | pause / reset / relearn commands (section 6) | Control the detector between tests |

Wait until tab 1 shows `learning=False` (about 4–5 minutes) before starting any test.
Press **Ctrl+C** to stop any program.

---

## 4. `tank_detector.py`

### 4.1 Discover mode: see what the node sends

```bash
python3 tank_detector.py --discover 'iot/Node-4/#'
```

Prints every raw message and does nothing else (no checking, no logs). `#` means "every topic
under Node-4"; use `'iot/Node-4/tds'` for TDS only.

```
[21:16:05] iot/Node-4/tds  ->  b'  0.00'
 time       topic                value (b'…' = raw bytes)
```

`0.00` on the TDS topic means the probe is dry or not connected. Node-4 topics: `tds`, `temp` (air),
`humi`, and `N`, `P`, `K` (soil sensor, not used here).

### 4.2 Running the detector

```bash
python3 tank_detector.py --node "t1 tds=iot/Node-4/tds air=iot/Node-4/temp" \
        --set sample_s=13 --set learn_n=20 --verbose
```

| Part | Meaning |
|---|---|
| `--node "…"` | Read a sensor node directly. First word = tank name |
| `t1` | Tank name used in the output, logs and topics |
| `tds=<topic>` | Topic with the TDS value (required) |
| `air=<topic>` | Air-temperature topic. Logged only; also used for the HOT notice if there is no water probe |
| `water=<topic>` | Water-temperature topic (waterproof DS18B20). Turns on the 25 °C correction and the WTEMP check |
| `--set sample_s=13` | Seconds between the node's readings (Node-4 sends TDS about every 13 s) |
| `--set learn_n=20` | Good readings used to learn normal (20 × 13 s ≈ 4.5 min) |
| `--verbose` | Print one line per reading, not just alerts |

Several tanks: repeat `--node`, e.g. `--node "t1 tds=…" --node "t2 tds=…"`. With two or more tanks,
rules E and SOURCE switch on.

The detector runs until Ctrl+C. Restarting it relearns the normal level.

### 4.3 All options

| Option | Default | Meaning |
|---|---|---|
| `--broker` | `broker.emqx.io` | MQTT broker address (`localhost` = a Mosquitto broker on the VM) |
| `--port` | `1883` | Broker port (standard plain MQTT) |
| `--user`, `--password` | none | Only if the broker needs a login |
| `--prefix` | `bitsgoa/tanks` | Start of the alert / command topics |
| `--mode` | `lab` | `lab` = timings in minutes; `field` = 14-day learning, 3-day memory |
| `--logdir` | `logs` | Folder for the CSV files (relative to where you start the program) |
| `--tds-compensated` | off | The sensor already corrects to 25 °C, so don't correct again |
| `--sensor-time` | off | Use the timestamp in JSON readings instead of the VM clock |
| `--verbose` | off | One line per reading |
| `--discover PATTERN` | — | Only print raw messages (section 4.1) |
| `--set KEY=VALUE` | — | Change a setting (table below). Can be repeated |

### 4.4 Settings you can change with `--set`

| Key | Lab default | Effect |
|---|---|---|
| `sample_s` | 10 | Seconds between readings |
| `learn_n` | 90 | Readings in the learning phase |
| `baseline_tau_s` | 1800 | Baseline memory time τ (30 min). Bigger = catches slower leaks, more drift alarms |
| `sigma_floor` | 2 | Smallest σ in ppm. Bigger = calmer |
| `z_warn` / `z_crit` | 4 / 8 | Rule C warning / critical limits |
| `change_window_s` | 120 | Rule B compares with this many seconds ago |
| `change_min_ppm` | 15 | Rule B's minimum change |
| `cusum_k` / `cusum_h` | 0.75 / 5 | Rule D allowance / alarm limit |
| `fixed_warn` | 500 | Rule A limit (ppm) |
| `stale_s` | 60 | "No data" alert after this many seconds |
| `clear_n` | 12 | Normal readings in a row before an alert clears |
| `cooldown_s` | 300 | Silence before the same alert can repeat |
| `hot_c` / `hot_s` | 30 / 120 | HOT: above this °C for this many seconds |

Examples (add to the end of the normal detector command in 4.2):

```bash
... --set sigma_floor=3                  # rule C warns at 12 ppm instead of 8
... --set cooldown_s=60                  # repeat tests after 1 min
... --logdir logs_27nov                  # separate logs for this day
... --broker localhost                   # use the VM's own Mosquitto
```

---

## 5. Reading the output

### 5.1 Status lines

| Line | Meaning |
|---|---|
| `Connected to broker.emqx.io (Success)` | Reached the broker |
| `listening on iot/Node-4/tds  (tds for tank t1)` | Subscribed to the node's topic |
| `Connection refused by …` | Wrong broker address or login |
| `Disconnected from broker (…); retrying automatically` | Network dropped (or you pressed Ctrl+C) |
| `[01:53:10] t1  command: {'cmd': 'reset'}` | A pause/reset/relearn command arrived |
| `Bad message on <topic>: …` | A message that was not a number was skipped |

### 5.2 Reading line (with `--verbose`)

```
t1  raw=19.47 water=NoneC tds25=19.5 baseline=26.32 sigma=2.0 z=-6.44 learning=False
```

| Field | Meaning |
|---|---|
| `raw` | TDS exactly as the node sent it (ppm) |
| `water` | Water temperature °C. `None` = no water probe, so no correction |
| `tds25` | TDS corrected to 25 °C (= raw without a probe). The rules use this |
| `baseline` | The tank's learned normal level |
| `sigma` | Normal wobble of the readings (never below 2) |
| `z` | (tds25 − baseline) ÷ sigma. `None` = reading skipped as a sensor fault |
| `learning` | `True` = still learning, rules B/C/D off |

### 5.3 Alert line

```
[01:49:42]  t1  C  WARNING  TDS 13 ppm vs normal 26 +/- 2.0: z = -6.4 (lower than normal)
  time      tank rule level  message
```

| Level | Colour (pop-up) | Meaning |
|---|---|---|
| `WATCH` | yellow | Notice: HOT, WTEMP, SOURCE |
| `WARNING` | orange | Something is wrong: check the tank or sensor |
| `CRITICAL` | red | Large change, sensor at its limit, or only this tank changed |
| `CLEARED` | green | Back to normal after 12 normal readings in a row (~2.5 min) |

An alert that gets worse prints again at the higher level. The same rule will not repeat at the
same or lower level within 5 minutes (cooldown).

---

## 6. Controlling the detector while it runs

From a second tab (venv on). The detector listens on `bitsgoa/tanks/<tank>/cmd`.

```bash
# reset: clear alarms, keep the learned normal level (refilled with the same water)
python3 -c 'import paho.mqtt.publish as p; p.single("bitsgoa/tanks/t1/cmd", "{\"cmd\": \"reset\"}", hostname="broker.emqx.io", qos=1)'

# relearn: forget everything and learn again (water with a different TDS)
python3 -c 'import paho.mqtt.publish as p; p.single("bitsgoa/tanks/t1/cmd", "{\"cmd\": \"relearn\"}", hostname="broker.emqx.io", qos=1)'

# pause for 5 minutes: rules B, C, D ignore changes (pouring, stirring, moving the probe)
python3 -c 'import paho.mqtt.publish as p; p.single("bitsgoa/tanks/t1/cmd", "{\"cmd\": \"pause\", \"minutes\": 5}", hostname="broker.emqx.io", qos=1)'
```

`reset` closes alarms silently (no CLEARED lines) and clears the cooldown.
Between leak tests: **pause → empty and refill → reset**.

---

## 7. Alert rules

| Rule | Catches | Fires when (lab mode) | Level |
|---|---|---|---|
| **A** | Unsafe water | > 500 ppm for 3 readings (BIS IS 10500); ≥ 990 ppm = sensor limit | warning / critical |
| **B** | Sudden change | > 15 ppm (or 4σ) change vs 2 min ago, on 2 readings | warning |
| **C** | Far from normal | \|z\| > 4 for 5 readings (≈ 8 ppm); \|z\| > 8 for 2 (≈ 16 ppm) | warning / critical |
| **D** | Small lasting change | CUSUM total > 5 (slow drips, small leaks) | warning |
| **SENSOR** | Sensor problem | ≤ 5 ppm, no data 60 s, same value 60 times, or jumping > 20 ppm | warning |
| **HOT** | Warm water | > 30 °C for 2 min (water probe, else air temperature) | watch |
| **WTEMP** | Broken water probe | reads −127 °C, 85 °C, or outside 0–55 °C | watch |
| **E** | Only this tank changed | needs 2+ tanks | critical |
| **SOURCE** | All tanks changed together | needs 2+ tanks; B/C/D turned down to watch | watch |

B = how **fast**, C = how **far**, D = **small but lasting**. A, SENSOR and HOT work during
learning; B, C and D start when `learning=False` and are off while paused.

### The maths

```
temperature:  tds25 = raw / (1 + 0.02 × (T − 25))
baseline:     b ← b + α (x − b),   α = 1 − e^(−Δt/τ),  τ = 30 min (lab)   [frozen during alarms]
noise:        σ = max(2, 1.4826 × median|r − median(r)|),  r = last 90 gaps (x − b)
distance:     z = (x − b) / σ
rule B:       Δ = median(last 3) − median(≈2 min ago),  alarm if |Δ| > max(4σ, 15)
rule D:       S⁺ ← max(0, S⁺ + z − 0.75),  S⁻ ← max(0, S⁻ − z − 0.75),  alarm if > 5
```

---

## 8. `alert_popup.py`

```bash
python3 alert_popup.py --test                            # sample pop-ups, checks windows work
python3 alert_popup.py                                   # real alerts: warning + critical
python3 alert_popup.py --levels watch warning critical   # also HOT / WTEMP / SOURCE
```

Options: `--broker`, `--port`, `--user`, `--password`, `--prefix` (same defaults as the detector),
`--levels`. One window per tank + rule; it updates when the alert gets worse and turns green when it
clears (click OK to close). It only shows what `tank_detector.py` sends, so the detector must be
running. Needs `python3-tk` (`sudo apt install -y python3-tk`).

---

## 9. Log files

Saved in `logs/` (from `~/tank_tds`: `/home/user/tank_tds/logs/`). Appended, never overwritten;
saved after every row.

**`readings_t1.csv`**: one row per TDS reading

```
time,tds_raw,water_temp,tds_25c,corrected,air_temp,baseline,sigma,z,cusum_pos,cusum_neg,learning,frozen
2026-11-27 01:50:02,13.75,,13.8,False,24.7,26.32,2.0,-6.28,0.0,12.4,False,True
```

Empty value (`,,`) = nothing to record (no water probe, or a skipped sensor-fault reading).
`frozen=True` = baseline paused because an alarm is active.

**`alerts.csv`**: one row per alert event (time only, no date)

```
time,tank,rule,level,message
01:49:42,t1,C,warning,TDS 13 ppm vs normal 26 +/- 2.0: z = -6.4 (lower than normal)
```

```bash
tail -20 logs/alerts.csv        # recent alerts
```

---

## 10. Testing

### 10.1 Simulator (no hardware)

```bash
python3 simulate_lab.py                  # full test plan, two tanks
python3 simulate_lab.py --warm-test      # false alarms on warm afternoons, with vs without correction
python3 simulate_lab.py --no-correction  # test plan ignoring the water probe
python3 simulate_lab.py --one-tank       # single tank (no rule E / SOURCE)
python3 simulate_lab.py --csv sim.csv    # also save every reading
```

Covers: leaks of 2/5/10/20 %, a slow drip, rainwater dilution, a source change (both tanks),
probe out of water, water probe unplugged, and a warm afternoon (25 → 33 °C). Expected: every leak
caught; the warm test shows 0 false alarms with correction and 21 without.

### 10.2 Planning a lab leak test

```bash
python3 mix_calc.py --tank-litres 2 --base 200 --dirty 700
python3 mix_calc.py --tank-litres 2 --base 200 --dirty 700 --fractions 6 --drip-ml-min 2
```

`--base` = tank water ppm, `--dirty` = salt stock ppm (measure both on the day). Output columns:
leak %, mL to add, expected ppm, change, which rules should fire. Formula: add = f × V / (1 − f).

### 10.3 Lab test cases (salt water)

Prepare: tank water ~150–250 ppm (pinch of salt in a big batch), salt stock ~600–800 ppm
(≈ 0.6 g salt per litre, dissolved first, never dry salt in the tank), plain RO water for dilution.

| # | Test | What to do | Expect |
|---|---|---|---|
| 1 | Quiet tank | Nothing for 15–20 min | No alerts |
| 2 | Small step (D) | Add ~+5 ppm | D only |
| 3 | Sudden rise (B) | Pour ~+30 ppm at once, stir | B, D, C critical; B clears after ~4 min |
| 4 | Leaks 5/10/20 % | Pour the mix_calc amounts | C, D (+B for larger) |
| 5 | Slow drip | ~2 mL/min for 20 min | D first (~5–7 min), C later, no B |
| 6 | Dilution | Pour 15 % RO water | Alerts for a fall |
| 7 | Over the limit | Keep adding until > 500 ppm | Rule A |
| 8 | Probe out | Lift the probe out for 1 min | SENSOR, then cleared |
| 9 | Data stops | Unplug the node for 2 min | SENSOR "No data" |
| 10 | HOT | Warm the node's air sensor above 30 °C for 2 min | HOT watch |

Not testable with one node and no water probe: E, SOURCE, WTEMP, temperature correction
(shown in the simulator).

Tips: wait for `learning=False`; wait 5 min between repeats of the same rule (cooldown); note the
time of every pour; keep the probe hanging 2–3 cm from the walls and bottom.

---

## 11. Troubleshooting

| Problem | Fix |
|---|---|
| `ModuleNotFoundError: No module named 'paho'` | `source venv/bin/activate` (prompt must show `(venv)`) |
| `No module named 'tkinter'` | `sudo apt install -y python3-tk` |
| TDS always `0.00` | Probe dry or unplugged: check the probe plug, board LED, signal wire; restart the node |
| TDS only ~10–20 ppm | Very pure (RO) water: use tap water or add a pinch of salt |
| Stuck on `learning=True` | Learning only counts good readings (> 5 ppm); fix the sensor, then `relearn` |
| Wrong baseline | Send `relearn` once the probe is in the test water |
| Alert didn't show a second time | 5-minute cooldown; wait or use `--set cooldown_s=60` |
| `B CLEARED` but water still wrong | Normal: B is about speed. C and D stay active |
| Noisy readings | Probe touching metal / a wall, air bubble, loose wire |
| No pop-ups | Detector not running, or alert is `watch` (use `--levels watch warning critical`) |

---

## 12. Limitations

- TDS does not detect bacteria; alerts should trigger chlorine / bacteriological tests.
- broker.emqx.io is public and port 1883 is unencrypted: fine for a lab demo, not for deployment.
- Without a waterproof probe there is no 25 °C correction (raw TDS is used).
- τ, k, h and σ_min are engineering choices; tune them on long-term data from real tanks.
