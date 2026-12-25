"""color.py - color corrects the Jetson camera streams, with a live control window.

Run next to app.py:   python color.py
Camera 1 -> port 9081, camera 2 -> 9082, ...  The dashboard shows these streams.
Closing the window stops the corrected streams. Settings are saved in color_settings.json.
"""
import json
import os
import threading
import time
import tkinter as tk
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from tkinter import ttk

import cv2
import numpy as np

from app import load_app_settings

FIRST_PORT = 9081
MAX_WIDTH = 640         # frames wider than this are shrunk (lower = faster)
JPEG_QUALITY = 70
SAVE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "color_settings.json")

SLIDERS = [  # key, label, min, max, neutral value
    ("brightness", "Brightness", -100, 100, 0),
    ("contrast", "Contrast", 0.5, 2.0, 1),
    ("gamma", "Gamma", 0.4, 2.5, 1),
    ("saturation", "Saturation", 0, 2.5, 1),
    ("hue", "Hue", -30, 30, 0),
    ("red", "Red", 0.3, 2.5, 1),
    ("green", "Green", 0.3, 2.0, 1),
    ("blue", "Blue", 0.3, 2.0, 1),
    ("recover", "Red recovery", 0, 1.5, 0),
    ("clahe", "Local contrast (slow)", 0, 4, 0),
    ("sharpen", "Sharpness", 0, 2, 0),
]
DEFAULT = {**{s[0]: s[4] for s in SLIDERS}, "on": True, "auto": False}
settings = []           # one dict per camera, read by the video threads on every frame


def correct(img, s, memory):
    """Apply one camera's settings to a BGR frame."""
    h, w = img.shape[:2]
    if w > MAX_WIDTH:
        img = cv2.resize(img, (MAX_WIDTH, h * MAX_WIDTH // w), interpolation=cv2.INTER_AREA)
    if not s["on"]:
        return img

    recover, gains, low, high = s["recover"], np.ones(3), 0.0, 255.0
    if s["auto"]:
        # measure a small copy, then ease toward the result so the picture doesn't flicker
        small = cv2.resize(img, (96, 54), interpolation=cv2.INTER_AREA).astype(np.float32)
        b, g, r = cv2.split(small)
        r = r + 0.8 * max(g.mean() - r.mean(), 0) / 255 * (1 - r / 255) * g
        means = np.array([b.mean(), g.mean(), r.mean()]) + 1e-3
        wb = np.clip(means.mean() / means, 0.6, 1.8)
        balanced = cv2.merge([b * wb[0], g * wb[1], r * wb[2]])
        lo, hi = np.percentile(balanced, (1, 99))
        lo, hi = min(lo, 60), max(hi, 180)                       # don't over-stretch flat scenes
        target = np.array([*wb, lo, hi])
        memory["v"] = target if "v" not in memory else 0.9 * memory["v"] + 0.1 * target
        gains, low, high = memory["v"][:3].copy(), memory["v"][3], memory["v"][4]
        recover += 0.8

    b, g, r = cv2.split(img)
    if recover > 0:                                              # water absorbs red: rebuild it from green
        k = recover * max(cv2.mean(g)[0] - cv2.mean(r)[0], 0) / 255
        r = cv2.add(r, cv2.multiply(cv2.bitwise_not(r), g, scale=k / 255))

    # white balance, levels, gamma, contrast and brightness in one lookup table per channel
    x = np.arange(256, dtype=np.float32)
    tables = []
    for gain in gains * (s["blue"], s["green"], s["red"]):
        v = np.clip((x * gain - low) / (high - low), 0, 1) ** (1 / s["gamma"])
        v = (v - 0.5) * s["contrast"] + 0.5 + s["brightness"] / 255
        tables.append((np.clip(v, 0, 1) * 255).astype(np.uint8))
    out = cv2.LUT(cv2.merge([b, g, r]), cv2.merge(tables).reshape(256, 1, 3))

    if s["saturation"] != 1:
        gray = cv2.cvtColor(cv2.cvtColor(out, cv2.COLOR_BGR2GRAY), cv2.COLOR_GRAY2BGR)
        out = cv2.addWeighted(out, s["saturation"], gray, 1 - s["saturation"], 0)
    if round(s["hue"]):
        hsv = cv2.cvtColor(out, cv2.COLOR_BGR2HSV)
        hsv[..., 0] = (hsv[..., 0].astype(np.int16) + round(s["hue"])) % 180
        out = cv2.cvtColor(hsv, cv2.COLOR_HSV2BGR)
    if s["clahe"] > 0.05:
        l, a, bb = cv2.split(cv2.cvtColor(out, cv2.COLOR_BGR2LAB))
        l = cv2.createCLAHE(clipLimit=s["clahe"], tileGridSize=(8, 8)).apply(l)
        out = cv2.cvtColor(cv2.merge([l, a, bb]), cv2.COLOR_LAB2BGR)
    if s["sharpen"] > 0.05:
        out = cv2.addWeighted(out, 1 + s["sharpen"], cv2.GaussianBlur(out, (0, 0), 2), -s["sharpen"], 0)
    return out


def load_settings(count):
    try:
        with open(SAVE_FILE, encoding="utf-8") as f:
            saved = json.load(f)
    except (OSError, ValueError):
        saved = []
    return [{**DEFAULT, **(saved[i] if i < len(saved) else {})} for i in range(count)]


def save_settings():
    with open(SAVE_FILE, "w", encoding="utf-8") as f:
        json.dump(settings, f, indent=2)


def control_window():
    root = tk.Tk()
    root.title("Camera color correction")
    names = ["All cameras"] + [f"Camera {i + 1}" for i in range(len(settings))]
    target = ttk.Combobox(root, values=names, state="readonly")
    target.current(0)
    target.grid(row=0, column=0, columnspan=3, sticky="ew", padx=8, pady=8)

    on, auto = tk.BooleanVar(), tk.BooleanVar()
    values = {key: tk.DoubleVar() for key, *_ in SLIDERS}
    texts = {key: tk.StringVar() for key in values}

    def chosen():
        i = target.current()
        return settings if i == 0 else [settings[i - 1]]

    def show(_=None):                      # load the chosen camera into the widgets ("All" shows camera 1)
        s = chosen()[0]
        on.set(s["on"])
        auto.set(s["auto"])
        for key, var in values.items():
            var.set(s[key])
            texts[key].set(f"{s[key]:.2f}")

    def change(key, value):                # only the setting you touched is copied to the chosen cameras
        for s in chosen():
            s[key] = value
        if key in texts:
            texts[key].set(f"{value:.2f}")

    ttk.Checkbutton(root, text="Correction on", variable=on,
                    command=lambda: change("on", on.get())).grid(row=1, column=0, sticky="w", padx=8)
    ttk.Checkbutton(root, text="Auto color correct", variable=auto,
                    command=lambda: change("auto", auto.get())).grid(row=1, column=1, sticky="w")

    for row, (key, label, low, high, _) in enumerate(SLIDERS, start=2):
        ttk.Label(root, text=label).grid(row=row, column=0, sticky="w", padx=8, pady=3)
        ttk.Scale(root, from_=low, to=high, length=260, variable=values[key],
                  command=lambda v, k=key: change(k, float(v))).grid(row=row, column=1, sticky="ew")
        ttk.Label(root, textvariable=texts[key], width=7).grid(row=row, column=2, padx=8)

    def reset():
        for s in chosen():
            s.update(DEFAULT)
        show()

    def close():
        save_settings()
        root.destroy()

    ttk.Button(root, text="Reset", command=reset).grid(row=20, column=0, pady=10)
    ttk.Button(root, text="Save", command=save_settings).grid(row=20, column=1, pady=10)
    root.protocol("WM_DELETE_WINDOW", close)
    target.bind("<<ComboboxSelected>>", show)
    show()
    root.mainloop()


class Camera:
    """One reader per camera. Only the newest frame is kept, so delay does not build up."""

    def __init__(self, url):
        self.url, self.jpeg, self.count = url, None, 0
        self.new = threading.Condition()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        while True:
            try:
                with urllib.request.urlopen(self.url, timeout=5) as stream:
                    buf = b""
                    while chunk := stream.read1(65536):
                        buf += chunk
                        end = buf.rfind(b"\xff\xd9")                  # end of the newest complete JPEG
                        start = buf.rfind(b"\xff\xd8", 0, end) if end >= 0 else -1
                        if start >= 0:
                            with self.new:
                                self.jpeg = buf[start:end + 2]
                                self.count += 1
                                self.new.notify_all()
                        if end >= 0:
                            buf = buf[end + 2:]
                        buf = buf[-4_000_000:]
            except OSError:
                pass
            time.sleep(1)                                             # camera off: try again

    def next(self, seen):
        with self.new:
            if not self.new.wait_for(lambda: self.count != seen, timeout=3):
                return None, seen
            return self.jpeg, self.count


def serve(camera, port, index):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            jpeg, seen = camera.next(camera.count)
            if jpeg is None:
                return self.send_error(503, "No signal")              # the dashboard retries by itself
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            auto = {}                                                 # auto mode memory, per viewer
            try:
                while jpeg is not None:
                    img = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
                    if img is not None:
                        data = cv2.imencode(".jpg", correct(img, settings[index], auto), [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])[1].tobytes()
                        self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(data))
                        self.wfile.write(data + b"\r\n")
                    jpeg, seen = camera.next(seen)
            except OSError:
                pass                                                  # the browser closed the box

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()


if __name__ == "__main__":
    cv2.setNumThreads(1)                   # several cameras run side by side already
    cfg = load_app_settings()["jetson"]
    settings = load_settings(len(cfg["camera_ports"]))
    for i, cam_port in enumerate(cfg["camera_ports"]):
        source = f"http://{cfg['host']}:{int(cam_port)}{cfg['camera_stream_path']}"
        serve(Camera(source), FIRST_PORT + i, i)
        print(f"camera {i + 1}: {source} -> http://localhost:{FIRST_PORT + i}/stream")
    control_window()