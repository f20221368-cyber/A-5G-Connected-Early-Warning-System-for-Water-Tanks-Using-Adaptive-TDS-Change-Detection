#!/usr/bin/env python3
"""
alert_popup.py - Shows a pop-up window on screen for every tank alert.

Run it in its own terminal tab while tank_detector.py is running. It listens to the
alerts the detector publishes (<prefix>/<tank>/alert) and opens a window for each
warning or critical alert, with a beep. One window per tank + rule: if the same alert
gets worse it updates that window instead of opening another; when the detector says
the alert has cleared, the window turns green and says so.

Needs Tkinter (once):  sudo apt install -y python3-tk

  python3 alert_popup.py                      # warnings + criticals
  python3 alert_popup.py --levels watch warning critical   # also the softer 'watch' notices
  python3 alert_popup.py --test               # show a sample pop-up, no MQTT needed
"""
import argparse
import json
import queue
import time
import tkinter as tk

COLOURS = {                 # background, text
    "critical": ("#b71c1c", "white"),
    "warning": ("#f57c00", "black"),
    "watch": ("#fbc02d", "black"),
    "cleared": ("#2e7d32", "white"),
}

RULE_NAMES = {
    "A": "Above the safe limit",
    "B": "Fast change",
    "C": "Far from normal",
    "D": "Slow, lasting change",
    "E": "Only this tank changed",
    "SENSOR": "Sensor problem",
    "WTEMP": "Water-temperature probe problem",
    "HOT": "Hot water",
    "SOURCE": "Supply change",
}


class PopupManager:
    def __init__(self, root, levels):
        self.root = root
        self.levels = set(levels)
        self.windows = {}           # (tank, rule) -> (Toplevel, widgets)

    def show(self, alert):
        tank = str(alert.get("tank", "?"))
        rule = str(alert.get("rule", "?"))
        level = str(alert.get("level", "?"))
        key = (tank, rule)
        if level == "cleared":
            if key in self.windows:
                self._fill(key, alert)        # turn the open window green
            return
        if level not in self.levels:
            return
        if key not in self.windows or not self.windows[key][0].winfo_exists():
            self._create(key)
        self._fill(key, alert)
        win = self.windows[key][0]
        win.deiconify()
        win.lift()
        win.attributes("-topmost", True)
        self.root.bell()

    def _create(self, key):
        win = tk.Toplevel(self.root)
        win.geometry(f"+{120 + 30 * (len(self.windows) % 8)}+{120 + 30 * (len(self.windows) % 8)}")
        win.resizable(False, False)
        title = tk.Label(win, font=("Sans", 16, "bold"), padx=20, pady=10, anchor="w", justify="left")
        title.pack(fill="x")
        body = tk.Label(win, font=("Sans", 12), padx=20, pady=10, wraplength=520,
                        anchor="w", justify="left")
        body.pack(fill="x")
        stamp = tk.Label(win, font=("Sans", 10), padx=20, anchor="w")
        stamp.pack(fill="x")
        btn = tk.Button(win, text="OK", width=10, command=lambda: self._close(key))
        btn.pack(pady=12)
        win.protocol("WM_DELETE_WINDOW", lambda: self._close(key))
        self.windows[key] = (win, (title, body, stamp))

    def _fill(self, key, alert):
        win, (title, body, stamp) = self.windows[key]
        tank, rule = key
        level = str(alert.get("level", "?"))
        bg, fg = COLOURS.get(level, ("#555555", "white"))
        name = RULE_NAMES.get(rule, rule)
        win.title(f"Tank {tank}: {level.upper()}")
        heading = f"{level.upper()} - tank {tank}" if tank != "ALL" else f"{level.upper()} - all tanks"
        title.config(text=f"{heading}\nRule {rule}: {name}", bg=bg, fg=fg)
        body.config(text=str(alert.get("message", "")))
        ts = alert.get("ts")
        when = time.strftime("%H:%M:%S", time.localtime(float(ts))) if ts else time.strftime("%H:%M:%S")
        stamp.config(text=("Cleared at " if level == "cleared" else "Raised at ") + when)
        for w in (win, body, stamp):
            w.config(bg=bg)
        body.config(fg=fg)
        stamp.config(fg=fg)

    def _close(self, key):
        win = self.windows.pop(key, (None,))[0]
        if win is not None and win.winfo_exists():
            win.destroy()


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--broker", default="broker.emqx.io")
    p.add_argument("--port", type=int, default=1883)
    p.add_argument("--user")
    p.add_argument("--password")
    p.add_argument("--prefix", default="bitsgoa/tanks")
    p.add_argument("--levels", nargs="+", default=["warning", "critical"],
                   choices=["watch", "warning", "critical"], help="which alert levels open a pop-up")
    p.add_argument("--test", action="store_true", help="show sample pop-ups without MQTT")
    args = p.parse_args()

    root = tk.Tk()
    root.title("Tank alerts")
    status = tk.Label(root, text="Starting...", font=("Sans", 11), padx=16, pady=10, justify="left")
    status.pack()
    tk.Button(root, text="Quit", command=root.destroy).pack(pady=(0, 10))
    popups = PopupManager(root, args.levels)
    inbox = queue.Queue()           # MQTT thread -> GUI thread (Tkinter must only be used from one thread)

    if args.test:
        now = time.time()
        status.config(text="Test mode: showing sample pop-ups")
        inbox.put({"tank": "t1", "rule": "C", "level": "warning", "ts": now,
                   "message": "TDS 230 ppm vs normal 200 +/- 2.0: z = +15.0 (higher than normal)"})
        root.after(3000, lambda: inbox.put({"tank": "t1", "rule": "C", "level": "critical", "ts": time.time(),
                                            "message": "TDS 250 ppm vs normal 200 +/- 2.0: z = +25.0"}))
        root.after(6000, lambda: inbox.put({"tank": "t1", "rule": "C", "level": "cleared", "ts": time.time(),
                                            "message": "C: back to normal"}))
    else:
        import paho.mqtt.client as mqtt
        topic = f"{args.prefix}/+/alert"

        def on_connect(client, userdata, flags, reason_code, properties=None):
            client.subscribe(topic, qos=1)
            inbox.put({"_status": f"Connected to {args.broker}\nWaiting for alerts on {topic}\n"
                                  f"Pop-ups for: {', '.join(args.levels)}"})

        def on_disconnect(client, userdata, flags, reason_code, properties=None):
            inbox.put({"_status": f"Disconnected from {args.broker} ({reason_code}); retrying..."})

        def on_message(client, userdata, msg):
            try:
                alert = json.loads(msg.payload.decode("utf-8", "replace"))
            except ValueError:
                return
            if isinstance(alert, dict):
                inbox.put(alert)

        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                             client_id=f"tank-popup-{int(time.time()) % 100000}")
        if args.user:
            client.username_pw_set(args.user, args.password)
        client.on_connect = on_connect
        client.on_disconnect = on_disconnect
        client.on_message = on_message
        client.reconnect_delay_set(1, 30)
        client.connect_async(args.broker, args.port, 60)
        client.loop_start()
        status.config(text=f"Connecting to {args.broker}...")

    def pump():
        while True:
            try:
                item = inbox.get_nowait()
            except queue.Empty:
                break
            if "_status" in item:
                status.config(text=item["_status"])
            else:
                popups.show(item)
                print(f"[{time.strftime('%H:%M:%S')}] {item.get('tank')} {item.get('rule')} "
                      f"{item.get('level')}: {item.get('message')}", flush=True)
        root.after(200, pump)

    root.after(200, pump)
    root.mainloop()


if __name__ == "__main__":
    main()
