#!/usr/bin/env python3
"""
publish_readings.py - Runs on the sensor box. Reads the tank sensors and publishes
one JSON reading every few seconds to the MQTT broker on the MEC server VM.

Pick where the TDS value comes from with --source:
  ads1115  TDS board -> ADS1115 converter -> Raspberry Pi I2C (DFRobot formula built in)
  cmd      run any command that prints the TDS in ppm (use this to hook into however
           your sensor node exposes its own reading; ask the lab admin/vendor)
  manual   type readings from a handheld TDS meter (no sensor wiring needed)
  sim      synthetic readings, to test the network path without hardware

Water temperature (for correcting TDS to 25 degC) comes from --water-probe:
  ds18b20  waterproof DS18B20 probe on the Pi's 1-Wire pin (enable 1-Wire in raspi-config)
  sim      simulated (with --source sim); type t32 + Enter to set 32 degC
  none     no probe; the detector then cannot correct TDS for temperature

The box sends the TDS reading UNCORRECTED (as if at 25 degC) plus the water temperature,
and the detector on the VM does the correction, so every tank is corrected the same way.
If your TDS source already corrects for temperature itself (many handheld meters do, "ATC"),
add --tds-compensated so the detector doesn't correct it twice.

Examples:
  python3 publish_readings.py --tank t1 --source sim --water-probe sim --dry-run
  python3 publish_readings.py --tank t1 --source ads1115 --k 1.02 --water-probe ds18b20 --aht
  python3 publish_readings.py --tank t1 --source cmd --cmd "cat /tmp/tds_now"
  python3 publish_readings.py --tank t1 --source manual --tds-compensated

The default broker is broker.emqx.io (the same public broker as the lab's sensor nodes and
tank_detector.py). Pass --broker to use another one.

Message published to <prefix>/<tank>/reading:
  {"ts": 1729760000.0, "src": "ads1115", "tds": 182.4, "tds_compensated": false,
   "water_temp": 28.6, "temp": 27.1, "humidity": 71.0}
  temp/humidity: air, from the AHT25
"""
import argparse
import glob
import json
import random
import statistics
import subprocess
import sys
import time


# ---------------------------------------------------------------- TDS sources
def dfrobot_tds(voltage, k=1.0):
    """DFRobot Gravity TDS formula (GravityTDS library) at 25 degC, i.e. WITHOUT
    temperature correction: the detector applies the correction using the water probe.
    k = calibration factor from the 707 ppm calibration solution."""
    ec = (133.42 * voltage ** 3 - 255.86 * voltage ** 2 + 857.39 * voltage) * k
    return max(0.0, ec * 0.5)


def make_ads1115(channel=0):
    # pip install adafruit-blinka adafruit-circuitpython-ads1x15 ; enable I2C in raspi-config
    import board
    import busio
    import adafruit_ads1x15.ads1115 as ADS
    from adafruit_ads1x15.analog_in import AnalogIn
    ads = ADS.ADS1115(busio.I2C(board.SCL, board.SDA))
    ads.gain = 1  # +/-4.096 V range covers the sensor's 0-2.3 V output
    pin = [ADS.P0, ADS.P1, ADS.P2, ADS.P3][channel]
    return AnalogIn(ads, pin)


def read_ads1115(chan, k, samples=15):
    volts = []
    for _ in range(samples):
        volts.append(chan.voltage)
        time.sleep(0.03)
    v = statistics.median(volts)          # median removes one-off spikes
    return round(dfrobot_tds(v, k), 1), round(v, 4)


def read_cmd(command):
    out = subprocess.run(command, shell=True, capture_output=True, text=True, timeout=10).stdout.strip()
    return round(float(out.split()[0]), 1)


class SimSource:
    """Synthetic tank: true TDS at 25 degC = --sim-base ppm, water at 25 degC.
    Type a number + Enter to add that many ppm (e.g. 20, -15), or t<number> to set the
    water temperature (e.g. t32). The simulated sensor reads ~2% high per degC above 25,
    like a real uncorrected TDS sensor, so you can watch the detector correct it."""
    def __init__(self, base):
        self.level = base
        self.water = 25.0
        self.rng = random.Random()

    def poll_keyboard(self):
        import select
        if select.select([sys.stdin], [], [], 0)[0]:
            line = sys.stdin.readline().strip().lower()
            try:
                if line.startswith("t"):
                    self.water = float(line[1:])
                    print(f"  simulated water now at {self.water:.1f} degC", flush=True)
                else:
                    self.level += float(line)
                    print(f"  simulated tank now at {self.level:.0f} ppm (at 25 degC)", flush=True)
            except ValueError:
                pass

    def read(self):
        self.poll_keyboard()
        raw = self.level * (1 + 0.02 * (self.water - 25.0))
        return round(raw + self.rng.gauss(0, 1.5), 1)

    def water_temp(self):
        return round(self.water + self.rng.gauss(0, 0.05), 2)


class ManualSource:
    """Repeats the last value you typed until you type a new one."""
    def __init__(self):
        self.value = None

    def read(self):
        import select
        while self.value is None:
            self.value = self._ask(block=True)
        if select.select([sys.stdin], [], [], 0)[0]:
            new = self._ask(block=False)
            if new is not None:
                self.value = new
        return self.value

    @staticmethod
    def _ask(block):
        if block:
            print("Enter TDS reading in ppm: ", end="", flush=True)
        line = sys.stdin.readline().strip()
        try:
            return float(line)
        except ValueError:
            print("  not a number, ignored", flush=True)
            return None


# ---------------------------------------------------------------- other sensors
def read_ds18b20():
    """Waterproof DS18B20 on the 1-Wire bus (default GPIO4). Linux exposes it as a file:
    /sys/bus/w1/devices/28-xxxxxxxxxxxx/w1_slave, whose 2nd line ends 't=28625' (= 28.625 degC).
    Returns degC, or None if the probe is missing or the reading failed its checksum."""
    devices = glob.glob("/sys/bus/w1/devices/28-*/w1_slave")
    if not devices:
        return None
    with open(devices[0]) as f:
        lines = f.read().splitlines()
    if len(lines) < 2 or not lines[0].strip().endswith("YES"):   # CRC check failed
        return None
    pos = lines[1].find("t=")
    return None if pos < 0 else round(int(lines[1][pos + 2:]) / 1000.0, 2)


def make_aht():
    # AHT25 on I2C. The AHT20 driver usually works for the AHT25: pip install adafruit-circuitpython-ahtx0
    import board
    import adafruit_ahtx0
    return adafruit_ahtx0.AHTx0(board.I2C())


# ---------------------------------------------------------------- main loop
def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--tank", required=True, help="tank id, e.g. t1")
    p.add_argument("--broker", default="broker.emqx.io")
    p.add_argument("--port", type=int, default=1883)
    p.add_argument("--user")
    p.add_argument("--password")
    p.add_argument("--prefix", default="bitsgoa/tanks")
    p.add_argument("--interval", type=float, default=10.0, help="seconds between readings")
    p.add_argument("--source", choices=["ads1115", "cmd", "manual", "sim"], default="sim")
    p.add_argument("--k", type=float, default=1.0, help="TDS calibration factor (ads1115)")
    p.add_argument("--ads-channel", type=int, default=0)
    p.add_argument("--cmd", help="command that prints the TDS in ppm (source cmd)")
    p.add_argument("--sim-base", type=float, default=180.0)
    p.add_argument("--tds-compensated", action="store_true",
                   help="the TDS source already corrects to 25 degC itself (e.g. a handheld meter with ATC)")
    p.add_argument("--water-probe", choices=["ds18b20", "sim", "none"], default="none")
    p.add_argument("--aht", action="store_true", help="read air temperature and humidity from an AHT25 on I2C")
    p.add_argument("--dry-run", action="store_true", help="print messages instead of publishing")
    args = p.parse_args()

    if args.source == "ads1115":
        chan = make_ads1115(args.ads_channel)
    elif args.source == "cmd" and not args.cmd:
        p.error("--source cmd needs --cmd")
    if args.water_probe == "sim" and args.source != "sim":
        p.error("--water-probe sim only works with --source sim")
    sim = SimSource(args.sim_base) if args.source == "sim" else None
    manual = ManualSource() if args.source == "manual" else None
    aht = make_aht() if args.aht else None

    client = None
    if not args.dry_run:
        import paho.mqtt.client as mqtt
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"tank-{args.tank}")
        if args.user:
            client.username_pw_set(args.user, args.password)
        client.connect(args.broker, args.port, 60)
        client.loop_start()
    topic = f"{args.prefix}/{args.tank}/reading"
    print(f"Publishing to {topic} every {args.interval:.0f} s (TDS: {args.source}, "
          f"water probe: {args.water_probe}). Ctrl+C to stop.", flush=True)
    if args.source == "sim":
        print("Type a number + Enter to change the simulated TDS (e.g. 20 = +20 ppm), "
              "or t<degC> to change the water temperature (e.g. t32).", flush=True)

    try:
        while True:
            start = time.time()
            msg = {"ts": round(start, 1), "src": args.source, "tds_compensated": args.tds_compensated}
            # 1. TDS (uncorrected unless --tds-compensated)
            try:
                if args.source == "ads1115":
                    msg["tds"], msg["volts"] = read_ads1115(chan, args.k)
                elif args.source == "cmd":
                    msg["tds"] = read_cmd(args.cmd)
                elif args.source == "manual":
                    msg["tds"] = manual.read()
                else:
                    msg["tds"] = sim.read()
            except Exception as exc:
                msg["tds"] = None
                msg["error"] = str(exc)[:120]
            # 2. water temperature (for the 25 degC correction)
            if args.water_probe == "ds18b20":
                msg["water_temp"] = read_ds18b20()
            elif args.water_probe == "sim":
                msg["water_temp"] = sim.water_temp()
            # 3. air conditions
            if aht is not None:
                try:
                    msg["temp"] = round(aht.temperature, 1)
                    msg["humidity"] = round(aht.relative_humidity, 1)
                except Exception:
                    pass
            payload = json.dumps(msg)
            if client:
                client.publish(topic, payload, qos=1)
            print(payload, flush=True)
            time.sleep(max(0.0, args.interval - (time.time() - start)))
    except KeyboardInterrupt:
        pass
    finally:
        if client:
            client.loop_stop()
            client.disconnect()


if __name__ == "__main__":
    main()
