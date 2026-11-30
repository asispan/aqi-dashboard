#!/usr/bin/env python3
"""Mi Pad 2 auto-brightness: drives the TI LP8556 backlight (i2c-1 @0x2c, reg 0x00) directly.

Day (sunrise..sunset at AB_LAT/AB_LON, computed locally): full brightness.
Night: follows the ambient light sensor (HID ALS) on a log curve, smoothed, with a floor.
Overrides: /run/mipad-autobright/override  -> "auto" | "<0-255>"  (manual hold until set back to auto)
Night:     AB_NIGHT_FILE {"now": bool, "sched": bool, "off": bool}, written by the dashboard.
           now   -> lowest brightness until turned off (or the slider is moved).
           sched -> lowest brightness 20:00-06:00 even in auto; moving the slider during
                    the window wins until the next window starts.
           off   -> backlight fully off 20:30-07:00 (default on); the dashboard wakes it
                    by writing "1" to /run/mipad-autobright/wake, and "0" sleeps it again.
"""
import fcntl, json, math, os, subprocess, time, datetime

BUS, ADDR, REG = "/dev/i2c-1", 0x2C, 0x00
I2C_SLAVE_FORCE = 0x0706
def find_als():
    """The iio index changes between boots; find the light sensor by name."""
    base = "/sys/bus/iio/devices"
    for d in sorted(os.listdir(base)) if os.path.isdir(base) else []:
        try:
            if open(f"{base}/{d}/name").read().strip() == "als" and os.path.exists(f"{base}/{d}/in_illuminance_raw"):
                return f"{base}/{d}"
        except OSError: pass
    return f"{base}/iio:device0"
ALS = find_als()
# Set your location (city-level is enough) in /etc/default/mipad-autobright or the environment.
LAT = float(os.environ.get("AB_LAT", "0"))
LON = float(os.environ.get("AB_LON", "0"))
TZ = time.localtime().tm_gmtoff / 3600
DAY_LEVEL, MIN_LEVEL, MAX_LEVEL = 255, 14, 255
TWILIGHT_MIN = 30          # ramp minutes around sunrise/sunset
POLL = 2.0
# The dashboard writes this file (set "night_file" in its config.json to the same path).
NIGHT_FILE = os.environ.get("AB_NIGHT_FILE", "/run/mipad-autobright/night.json")
NIGHT_LEVEL = 8                       # lowest level the panel still shows (floor 8: never black)
NIGHT_START, NIGHT_END = 20, 6        # scheduled night window, local hours
OFF_START, OFF_END = (20, 30), (7, 0) # screen-off window (backlight 0); a tap wakes it
STATE = "/run/mipad-autobright"

def sun_times(d):
    """NOAA approximation -> (sunrise, sunset) as local-hour floats."""
    n = d.timetuple().tm_yday
    g = 2 * math.pi / 365 * (n - 1)
    eqt = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                    - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    dec = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g)
           + 0.000907 * math.sin(2 * g) - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    lat = math.radians(LAT)
    ha = math.degrees(math.acos(math.cos(math.radians(90.833)) / (math.cos(lat) * math.cos(dec))
                                - math.tan(lat) * math.tan(dec)))
    noon = (720 - 4 * LON - eqt) / 60 + TZ
    return noon - ha / 15, noon + ha / 15

def day_weight(now):
    """1.0 in full day, 0.0 at night, linear ramp over TWILIGHT_MIN around sunrise/sunset."""
    rise, sset = sun_times(now.date())
    h = now.hour + now.minute / 60 + now.second / 3600
    r = TWILIGHT_MIN / 60
    if rise + r <= h <= sset - r: return 1.0
    if h <= rise - r or h >= sset + r: return 0.0
    if h < 12: return (h - (rise - r)) / (2 * r)
    return ((sset + r) - h) / (2 * r)

def read_lux():
    try:
        raw = subprocess.run(["cat", f"{ALS}/in_illuminance_raw"], capture_output=True, text=True, timeout=2).stdout
        scale = float(open(f"{ALS}/in_illuminance_scale").read()) if os.path.exists(f"{ALS}/in_illuminance_scale") else 1.0
        return float(raw) * scale
    except Exception:
        return None

def lux_to_level(lux):
    # 0 lux -> MIN, ~10 lux (dim room) -> ~60, ~100 lux (lit room) -> ~150, >=1000 lux -> MAX
    if lux is None: return None
    f = min(1.0, max(0.0, math.log10(lux + 1) / 3.0))
    return MIN_LEVEL + (MAX_LEVEL - MIN_LEVEL) * f

class Backlight:
    def __init__(s):
        s.fd = os.open(BUS, os.O_RDWR); fcntl.ioctl(s.fd, I2C_SLAVE_FORCE, ADDR); s.cur = None
    def set(s, v):
        v = int(max(0, min(255, round(v))))
        if v != s.cur:
            os.write(s.fd, bytes([REG, v])); s.cur = v
            with open(f"{STATE}/level", "w") as f: f.write(str(v))

def override():
    try: return open(f"{STATE}/override").read().strip()
    except FileNotFoundError: return "auto"

def night_cfg():
    try:
        d = json.load(open(NIGHT_FILE))
        return bool(d.get("now")), bool(d.get("sched"))
    except Exception:
        return False, False

def off_enabled():
    try: return bool(json.load(open(NIGHT_FILE)).get("off", True))
    except Exception: return True

def off_window_start(now):
    """Start of the current 20:30-07:00 screen-off window, or None outside it."""
    t = (now.hour, now.minute)
    start = now.replace(hour=OFF_START[0], minute=OFF_START[1], second=0, microsecond=0)
    if t >= OFF_START: return start
    if t < OFF_END: return start - datetime.timedelta(days=1)
    return None

def screen_state(off_on):
    """-> "on" (outside window / disabled) | "off" | "woken" (tapped awake inside the window)"""
    ws = off_window_start(datetime.datetime.now()) if off_on else None
    if ws is None: return "on"
    try:
        if open(f"{STATE}/wake").read().strip() == "1" and os.path.getmtime(f"{STATE}/wake") > ws.timestamp():
            return "woken"
    except OSError: pass
    return "off"

def window_start(now):
    """Start of the current 20:00-06:00 window, or None outside it."""
    if now.hour >= NIGHT_START:
        return now.replace(hour=NIGHT_START, minute=0, second=0, microsecond=0)
    if now.hour < NIGHT_END:
        return (now - datetime.timedelta(days=1)).replace(hour=NIGHT_START, minute=0, second=0, microsecond=0)
    return None

def night_mode(ov):
    """-> "now" | "sched" | "off" """
    now_on, sched = night_cfg()
    if now_on: return "now"
    ws = window_start(datetime.datetime.now()) if sched else None
    if ws is None: return "off"
    if ov.isdigit():  # slider moved inside this window -> respect it until the next window
        try:
            if os.path.getmtime(f"{STATE}/override") > ws.timestamp(): return "off"
        except OSError: pass
    return "sched"

def main():
    os.makedirs(STATE, exist_ok=True)
    if not os.path.exists(f"{STATE}/override"):
        open(f"{STATE}/override", "w").write("auto\n")
    os.chmod(f"{STATE}/override", 0o666)
    if NIGHT_FILE.startswith(STATE + "/") and not os.path.exists(NIGHT_FILE):
        open(NIGHT_FILE, "w").write("{}\n")   # default location: not persistent across reboots
        os.chmod(NIGHT_FILE, 0o666)
    if not os.path.exists(f"{STATE}/wake"):
        open(f"{STATE}/wake", "w").write("0\n")
    os.chmod(f"{STATE}/wake", 0o666)
    bl, smooth, last_auto, was_manual = Backlight(), None, 0.0, False
    night, last_night, off_on, scr = "off", 0.0, True, "on"
    while True:
        ov = override()
        if time.time() - last_night >= 1.0:
            night, off_on, last_night = night_mode(ov), off_enabled(), time.time()
        prev, scr = scr, screen_state(off_on)  # checked every tick so a tap wakes it at once
        if scr != prev: last_auto = 0.0       # publish the new screen state immediately
        if scr == "off":                      # screen-off window: backlight fully off
            bl.set(0)
            was_manual = True
            if time.time() - last_auto >= POLL:
                last_auto = time.time()
                w = day_weight(datetime.datetime.now())
                with open(f"{STATE}/status", "w") as f:
                    f.write(f"lux=off day_weight={w:.2f} target=0 level=0 night={night} screen=off\n")
            time.sleep(0.1); continue
        if bl.cur == 0:                       # just woken: start from a visible level, not black
            bl.set(NIGHT_LEVEL if night != "off" else max(8, int(ov)) if ov.isdigit() else 60)
        if night != "off":                    # night mode: fade down to the lowest level
            cur = NIGHT_LEVEL if bl.cur is None else bl.cur
            nxt = cur + (NIGHT_LEVEL - cur) * 0.12
            bl.set(NIGHT_LEVEL if abs(nxt - NIGHT_LEVEL) < 1 else nxt)
            was_manual = True                 # on exit, auto fades up from here
            if time.time() - last_auto >= POLL:
                last_auto = time.time()
                w = day_weight(datetime.datetime.now())
                with open(f"{STATE}/status", "w") as f:
                    f.write(f"lux=night day_weight={w:.2f} target={NIGHT_LEVEL} level={bl.cur} night={night} screen={scr}\n")
            time.sleep(0.15); continue
        if ov.isdigit():                      # manual hold from the dashboard slider
            bl.set(max(8, min(255, int(ov))))  # floor 8: never fully black
            was_manual = True
            if time.time() - last_auto >= POLL:  # keep the sun signal fresh: the theme follows it
                last_auto = time.time()
                w = day_weight(datetime.datetime.now())
                with open(f"{STATE}/status", "w") as f:
                    f.write(f"lux=manual day_weight={w:.2f} target={bl.cur} level={bl.cur} night=off screen={scr}\n")
            time.sleep(0.15); continue
        if was_manual:                        # back to auto: fade from the manual level
            smooth, was_manual, last_auto = bl.cur, False, 0.0
        if time.time() - last_auto < POLL:
            time.sleep(0.15); continue
        last_auto = time.time()
        lux = read_lux()
        room = lux_to_level(lux)
        if room is None: room = 90  # sensor glitch at night: safe middle
        w = day_weight(datetime.datetime.now())
        target = w * DAY_LEVEL + (1 - w) * room
        smooth = target if smooth is None else smooth + (target - smooth) * 0.25
        if bl.cur is None or abs(smooth - bl.cur) >= 3 or (w == 1.0 and bl.cur != DAY_LEVEL):
            bl.set(DAY_LEVEL if w == 1.0 else smooth)
        with open(f"{STATE}/status", "w") as f:
            f.write(f"lux={lux} day_weight={w:.2f} target={target:.0f} level={bl.cur} night=off screen={scr}\n")

if __name__ == "__main__":
    main()
