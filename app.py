"""app.py - the one program behind the dashboard.

It runs, in ONE process:
   - the Cube (cube.py) and its connection, kept alive by itself (plug / unplug as often as you like)
   - the joystick (joy_main.py) -> Cube, with the safety rule below
   - the Jetson over SSH (connect, start / stop the camera script, read its temperatures)
   - a small web server: the dashboard pages, a live stream of the data, and the buttons' commands

Run:    python app.py                 then open  http://localhost:5000  (other computers: http://<this PC's IP>:5000)
Stop:   Ctrl+C                        (neutral controls are sent and the Cube is disarmed on the way out)
Needs in this folder:  cube.py, cube_settings.json, joy_main.py, joystick_settings.json, app_settings.json, static/

SAFETY RULE: while the joystick is not plugged in, zeros are sent AND the Cube is disarmed (checked every second, so
arming from the dashboard without a joystick is undone too). "Disable joystick" in the dashboard sends zeros but does NOT
disarm. For bench tests without a joystick set  "disarm_without_joystick": false  in app_settings.json.

HOW THE PAGES TALK TO IT
   GET  /api/stream           live data (Server-Sent Events, 10 times a second) + new log lines
   POST /api/arm  /api/disarm  /api/mode {"name": "MANUAL"}  /api/joystick {"enabled": true}
   POST /api/jetson/connect | disconnect | start_cameras | stop_cameras | refresh_temperatures
   POST /api/jetson/fan/mode {"mode": "auto" | "maximum"}
"""
import json
import os
import signal
import sys
import threading
import time

from flask import Flask, Response, jsonify, request
from jetson import Jetson

HERE = os.path.dirname(os.path.abspath(__file__))
APP_SETTINGS_FILE = os.path.join(HERE, "app_settings.json")
STATIC_DIR = os.path.join(HERE, "static")

DEFAULTS = {
    "cube": {"connection": "COM8", "baud": 115200, "retry_s": 2, "lost_s": 5},
    "joystick": {"rate_hz": 50, "disarm_without_joystick": True},
    "web": {"host": "0.0.0.0", "port": 5000},
    "jetson": {"host": "192.168.137.132", "port": 22, "user": "jet", "password": "jet", "key_file": "",
               "start_cmd": "", "stop_cmd": "", "check_cmd": "", "temps_cmd": "",
               "fan_auto_cmd": "", "fan_manual_cmd": "",
               "camera_ports": [8081, 8082, 8083, 8084], "camera_stream_path": "/stream",
               "auto_connect": True, "auto_start_cameras": True, "auto_retry_s": 3,
               "poll_s": 1, "connect_timeout_s": 6},
}


# ======================================================================================
# PART 1: settings
# ======================================================================================
def load_app_settings(path=APP_SETTINGS_FILE):
    """Read app_settings.json. Anything missing uses the default."""
    try:
        with open(path, encoding="utf-8") as f:
            user = json.load(f)
    except FileNotFoundError:
        raise FileNotFoundError(f"Settings file not found: {path}")
    except json.JSONDecodeError as e:
        raise ValueError(f"app_settings.json is not valid JSON: {e} (check for a missing comma or quote)")
    settings = {}
    for section, values in DEFAULTS.items():
        merged = dict(values)
        merged.update({k: v for k, v in user.get(section, {}).items() if not k.startswith("_")})
        settings[section] = merged
    return settings


# ======================================================================================
# PART 2: a log that every open page can read from its own position
# (the Cube class's pop_events() gives each line to ONE reader; with several pages open they would steal from each other)
# ======================================================================================
class EventLog:
    def __init__(self, keep=500):
        self._lock = threading.Lock()
        self._items = []                 # [(id, text)]
        self._next = 1
        self._keep = keep

    def add(self, text):
        with self._lock:
            self._items.append((self._next, str(text)))
            self._next += 1
            del self._items[:-self._keep]

    def last_id(self):
        with self._lock:
            return self._next - 1

    def since(self, last_seen):
        """(the lines newer than last_seen, the new last_seen)"""
        with self._lock:
            new = [[i, t] for i, t in self._items if i > last_seen]
            return new, (new[-1][0] if new else last_seen)


# ======================================================================================
# PART 3: Jetson SSH operations are implemented in jetson.py


# ======================================================================================
# PART 4: the Cube connection and the joystick (the same two loops as in joy_cube_test.py)
# ======================================================================================
class Vehicle:
    def __init__(self, settings, cube_log):
        from cube import Cube
        from joy_main import Joystick
        self._settings = settings
        self.log = cube_log
        self.cube = Cube()
        self.joy = None                          # works with no joystick plugged in
        self.joystick_enabled = True
        self.joystick_connected = None                   # None until the first reading
        self.sent = [0.0] * 5                            # what is really being sent: surge, sway, heave, yaw, roll
        self._stop = threading.Event()
        self._threads = [threading.Thread(target=self._connection_loop, name="connection", daemon=True),
                         threading.Thread(target=self._joystick_loop, name="joystick", daemon=True),
                         threading.Thread(target=self._events_loop, name="events", daemon=True)]

    def start(self):
        for t in self._threads:
            t.start()

    def stop(self):
        """Shutdown in the right order: no more sticks, then neutral + disarm while the link is still open, then close it."""
        self._stop.set()
        self._threads[1].join(timeout=1.5)
        self.cube.close()
        self._threads[0].join(timeout=2.0)

    def set_joystick_enabled(self, on):
        on = bool(on)
        if on != self.joystick_enabled:
            self.joystick_enabled = on
            if on:
                self.joy.js = None                       # look for the joystick again from scratch
            self.log.add("Joystick enabled" if on else "Joystick disabled: zeros are sent, buttons are ignored")
        return True

    # ------------------------------------------------------------ thread: keep the Cube connection alive
    def _connection_loop(self):
        from pymavlink import mavutil
        c = self._settings["cube"]
        master, not_connected_since, last_error = None, None, 0.0
        try:
            while not self._stop.is_set():
                if master is None:
                    try:
                        master = mavutil.mavlink_connection(c["connection"], baud=c["baud"])
                        self.cube.attach(master)
                        not_connected_since = time.monotonic()
                        self.log.add(f"Port {c['connection']} opened, waiting for the Cube ...")
                    except Exception as e:
                        master = None
                        if time.monotonic() - last_error > 30:          # say it now and then, not every 2 seconds
                            last_error = time.monotonic()
                            self.log.add(f"Cannot open {c['connection']}: {type(e).__name__}: {e}")
                        self._stop.wait(c["retry_s"])
                        continue
                if self.cube.get_data()["connected"]:
                    not_connected_since = None
                else:
                    if not_connected_since is None:
                        not_connected_since = time.monotonic()
                    if time.monotonic() - not_connected_since > c["lost_s"]:
                        self.cube.detach()                              # dead for too long: close and search again
                        self._close_port(master)
                        master = None
                        self.log.add(f"No Cube on {c['connection']}: searching again")
                        self._stop.wait(1.0)
                self._stop.wait(0.5)
        finally:
            if master is not None:
                try:
                    master.close()
                except Exception:
                    pass
    def _close_port(self, master, timeout=2.0):
        """Close a port that may be dead. Runs in its own thread, so a close that hangs cannot freeze the reconnect loop."""
        def work():
            try:
                master.close()
            except Exception:
                pass
            try:
                master.port.close()          # belt and braces: pymavlink keeps the pyserial object here
            except Exception:
                pass
        t = threading.Thread(target=work, name="port-close", daemon=True)
        t.start()
        t.join(timeout)
        if t.is_alive():
            self.log.add("Closing the old port is taking too long, continuing anyway")
    # ------------------------------------------------------------ thread: joystick -> Cube (+ the safety rule)
    def _read_joystick(self):
        """(connected, message or None). While disabled nothing but 'is it plugged in' is read, so buttons do nothing."""
        import pygame
        if self.joystick_enabled:
            m = self.joy.update()
            return self.joy.js is not None, m
        pygame.event.pump()
        pygame.event.clear()
        return pygame.joystick.get_count() > self.joy.settings.get("joystick_index", 0), None
    def _set_driving_mode(self,mode):
        if self.joy == None:return False
        else: return self.joy.set_driving_mode(mode)
    def _joystick_loop(self):
        from joy_main import Joystick
        self.joy = Joystick()
        period = 1.0 / self._settings["joystick"]["rate_hz"]
        was_connected, last_disarm, last_note = None, 0.0, 0.0
        disarm_rule = self._settings["joystick"]["disarm_without_joystick"]
        while not self._stop.is_set():
            try:
                connected, m = self._read_joystick()
                live = connected and m is not None                      # sticks and buttons count
                values = ([m["surge"], m["sway"], m["heave"], m["yaw"], m["roll"]] if live else [0.0] * 5)
                self.cube.set_manual(*values)                           # also zeros: keeps the control stream alive
                self.sent = [float(v) for v in values]
                if live:
                    for i in range(4):
                        self.cube.set_relay(i, m[f"Relay_{i + 1}"] == 1)
                    if m["Arm_toggle"] == 1:
                        self.cube.toggle_arm()

                # ---- joystick plugged / unplugged
                if connected != was_connected:
                    if connected:
                        self.log.add("Joystick connected")
                    elif was_connected:
                        self.log.add("Joystick DISCONNECTED: zeros are sent" + (", disarming" if disarm_rule else ""))
                        self.joystick_connected == False
                    else:
                        self.log.add("No joystick found")
                    was_connected = connected
                self.joystick_connected = connected
                now = time.monotonic()
                if disarm_rule and not connected and now - last_disarm > 1.0 and self.cube.get_data()["armed"] and self.cube.get_data()["mode"] == "MANUAL":
                    last_disarm = now                                   # repeated every second until the Cube really is disarmed
                    self.cube.disarm()
                    if now - last_note > 10 and was_connected is False:
                        last_note = now
                        self.log.add("Armed without a joystick: disarming")
            except Exception as e:
                self.log.add(f"Joystick thread error: {type(e).__name__}: {e}")
                self.sent = [0.0] * 5
                self.joystick_connected == False
                try:
                    self.cube.set_manual(0, 0, 0, 0, 0)
                except Exception:
                    pass
                self._stop.wait(1.0)
            self._stop.wait(period)

    # ------------------------------------------------------------ thread: Cube messages -> the shared log
    def _events_loop(self):
        while not self._stop.is_set():
            for text in self.cube.pop_events():
                self.log.add(text)
            self._stop.wait(0.2)


# ======================================================================================
# PART 5: the web server
# ======================================================================================
def create_app(vehicle, jetson, cube_log, jetson_log):
    app = Flask(__name__, static_folder=STATIC_DIR, static_url_path="")

    @app.route("/")
    def index():
        return app.send_static_file("index.html")
        print(app.url_map)

    def snapshot():
        """The same keys as MockBackend.get_data() in static/backend.js."""
        d = vehicle.cube.get_data()
        d["motors"] = d["motors"][:6] if d["motors"] else None          # the page shows M1..M6
        d["jetson"], d["jetson_cpu_c"], d["jetson_gpu_c"] = jetson.state()
        d["jetson_camera_urls"] = jetson.camera_urls()
        d["joystick_enabled"] = vehicle.joystick_enabled
        d["joystick_connected"] = vehicle.joystick_connected
        d["sent"] = list(vehicle.sent)
        joy = vehicle.joy
        d["driving_modes"] = list(joy.modes_list) if joy is not None else []
        d["driving_mode"] = joy.modes_list[joy.current_mode_id] if joy is not None else None
        return d

    @app.route("/api/stream")
    def stream():
        host = request.host.rsplit(":", 1)[0]   # the address this browser used to reach us
        def generate():
            seen_cube, seen_jetson = cube_log.last_id(), jetson_log.last_id()   # a new page starts with an empty log
            yield "retry: 1000\n\n"
            while True:
                ev, seen_cube = cube_log.since(seen_cube)
                jev, seen_jetson = jetson_log.since(seen_jetson)
                d = snapshot()
                # show the color corrected streams from color.py instead of the raw Jetson ones
                d["jetson_camera_urls"] = [f"http://{host}:{9081 + i}/stream" for i in range(len(d["jetson_camera_urls"]))]
                yield "data: " + json.dumps({"d": d, "ev": ev, "jev": jev}) + "\n\n"
                time.sleep(0.1)
        return Response(generate(), mimetype="text/event-stream",
                        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    def answer(ok):
        return jsonify(ok=bool(ok))

    @app.post("/api/arm")
    def arm():
        return answer(vehicle.cube.arm())

    @app.post("/api/disarm")
    def disarm():
        return answer(vehicle.cube.disarm())

    @app.post("/api/mode")
    def mode():
        return answer(vehicle.cube.set_mode((request.get_json(silent=True) or {}).get("name", "")))

    @app.post("/api/joystick")
    def joystick():
        return answer(vehicle.set_joystick_enabled((request.get_json(silent=True) or {}).get("enabled", True)))
    @app.post("/api/driving_mode")
    def driving_mode():
        name = (request.get_json(silent=True) or {}).get("name", "")
        ok = vehicle._set_driving_mode(name)
        return answer(ok)

    @app.post("/api/jetson/<action>")
    def jetson_action(action):
        actions = {"connect": jetson.connect, "disconnect": jetson.disconnect,
                   "start_cameras": jetson.start_cameras, "stop_cameras": jetson.stop_cameras,
                   "refresh_temperatures": jetson.refresh_temperatures}
        if action not in actions:
            return answer(False), 404
        if not actions[action]():
            return jsonify(ok=False, error=f"Jetson action '{action}' was not accepted"), 409
        return answer(True)

    @app.post("/api/jetson/fan/mode")
    def jetson_fan_mode():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or payload.get("mode") not in ("auto", "maximum"):
            return jsonify(ok=False, error="mode must be auto or maximum"), 400
        if not jetson.set_fan_mode(payload["mode"]):
            return jsonify(ok=False, error="Fan mode was not accepted"), 409
        return answer(True)

    return app


# ======================================================================================
# MAIN
# ======================================================================================
def main():
    settings = load_app_settings()
    cube_log, jetson_log = EventLog(), EventLog()
    vehicle = Vehicle(settings, cube_log)
    jetson = Jetson(settings["jetson"], jetson_log)
    app = create_app(vehicle, jetson, cube_log, jetson_log)

    def on_terminate(*_):
        raise KeyboardInterrupt                           # closing the window / kill: shut down the same way as Ctrl+C
    signal.signal(signal.SIGTERM, on_terminate)
    vehicle.start()
    jetson.start_auto_connect()
    web = settings["web"]
    print(f"Dashboard: http://localhost:{web['port']}   (Ctrl+C to stop)")
    try:
        app.run(host=web["host"], port=web["port"], threaded=True, use_reloader=False)
    except KeyboardInterrupt:
        pass
    finally:
        print("\nShutting down ...")
        jetson.stop_auto_connect()
        jetson.disconnect(manual=False)
        vehicle.stop()
        print("Done.")


if __name__ == "__main__":
    main()