"""Reads the camera, measures passing cars, reports to Home Assistant over MQTT."""
import csv
import http.client
import json
import os
import shutil
import socket
import time
import urllib.parse
from datetime import datetime, timedelta

import av
import cv2
import paho.mqtt.client as mqtt

from tracker import SpeedTracker

OPT = json.load(open(os.environ.get("OPTIONS_FILE", "/data/options.json")))
DATA = os.environ.get("DATA_DIR", "/data")
SHARE = os.path.join(os.environ.get("SHARE_DIR", "/share"), "street_speed")
TOKEN = os.environ.get("SUPERVISOR_TOKEN", "")
BASE = "street_speed"
LOOK_FPS = 13          # half the camera's pictures: just as accurate, easier on the Pi


def log(*a):
    print(datetime.now().strftime("%m-%d %H:%M:%S"), *a, flush=True)


class ApiError(Exception):
    pass


class LocalSocket(http.client.HTTPConnection):
    """Newer Home Assistant versions give each app a private socket instead of a network address."""
    def __init__(self, path):
        super().__init__("supervisor", timeout=10)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def api(path):
    sock = os.environ.get("SUPERVISOR_SOCKET", "").removeprefix("unix://")
    use_socket = bool(sock) and os.path.exists(sock)
    c = LocalSocket(sock) if use_socket else http.client.HTTPConnection("supervisor", timeout=10)
    try:
        c.request("GET", path, headers={"Authorization": f"Bearer {TOKEN}"})
        a = c.getresponse()
        body = a.read()
        if a.status != 200:
            try:
                why = json.loads(body).get("message", "")
            except (ValueError, AttributeError):
                why = ""
            raise ApiError(f"{a.status} {why}".strip())
        return json.loads(body)
    finally:
        c.close()


def mqtt_details():
    """Settings typed in by hand win; otherwise ask Home Assistant, and wait until it knows."""
    if os.environ.get("MQTT_HOST"):
        return {"host": os.environ["MQTT_HOST"], "port": int(os.environ.get("MQTT_PORT", 1883))}
    if OPT.get("mqtt_username"):
        return {"host": OPT.get("mqtt_host") or "core-mosquitto", "port": 1883,
                "username": OPT["mqtt_username"], "password": OPT.get("mqtt_password", "")}
    told = False
    while True:
        try:
            return api("/services/mqtt")["data"]
        except (ApiError, OSError, ValueError, KeyError) as e:
            if not told:
                log("Home Assistant has no MQTT details to share yet:", e)
                log("Restart the Mosquitto broker app, or fill in mqtt_username and mqtt_password here. Waiting...")
                told = True
            time.sleep(15)


# ---------- Home Assistant ----------
class HomeAssistant:
    SENSORS = {
        "speed": ("Last car speed", "mph", "mdi:speedometer", "{{ value_json.mph }}", "last"),
        "direction": ("Last car direction", None, "mdi:arrow-left-right", "{{ value_json.direction }}", "last"),
        "count": ("Cars measured today", "cars", "mdi:car-multiple", "{{ value_json.count }}", "today"),
        "average": ("Average speed today", "mph", "mdi:speedometer-medium", "{{ value_json.average }}", "today"),
        "fastest": ("Fastest car today", "mph", "mdi:speedometer", "{{ value_json.fastest }}", "today"),
        "over": ("Cars over alert speed today", "cars", "mdi:car-speed-limiter", "{{ value_json.over }}", "today"),
        "status": ("Status", None, "mdi:cctv", "{{ value }}", "status"),
    }

    def __init__(self):
        s = mqtt_details()
        self.c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="street_speed")
        if s.get("username"):
            self.c.username_pw_set(s["username"], s.get("password"))
        if s.get("ssl"):
            self.c.tls_set()
        self.c.will_set(f"{BASE}/available", "offline", retain=True)
        self.c.on_connect = self._connected
        self.day, self.speeds = self._load()
        self.status_now = "Starting"
        self.c.connect_async(s["host"], int(s["port"]))
        self.c.loop_start()

    def _connected(self, c, userdata, flags, code, props):
        if code.is_failure:
            return log("MQTT refused the connection:", code)
        log("Connected to MQTT")
        dev = {"identifiers": [BASE], "name": "Street Speed", "manufacturer": "Local app", "model": "Over-Garage camera"}
        for key, (name, unit, icon, tpl, topic) in self.SENSORS.items():
            p = {"name": name, "unique_id": f"{BASE}_{key}", "default_entity_id": f"sensor.{BASE}_{key}",
                 "state_topic": f"{BASE}/{topic}", "value_template": tpl, "icon": icon, "device": dev}
            if key != "status":
                p["availability_topic"] = f"{BASE}/available"
            if unit:
                p["unit_of_measurement"] = unit
                p["state_class"] = "measurement"
            if key == "speed":
                p["json_attributes_topic"] = f"{BASE}/last"
            c.publish(f"homeassistant/sensor/{BASE}/{key}/config", json.dumps(p), qos=1, retain=True)
        c.publish(f"homeassistant/image/{BASE}/picture/config", json.dumps({
            "name": "Last car picture", "unique_id": f"{BASE}_picture", "default_entity_id": f"image.{BASE}_picture",
            "image_topic": f"{BASE}/picture", "content_type": "image/jpeg", "device": dev,
            "availability_topic": f"{BASE}/available"}), qos=1, retain=True)
        c.publish(f"{BASE}/available", "online", qos=1, retain=True)
        self.today()
        c.publish(f"{BASE}/status", self.status_now, retain=True)

    def status(self, text):
        if text != self.status_now:
            log("Status:", text)
            self.status_now = text
            self.c.publish(f"{BASE}/status", text, retain=True)

    # today's list survives a restart
    def _load(self):
        now = datetime.now().strftime("%Y-%m-%d")
        try:
            d = json.load(open(f"{DATA}/today.json"))
            if d["day"] == now:
                return now, d["speeds"]
        except (OSError, ValueError, KeyError):
            pass
        return now, []

    def roll(self):
        now = datetime.now().strftime("%Y-%m-%d")
        if now != self.day:
            self.day, self.speeds = now, []
            self._save()
            self.today()
            self._tidy()

    def _save(self):
        tmp = f"{DATA}/today.tmp"
        with open(tmp, "w") as f:
            json.dump({"day": self.day, "speeds": self.speeds}, f)
        os.replace(tmp, f"{DATA}/today.json")

    def _tidy(self):
        """Delete pictures older than keep_pictures_days. The list of speeds is kept."""
        old = (datetime.now() - timedelta(days=OPT["keep_pictures_days"])).strftime("%Y-%m-%d")
        try:
            for d in os.listdir(f"{SHARE}/pictures"):
                if len(d) == 10 and d < old:
                    shutil.rmtree(f"{SHARE}/pictures/{d}", ignore_errors=True)
        except OSError:
            pass

    def _picture(self, r, when):
        """Save the car's picture, show it in Home Assistant, and return its file name."""
        if r.get("picture") is None or not OPT["keep_pictures_days"]:
            return ""
        ok, jpg = cv2.imencode(".jpg", r["picture"], [cv2.IMWRITE_JPEG_QUALITY, 90])
        if not ok:
            return ""
        self.c.publish(f"{BASE}/picture", jpg.tobytes(), retain=True)
        way = "R-to-L" if r["direction"] == "right to left" else "L-to-R"
        name = f"{when:%Y-%m-%d}/{when:%H%M%S}_{r['mph']:.0f}mph_{way}.jpg"
        try:
            os.makedirs(f"{SHARE}/pictures/{when:%Y-%m-%d}", exist_ok=True)
            with open(f"{SHARE}/pictures/{name}", "wb") as f:
                f.write(jpg.tobytes())
        except OSError as e:
            log("Could not save the picture:", e)
            return ""
        return name

    def today(self):
        s = self.speeds
        self.c.publish(f"{BASE}/today", json.dumps({
            "count": len(s), "average": round(sum(s) / len(s), 1) if s else None,
            "fastest": max(s) if s else None, "over": sum(v >= OPT["alert_mph"] for v in s)}), qos=1, retain=True)

    @staticmethod
    def notify_mph():
        """Speed at which a phone alert is worth sending: the alert speed plus notify_over_percent."""
        return round(OPT["alert_mph"] * (1 + OPT.get("notify_over_percent", 10) / 100), 1)

    def car(self, r):
        self.roll()
        when = datetime.now().astimezone()
        self.speeds.append(r["mph"])
        self._save()
        pic = self._picture(r, when)
        msg = json.dumps({"mph": r["mph"], "direction": r["direction"], "lane": r["lane"], "picture": pic, "measured_at": when.isoformat(timespec="seconds"),
                          "over_alert_speed": r["mph"] >= OPT["alert_mph"],
                          "notify": r["mph"] >= self.notify_mph(), "notify_mph": self.notify_mph()})
        self.c.publish(f"{BASE}/last", msg, qos=1, retain=True)
        self.c.publish(f"{BASE}/car", msg, qos=1, retain=False)      # one message per car, for automations
        self.today()
        try:
            os.makedirs(SHARE, exist_ok=True)
            path = f"{SHARE}/speeds.csv"
            new = not os.path.exists(path)
            with open(path, "a", newline="") as f:
                w = csv.writer(f)
                if new:
                    w.writerow(["time", "mph", "direction", "lane", "picture"])
                w.writerow([when.strftime("%Y-%m-%d %H:%M:%S"), r["mph"], r["direction"], r["lane"], pic])
        except OSError as e:
            log("Could not write the log file:", e)
        log(f"{r['mph']} mph, {r['direction']}, {r['lane']} lane")


class Daylight:
    """Says whether to watch: only in daylight, and not while the light show is on."""
    def __init__(self):
        self.ok, self.next, self.why = True, 0, ""

    def _state(self, entity):
        return api(f"/core/api/states/{entity}")

    def __call__(self):
        if TOKEN and time.time() > self.next:
            self.next = time.time() + 60
            try:
                if self._state("sun.sun")["attributes"]["elevation"] < OPT["min_sun_elevation"]:
                    self.ok, self.why = False, "Paused until daylight"
                    return self.ok
            except Exception as e:                                    # keep the last answer
                log("Could not read the sun position:", type(e).__name__)
                return self.ok
            pause = (OPT.get("pause_while_on") or "").strip()
            on = False
            if pause:
                try:
                    on = self._state(pause)["state"] == "on"
                except Exception as e:                                # missing entity: don't pause
                    log(f"Could not read {pause}:", type(e).__name__)
            self.ok, self.why = (False, "Paused during the light show") if on else (True, "")
        return self.ok


# ---------- camera ----------
def stream_url():
    if OPT.get("stream_url"):
        return OPT["stream_url"]
    q = lambda s: urllib.parse.quote(str(s), safe="")
    return (f"rtsp://{q(OPT['username'])}:{q(OPT['password'])}@{OPT['blueiris_host']}:{OPT['blueiris_port']}"
            f"/{q(OPT['camera'])}&w=1280&h=720&kbps=4000")


class Clock:
    """Works out when each picture was really taken.

    Normally that is the stream's own timestamps, which are steady. Live streams often jump once
    just after connecting, so a jump is bridged instead of treated as a fault. If the timestamps
    turn out to be unusable, the time each picture arrived is used instead.
    """
    SETTLE, PROVE = 10, 20             # seconds to ignore at the start, then seconds to compare

    def __init__(self):
        self.mode = "camera"
        self.off = self.t = self.w = self.start = self.ref = None
        self.jumps, self.seen, self.same = [], 0, 0
        self.trusted = False

    def _arrival(self, wall, why):
        log("Using arrival times:", why)
        self.mode, self.start, self.trusted = "arrival", wall, False

    def __call__(self, raw, wall):
        """Returns (time, unbroken), or None if this picture should be skipped."""
        if self.start is None:
            self.start, self.w, self.t = wall, wall, 0.0
            self.off = -(raw or 0.0)
            return 0.0, False
        self.seen += 1
        dw = max(wall - self.w, 0.0)
        smooth = True
        if self.mode == "camera":
            if raw is None:
                self.same += 1
                t = self.t
            else:
                t = raw + self.off
            if self.seen > 60 and self.same > 0.3 * self.seen:
                self._arrival(wall, "the stream's timestamps repeat or are missing")
                smooth = False
            elif t < self.t - 0.5 or t > self.t + dw + 1.0:
                self.jumps = [x for x in self.jumps if wall - x < 60] + [wall]
                now = self.t + max(dw, 0.04)
                if raw is not None:
                    self.off = now - raw
                t, smooth = now, False
                self.start, self.ref, self.trusted = wall, None, False
                if len(self.jumps) > 5:
                    self._arrival(wall, "the stream's timestamps keep jumping")
            elif t <= self.t:
                self.same += 1
                return None
        if self.mode == "arrival":
            if dw < 0.002:
                return None
            t = self.t + dw
            self.trusted = wall - self.start > self.SETTLE
        elif wall - self.start >= self.SETTLE:
            if self.ref is None:
                self.ref = (t, wall)
            gone = wall - self.ref[1]
            if gone >= self.PROVE:
                off_by = abs((t - self.ref[0]) - gone)
                self.trusted = off_by < 0.01 * gone + 0.7
                if off_by > 0.03 * gone + 1.0:
                    self._arrival(wall, f"the stream's clock runs at {(t - self.ref[0]) / gone:.2f}x real time")
                    smooth = False
        self.t, self.w = t, wall
        return t, smooth


def watch(ha, daylight, tracker):
    live = not os.environ.get("TEST_FILE")
    src = os.environ.get("TEST_FILE") or stream_url()
    opts = {"rtsp_transport": "tcp"} if src.startswith("rtsp") else {}
    with av.open(src, options=opts, timeout=(15, 15)) as box:
        v = box.streams.video[0]
        v.thread_type = "SLICE"
        clock, used, first = Clock(), -1.0, []
        beat, seen = time.monotonic(), 0
        ha.status("Checking the video")
        for frame in box.decode(v):
            if len(first) < 8:
                first.append("none" if frame.time is None else f"{frame.time:.2f}")
                if len(first) == 8:
                    log(f"Video is {frame.width}x{frame.height} {v.codec_context.name}, first timestamps:", " ".join(first))
            got = clock(frame.time, time.monotonic() if live else frame.time)
            if got is None:
                continue
            t, smooth = got
            if not smooth:
                tracker.tracks = []                       # never time a car across a break
            if t - used < 1 / LOOK_FPS - 0.004:
                continue
            used, seen = t, seen + 1
            before = dict(tracker.rejects)
            for r in tracker.process(t, frame.to_ndarray(format="bgr24")):
                if clock.trusted or not live:
                    ha.car(r)
            for why, n in tracker.rejects.items():
                if n > before.get(why, 0):
                    log("Skipped a vehicle:", why)
            if clock.trusted and ha.status_now == "Checking the video":
                log(f"Ready, using {clock.mode} times")
                ha.status("Watching")
            now = time.monotonic()
            if now - beat > 60:
                fps, seen, beat = seen / (now - beat), 0, now
                ha.roll()
                if live and fps < 9:
                    ha.status(f"Video too slow ({fps:.0f} pictures a second)")
                elif clock.trusted:
                    ha.status("Watching")
                if live and not daylight():
                    return "night"
    return "ended"


def main():
    if not OPT.get("stream_url") and not (OPT.get("blueiris_host") and OPT.get("username") and OPT.get("password")):
        log("Open the Configuration tab and enter the Blue Iris address, username and password, then start the app again.")
    ha, daylight, wait = HomeAssistant(), Daylight(), 5
    while True:
        ha.roll()
        if not daylight():
            ha.status(daylight.why)
            time.sleep(60)
            continue
        tracker = SpeedTracker("calibration.json", OPT.get("far_lane_ft", 54.4), OPT.get("near_lane_ft", 55.0))
        began = time.monotonic()
        try:
            why = watch(ha, daylight, tracker)
            if tracker.rejects:
                log("Not counted:", tracker.rejects)
            if os.environ.get("TEST_FILE"):
                time.sleep(1)
                return
            if why == "night":
                continue
            ha.status("Camera stream ended, reconnecting")
        except Exception as e:
            # Never print the address: it holds the password.
            text = str(e) if isinstance(e, RuntimeError) else type(e).__name__
            log("Stream problem:", text)
            ha.status("Can't read the camera, retrying")
        wait = 5 if time.monotonic() - began > 120 else min(wait * 2, 120)
        time.sleep(wait)


if __name__ == "__main__":
    main()
