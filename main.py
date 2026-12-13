# ============================================================
#  main.py - Pothos Smart greenhouse, MicroPython port
#  Exact port of Pothos_Smart_v4.ino (Arduino) to MicroPython
#  for ESP32-C3 Super Mini (classic ESP32 also supported).
#
#  Everything from the Arduino version is here:
#   - WiFi access point Pothos_Smart + captive portal (the
#     phone's "Sign in to network" popup opens the site)
#   - The exact same Persian web page (page.html, served in
#     chunks from flash so RAM stays free)
#   - Plant presets (pothos, syngonium, philodendron, peace
#     lily, ficus, african violet, cactus) + custom settings
#   - Permanent settings storage (settings.json in flash,
#     survives power loss; Arduino used NVS)
#   - Sensor calibration from the site
#   - Auto watering: dry threshold, wet threshold, watering
#     seconds, pause between waterings
#   - Manual pump button with 5-minute safety limit
#   - Status LED (slow blink = AP up, fast blink = AP down)
#   - ADC2 guard on classic ESP32, heap log every 15 s
#   - Routes: / /data /set /plant /togglePump /reset and all
#     captive-portal probe paths, same as Arduino
#
#  Files on the board: main.py, config.py, page.html
#  (settings.json is created automatically)
# ============================================================

import gc
import json
import os
import socket
import time

try:
    import uasyncio as asyncio
except ImportError:
    import asyncio

import config

try:
    import machine
    import network
except ImportError:            # PC simulation / syntax check
    machine = None
    network = None

# ---------------- defaults (same as Arduino) ----------------
DEFAULTS = {
    "thDry": 30,
    "thWet": 60,
    "waterSec": 4,
    "pauseSec": 15 * 60,
    "calDry": 4095,
    "calWet": 850,
    "plantId": "pothos",
    "plantName": "پتوس",
    "custom": False,
    "maxPerDay": 6,
}

# (id, Persian name, dry %, wet %, watering sec, pause min)
PRESETS = (
    ("pothos",        "پتوس",            30, 60, 4, 15),
    ("syngonium",     "سینگونیوم",        35, 65, 5, 15),
    ("philodendron",  "فیلودندرون",       35, 65, 5, 15),
    ("peacelily",     "اسپاتی‌فیلوم",     45, 75, 6, 10),
    ("ficus",         "فیکوس بنجامین",    40, 70, 5, 20),
    ("africanviolet", "بنفشه آفریقایی",   40, 70, 3, 15),
    ("cactus",        "کاکتوس و ساکولنت", 15, 45, 3, 60),
)

SETTINGS_FILE = "settings.json"
PAGE_FILE = "page.html"

PORTAL_PATHS = (
    "/generate_204", "/gen_204", "/redirect",
    "/hotspot-detect.html", "/canonical.html",
    "/connecttest.txt", "/ncsi.txt", "/fwlink", "/success.txt",
)

ADC2_PINS = (0, 2, 4, 12, 13, 14, 15, 25, 26, 27)


def constrain(v, lo, hi):
    return lo if v < lo else hi if v > hi else v


def find_preset(plant_id):
    for i, p in enumerate(PRESETS):
        if p[0] == plant_id:
            return i
    return -1


# ---------------- settings (permanent storage) ----------------
class Settings:
    def __init__(self):
        self.data = dict(DEFAULTS)

    def load(self):
        try:
            with open(SETTINGS_FILE) as f:
                saved = json.load(f)
            for k in DEFAULTS:
                if k in saved:
                    self.data[k] = saved[k]
        except Exception:
            pass
        self.validate()

    def validate(self):
        d = self.data
        d["thDry"] = constrain(int(d["thDry"]), 1, 99)
        d["thWet"] = constrain(int(d["thWet"]), 2, 100)
        if d["thWet"] <= d["thDry"]:
            d["thWet"] = 100 if d["thDry"] + 10 > 100 \
                else d["thDry"] + 10
        d["waterSec"] = constrain(int(d["waterSec"]), 1, 600)
        d["pauseSec"] = constrain(int(d["pauseSec"]), 5, 86400)
        d["maxPerDay"] = constrain(int(d.get("maxPerDay", 6)), 1, 48)
        d["calDry"] = constrain(int(d["calDry"]), 1, 4095)
        d["calWet"] = constrain(int(d["calWet"]), 1, 4095)
        if d["calDry"] - d["calWet"] < 100:
            d["calDry"] = DEFAULTS["calDry"]
            d["calWet"] = DEFAULTS["calWet"]
        if not d["custom"] and find_preset(d["plantId"]) < 0:
            d["plantId"] = "pothos"
            d["plantName"] = "پتوس"

    def save(self):
        try:
            with open(SETTINGS_FILE, "w") as f:
                json.dump(self.data, f)
        except Exception as e:
            print("[WARN] settings save failed:", e)

    def apply_preset(self, i):
        p = PRESETS[i]
        self.data.update({
            "thDry": p[2], "thWet": p[3], "waterSec": p[4],
            "pauseSec": p[5] * 60, "plantId": p[0],
            "plantName": p[1], "custom": False,
        })
        self.save()

    def reset(self):
        try:
            os.remove(SETTINGS_FILE)
        except Exception:
            pass
        self.data = dict(DEFAULTS)
        self.apply_preset(0)     # pothos, also saves


# ---------------- greenhouse state + pump logic ----------------
class Greenhouse:
    def __init__(self, settings, pump_pin=None, adc=None,
                 sensor_ok=True):
        self.s = settings
        self.pump_pin = pump_pin
        self.adc = adc
        self.sensor_ok = sensor_ok
        self.is_pumping = False
        self.manual = False
        self.moisture = 0
        self.raw = 0
        self.smoothed = 4095.0
        self.pump_start = 0
        # None = never watered since boot. The pause interval
        # only applies BETWEEN waterings, so the first dry
        # reading after boot waters immediately instead of
        # waiting a full pause (the old Arduino bug: stop=0
        # made the first watering wait pauseSec after boot).
        self.pump_stop = None
        self.dry_since = None   # first tick soil looked dry
        self.last_wait_log = 0
        # --- phase 1 safety + history ---
        self.fault = False          # sensor/pump/tank suspect
        self.no_rise = 0            # cycles with no moisture rise
        self.moisture_at_start = 0
        self.auto_times = []        # ticks of auto waterings (24h cap)
        self.history = []           # moisture %, 1 sample/min, 24h
        self.last_sample = 0
        self.events = []            # watering log, newest last
        self.boot_tick = None
        self.last_read = 0

    @staticmethod
    def _elapsed(now, start):
        if hasattr(time, "ticks_diff"):
            return time.ticks_diff(now, start)
        return now - start

    def _pump(self, on):
        self.is_pumping = on
        if self.pump_pin is not None:
            self.pump_pin.value(1 if on else 0)

    def read_sensor(self, now):
        if now - self.last_read <= 1000:
            return
        self.last_read = now
        if self.sensor_ok and self.adc is not None:
            # read_u16 is 0..65535; >>4 gives the Arduino
            # 0..4095 scale the calibration values use.
            self.raw = self.adc.read_u16() >> 4
            self.smoothed = self.smoothed * 0.7 + self.raw * 0.3
            d = self.s.data
            span = d["calDry"] - d["calWet"]
            m = (self.smoothed - d["calDry"]) * 100 // (-span) \
                if span else 0
            self.moisture = constrain(int(m), 0, 100)
            print("Raw: %d | Moisture: %d%% | Plant: %s"
                  % (self.raw, self.moisture,
                     self.s.data["plantName"]))
            if self._elapsed(now, self.last_sample) >= 60000:
                self.last_sample = now
                self.history.append(self.moisture)
                if len(self.history) > 1440:
                    self.history.pop(0)
        else:
            self.raw = -1
            self.moisture = 0

    def toggle_pump(self, now):
        if self.is_pumping:
            self._pump(False)
            self.manual = False
            self.pump_stop = now
            self._log_event(now, "manual",
                            self.moisture_at_start,
                            self.moisture,
                            self._elapsed(now, self.pump_start)
                            // 1000)
            print("Pump OFF (manual button).")
        else:
            self.manual = True
            self.moisture_at_start = self.moisture
            self._pump(True)
            self.pump_start = now
            print("Pump ON (manual button, safety limit 5 min).")

    # Soil must read dry continuously this long before the
    # pump starts, so one noisy reading cannot trigger it.
    DRY_CONFIRM_MS = 3000

    def wait_remaining_sec(self, now):
        """Seconds until auto watering is allowed again."""
        if self.pump_stop is None or self.is_pumping:
            return 0
        left = self.s.data["pauseSec"] * 1000 - \
            self._elapsed(now, self.pump_stop)
        return max(0, left // 1000)

    def _uptime_sec(self, now):
        if self.boot_tick is None:
            self.boot_tick = now
        return self._elapsed(now, self.boot_tick) // 1000

    def _log_event(self, now, kind, before, after, dur_sec):
        self.events.append({
            "t": self._uptime_sec(now), "kind": kind,
            "before": before, "after": after, "dur": dur_sec})
        if len(self.events) > 50:
            self.events.pop(0)

    def auto_today(self, now):
        day = 24 * 3600 * 1000
        self.auto_times = [t for t in self.auto_times
                           if self._elapsed(now, t) < day]
        return len(self.auto_times)

    def clear_fault(self):
        self.fault = False
        self.no_rise = 0
        print("Fault cleared by user; auto watering resumed.")

    def tick(self, now):
        """Pump control.

        Logic v4.1:
        - First dry soil after boot waters right away (after
          a 3 s dry-confirm), the pause is only between
          watering cycles.
        - While dry but waiting out the pause, log the
          remaining wait so the shell explains itself.
        - Stop on wet threshold or watering time, as before.
        """
        d = self.s.data
        if self.manual:
            if self.is_pumping and self._elapsed(
                    now, self.pump_start) > config.MANUAL_MAX_MS:
                self._pump(False)
                self.manual = False
                self.pump_stop = now
                print("Manual pump OFF: safety limit (5 min).")
            return
        if self.is_pumping:
            soil_wet = self.sensor_ok and \
                self.moisture > d["thWet"]
            time_up = self._elapsed(now, self.pump_start) > \
                d["waterSec"] * 1000
            if soil_wet or time_up:
                self._pump(False)
                self.pump_stop = now
                self.dry_since = None
                self._log_event(now, "auto",
                                self.moisture_at_start,
                                self.moisture,
                                self._elapsed(now,
                                              self.pump_start)
                                // 1000)
            return
        # not pumping, not manual
        if not self.sensor_ok or self.moisture >= d["thDry"]:
            self.dry_since = None
            return
        if self.dry_since is None:
            self.dry_since = now
            return
        if self._elapsed(now, self.dry_since) < \
                self.DRY_CONFIRM_MS:
            return
        if self.fault:
            return
        if self.auto_today(now) >= d["maxPerDay"]:
            if self._elapsed(now, self.last_wait_log) > 30000:
                self.last_wait_log = now
                print("Soil dry but daily cap reached "
                      "(%d/day)." % d["maxPerDay"])
            return
        wait = self.wait_remaining_sec(now)
        if wait > 0:
            if self._elapsed(now, self.last_wait_log) > 30000:
                self.last_wait_log = now
                print("Soil dry (%d%%) but pause between "
                      "waterings: %d s left."
                      % (self.moisture, wait))
            return
        # Judge the previous cycle now, after the pause gave
        # water time to soak in: still dry and no rise means
        # sensor, pump or tank is suspect.
        if self.auto_times and \
                self.moisture <= self.moisture_at_start + 2:
            self.no_rise += 1
            print("Moisture did not rise after watering "
                  "(%d/4)." % self.no_rise)
            if self.no_rise >= 4:
                self.fault = True
                print("[FAULT] 4 waterings with no moisture "
                      "rise: check sensor, pump and water "
                      "tank. Auto watering stopped.")
                return
        else:
            self.no_rise = 0
        self._pump(True)
        self.pump_start = now
        self.moisture_at_start = self.moisture
        self.auto_times.append(now)
        print("Pump ON (auto) | moisture=%d%% | plant=%s | "
              "watering %d s" % (self.moisture,
                                 d["plantName"],
                                 d["waterSec"]))

    def status_json(self, now=0):
        d = self.s.data
        return json.dumps({
            "moisture": self.moisture,
            "raw": self.raw,
            "isPumping": self.is_pumping,
            "manual": self.manual,
            "sensorOK": self.sensor_ok,
            "thDry": d["thDry"],
            "thWet": d["thWet"],
            "waterSec": d["waterSec"],
            "pauseSec": d["pauseSec"],
            "calDry": d["calDry"],
            "calWet": d["calWet"],
            "plantId": d["plantId"],
            "plant": d["plantName"],
            "custom": d["custom"],
            "waitSec": self.wait_remaining_sec(now),
            "fault": self.fault,
            "autoToday": self.auto_today(now),
            "maxPerDay": d["maxPerDay"],
        })


# ---------------- HTTP routing (same routes as Arduino) ----------------
def parse_query(qs):
    args = {}
    for pair in qs.split("&"):
        if not pair:
            continue
        if "=" in pair:
            k, v = pair.split("=", 1)
        else:
            k, v = pair, ""
        args[k] = v.replace("+", " ")
    return args


def _int_arg(args, name, default=0):
    try:
        return int(args[name])
    except Exception:
        return default


def route(gh, path, args, now):
    """Returns (status, content_type, body, extra_headers).
    body is bytes, or ("file", PAGE_FILE) for the web page."""
    s = gh.s
    d = s.data
    if path == "/":
        return 200, "text/html", ("file", PAGE_FILE), \
            {"Cache-Control": "no-store"}
    if path == "/data":
        return 200, "application/json", \
            gh.status_json(now).encode(), \
            {"Cache-Control": "no-store"}
    if path == "/plant":
        if "id" not in args:
            return 400, "text/plain", b"Bad Request", {}
        i = find_preset(args["id"])
        if i < 0:
            return 404, "text/plain", b"Unknown plant", {}
        s.apply_preset(i)
        print("[Plant] preset applied: %s" % PRESETS[i][1])
        return 200, "application/json", \
            gh.status_json(now).encode(), \
            {"Cache-Control": "no-store"}
    if path == "/set":
        water_changed = False
        cal_changed = False
        if "thDry" in args and "thWet" in args:
            dry = constrain(_int_arg(args, "thDry"), 1, 99)
            wet = constrain(_int_arg(args, "thWet"), 2, 100)
            if wet <= dry:
                wet = 100 if dry + 10 > 100 else dry + 10
            d["thDry"], d["thWet"] = dry, wet
            water_changed = True
        if "waterSec" in args:
            d["waterSec"] = constrain(
                _int_arg(args, "waterSec"), 1, 600)
            water_changed = True
        if "pauseMin" in args or "pauseSec" in args:
            mins = constrain(_int_arg(args, "pauseMin"), 0, 1440) \
                if "pauseMin" in args else d["pauseSec"] // 60
            secs = constrain(_int_arg(args, "pauseSec"), 0, 59) \
                if "pauseSec" in args else d["pauseSec"] % 60
            d["pauseSec"] = constrain(mins * 60 + secs, 5, 86400)
            water_changed = True
        if "maxPerDay" in args:
            d["maxPerDay"] = constrain(
                _int_arg(args, "maxPerDay"), 1, 48)
            water_changed = True
        if "calDry" in args and "calWet" in args:
            cd = constrain(_int_arg(args, "calDry"), 1, 4095)
            cw = constrain(_int_arg(args, "calWet"), 1, 4095)
            if cd - cw < 100:
                return 400, "text/plain", (
                    b"Bad calibration: dry value must be at "
                    b"least 100 higher than wet value"), {}
            d["calDry"], d["calWet"] = cd, cw
            cal_changed = True
        if not water_changed and not cal_changed:
            return 400, "text/plain", b"Bad Request", {}
        if water_changed:
            d["plantId"] = "custom"
            d["plantName"] = "تنظیمات سفارشی من"
            d["custom"] = True
        s.save()
        return 200, "application/json", \
            gh.status_json(now).encode(), \
            {"Cache-Control": "no-store"}
    if path == "/history":
        return 200, "application/json", json.dumps(
            {"history": gh.history,
             "events": gh.events}).encode(), \
            {"Cache-Control": "no-store"}
    if path == "/clearFault":
        gh.clear_fault()
        return 200, "application/json", \
            gh.status_json(now).encode(), \
            {"Cache-Control": "no-store"}
    if path == "/togglePump":
        gh.toggle_pump(now)
        return 200, "text/plain", b"OK", {}
    if path == "/reset":
        s.reset()
        print("[Reset] All settings cleared -> defaults applied.")
        return 200, "application/json", \
            gh.status_json(now).encode(), \
            {"Cache-Control": "no-store"}
    if path in PORTAL_PATHS:
        return 302, "text/plain", b"", {
            "Location": "http://%s/" % config.AP_IP,
            "Cache-Control": "no-store"}
    if path.endswith((".png", ".ico", ".jpg", ".css", ".js",
                      ".map")):
        return 204, "text/plain", b"", {}
    return 302, "text/plain", b"", {
        "Location": "http://%s/" % config.AP_IP,
        "Cache-Control": "no-store"}


# ---------------- captive-portal DNS ----------------
def dns_response(data, ip=config.AP_IP):
    """Answer every DNS query with the board's IP, so the
    phone opens the site by itself (wildcard DNS)."""
    if len(data) < 12:
        return None
    # find end of question section
    i = 12
    while i < len(data) and data[i] != 0:
        i += data[i] + 1
    if i + 5 > len(data):
        return None
    question = data[12:i + 5]
    header = data[0:2] + b"\x81\x80" + b"\x00\x01\x00\x01" \
        + b"\x00\x00\x00\x00"
    answer = b"\xc0\x0c" + b"\x00\x01\x00\x01" \
        + b"\x00\x00\x00\x3c" + b"\x00\x04" \
        + bytes(int(x) for x in ip.split("."))
    return header + question + answer


# ---------------- board setup ----------------
def chip_name():
    try:
        return os.uname().machine
    except Exception:
        return ""


def is_classic_esp32(name):
    return all(x not in name
               for x in ("C3", "S2", "S3", "C6", "H2", "P4"))


def start_ap():
    ap = network.WLAN(network.AP_IF)
    ap.active(True)
    try:
        ap.config(pm=network.WLAN.PM_NONE)   # WiFi.setSleep(false)
    except Exception:
        pass
    if "C3" in chip_name():
        # known C3 Super Mini fix: lower TX power
        try:
            ap.config(txpower=8.5)
            print("C3 detected -> TX power set to 8.5dBm")
        except Exception:
            pass
    ap.ifconfig((config.AP_IP, "255.255.255.0",
                 config.AP_IP, config.AP_IP))
    ok = False
    for _ in range(3):
        try:
            ap.config(essid=config.AP_SSID,
                      password=config.AP_PASSWORD,
                      authmode=network.AUTH_WPA2_PSK)
            ok = ap.active()
        except Exception as e:
            print("softAP failed, retrying...", e)
            time.sleep_ms(500)
        if ok:
            break
    if ok:
        print(">>> AP Started. SSID: %s" % config.AP_SSID)
        print(">>> IP: %s" % ap.ifconfig()[0])
    else:
        print(">>> softAP FAILED! (password min 8 chars / "
              "reset the board)")
    return ap, ok


def start_mdns():
    """pothos.local if the firmware has an mdns module.
    Not critical: http://192.168.4.1 always works."""
    try:
        import mdns
        server = mdns.Server()
        server.start("pothos", "Pothos Smart")
        server.add_service("_http", "_tcp", 80)
        print("MDNS ready -> http://pothos.local")
    except Exception:
        print("MDNS failed (not critical, use "
              "http://192.168.4.1)")


# ---------------- async servers + control loop ----------------
async def dns_server():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("0.0.0.0", 53))
    sock.setblocking(False)
    print("DNS wildcard ready (captive portal)")
    while True:
        try:
            data, addr = sock.recvfrom(512)
            resp = dns_response(data)
            if resp:
                sock.sendto(resp, addr)
        except OSError:
            await asyncio.sleep_ms(20)


async def handle_client(reader, writer, gh):
    try:
        request = await reader.read(2048)
        if not request:
            return
        line = request.split(b"\r\n", 1)[0].decode(
            "utf-8", "ignore")
        parts = line.split(" ")
        target = parts[1] if len(parts) > 1 else "/"
        if "?" in target:
            path, qs = target.split("?", 1)
        else:
            path, qs = target, ""
        status, ctype, body, headers = route(
            gh, path, parse_query(qs), time.ticks_ms())
        reasons = {200: "OK", 204: "No Content",
                   302: "Found", 400: "Bad Request",
                   404: "Not Found"}
        head = "HTTP/1.1 %d %s\r\nContent-Type: %s\r\n" % (
            status, reasons.get(status, "OK"), ctype)
        for k, v in headers.items():
            head += "%s: %s\r\n" % (k, v)
        if isinstance(body, tuple):      # page.html from flash
            size = os.stat(body[1])[6]
            head += "Content-Length: %d\r\n" % size
            head += "Connection: close\r\n\r\n"
            writer.write(head.encode())
            with open(body[1], "rb") as f:
                while True:
                    chunk = f.read(1024)
                    if not chunk:
                        break
                    writer.write(chunk)
                    await writer.drain()
        else:
            head += "Content-Length: %d\r\n" % len(body)
            head += "Connection: close\r\n\r\n"
            writer.write(head.encode() + body)
            await writer.drain()
    except Exception as e:
        print("[WARN] HTTP client error:", e)
    finally:
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass


async def control_loop(gh, ap_state, led):
    led_timer = 0
    led_state = False
    ap_retry = 0
    heap_log = 0
    while True:
        now = time.ticks_ms()
        # status LED: slow blink = AP up, fast = AP down
        if not ap_state["running"]:
            if time.ticks_diff(now, led_timer) > 120:
                led_timer = now
                led_state = not led_state
                led.value(1 if led_state else 0)
            if time.ticks_diff(now, ap_retry) > 5000:
                ap_retry = now
                print("AP not running, retrying...")
                _ap, ap_state["running"] = start_ap()
        else:
            if time.ticks_diff(now, led_timer) > 2000:
                led_timer = now
                led_state = not led_state
                led.value(1 if led_state else 0)
        gh.read_sensor(now)
        if time.ticks_diff(now, heap_log) > 15000:
            heap_log = now
            gc.collect()
            print("[Heap] free=%u" % gc.mem_free())
        gh.tick(now)
        await asyncio.sleep_ms(50)


async def main_async():
    print()
    print("================================")
    print("Pothos Smart v4 (MicroPython port)")
    name = chip_name()
    print("Chip: %s" % name)
    try:
        cause = machine.reset_cause()
        brownout = getattr(machine, "BROWNOUT_RESET", None)
        if brownout is not None and cause == brownout:
            print("!! BROWNOUT reset -> power supply is weak! "
                  "Feed the pump from a SEPARATE source "
                  "(common GND).")
        else:
            print("Reset reason: %d" % cause)
    except Exception:
        pass

    led_pin = config.LED_PIN
    if led_pin is None:
        led_pin = 8 if "C3" in name else 2
    led = machine.Pin(led_pin, machine.Pin.OUT, value=0)

    sensor_ok = True
    if is_classic_esp32(name) and \
            config.SENSOR_PIN in ADC2_PINS:
        sensor_ok = False
        print("!! WARNING: classic ESP32 + ADC2 pin (GPIO%d) "
              "detected." % config.SENSOR_PIN)
        print("!! Move sensor AOUT wire to GPIO33, then set "
              "SENSOR_PIN = 33 in config.py.")
        print("!! Until then, sensor reading and "
              "auto-watering are DISABLED (manual pump works).")
    print("================================")

    pump = machine.Pin(config.PUMP_PIN, machine.Pin.OUT, value=0)
    adc = None
    if sensor_ok:
        adc = machine.ADC(machine.Pin(config.SENSOR_PIN))
        adc.atten(machine.ADC.ATTN_11DB)

    settings = Settings()
    settings.load()
    d = settings.data
    print("Settings loaded | plant=%s | dry=%d%% wet=%d%% | "
          "water=%ds | pause=%ds | custom=%d"
          % (d["plantName"], d["thDry"], d["thWet"],
             d["waterSec"], d["pauseSec"],
             1 if d["custom"] else 0))

    gh = Greenhouse(settings, pump, adc, sensor_ok)
    ap, running = start_ap()
    ap_state = {"running": running}
    start_mdns()

    asyncio.create_task(dns_server())
    await asyncio.start_server(
        lambda r, w: handle_client(r, w, gh), "0.0.0.0", 80)
    print("Server Started.")
    print(">>> Phone: connect to '%s' (pass: %s)"
          % (config.AP_SSID, config.AP_PASSWORD))
    print(">>> The site should open BY ITSELF ('Sign in to "
          "network' popup).")
    print(">>> If not, forget the old 'Test_AP' network, "
          "then open in ADDRESS BAR: http://192.168.4.1")
    print(">>> Turn OFF mobile data while testing!")
    await control_loop(gh, ap_state, led)


if __name__ == "__main__":
    asyncio.run(main_async())
