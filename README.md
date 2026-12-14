# ROV dashboard: how to run

Folder layout (all in ONE folder):
    app.py  app_settings.json  cube.py  jetson.py  cube_settings.json  joy_main.py  joystick_settings.json  static/

Install once:    pip install -r requirements.txt
Run:             python app.py         then open http://localhost:5000
Stop:            Ctrl+C                (neutral + disarm are sent on the way out)

Try it with no vehicle:
    1. in app_settings.json set  "connection": "udpin:0.0.0.0:14550"  and  "disarm_without_joystick": false  (if you have no joystick)
    2. python fake_cube.py          (own window)
    3. python app.py

Open the dashboard at http://localhost:5000 after starting app.py. Do not open static/index.html directly; a file:// page
cannot send control requests to app.py.

Jetson controls are on the dashboard served by app.py: SSH connect/disconnect, camera start/stop, CPU/GPU temperatures,
Auto/Maximum fan modes, and four live camera streams. Start runs `start_all.sh` in an interactive SSH shell; Stop sends
Ctrl+C and runs the configured cleanup command over a separate SSH channel. Automatic SSH connection retries while
the configured SSH port is reachable, and cameras start on connect when `auto_start_cameras` is enabled.
CPU/GPU temperatures refresh every second. Fan mode commands use sudo; Auto restores the Jetson's automatic control
(`temp_control`, `pwm1_enable=2`, or `nvfancontrol`, depending on the device). Maximum stops `nvfancontrol` when
available and sets PWM to 255 using the detected hwmon or legacy interface. The selected mode is reapplied after an
SSH reconnect until you select another mode.

Jetson host, username and password default to the values in app.py and can be overridden in app_settings.json. The
`jetson.py` module owns the SSH connection and Jetson commands. The same SSH password is used for sudo; adjust the fan
commands if your Jetson's fan interface differs.
The browser connects to the configured camera ports directly, so the computer running the browser must be able to reach
the Jetson on those ports.

All four camera feeds are displayed and corrected simultaneously using WebGL2 in the browser. The correction adapts
exposure, gamma, underwater white balance, red-channel compensation, local detail, and saturation independently for
each feed. Pixel processing runs in GPU shaders; JavaScript reads back only a 1-pixel color summary asynchronously
four times per second per feed. Rendering is capped at 30 frames per second, scaled to the visible tile (up to
1920x1080), and pauses while the tab is hidden. WebGL2 and camera-server CORS headers are required for every feed;
uncorrected video is not shown when correction or CORS is unavailable.

Camera ports and stream path, along with start/stop/check and temperature/fan commands, can be changed in app_settings.json.
