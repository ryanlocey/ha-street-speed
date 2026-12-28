"""Reads the camera, measures passing cars, reports to Home Assistant over MQTT."""
import csv
import http.client
import json
import os
import queue
import shutil
import socket
import threading
import time
import urllib.parse
import urllib.error
import urllib.request
from datetime import datetime, timedelta

import av
import numpy as np
import cv2
import paho.mqtt.client as mqtt

import extras
from tracker import SpeedTracker

HERE = os.path.dirname(os.path.abspath(__file__))
# As a Home Assistant app, everything lives in /data and /share. Run on its own (on the Blue Iris PC,
# say) it keeps options.json, its data and its pictures next to this file.
ALONE = not os.path.isdir("/data")
OPT = json.load(open(os.environ.get("OPTIONS_FILE") or ("/data/options.json" if not ALONE else os.path.join(HERE, "options.json"))))
DATA = os.environ.get("DATA_DIR") or ("/data" if not ALONE else os.path.join(HERE, "data"))
SHARE = os.path.join(os.environ.get("SHARE_DIR") or ("/share" if not ALONE else HERE), "street_speed")
os.makedirs(DATA, exist_ok=True)
TOKEN = os.environ.get("SUPERVISOR_TOKEN", "")
HA_URL, HA_TOKEN = (OPT.get("ha_url") or "").rstrip("/"), OPT.get("ha_token") or ""
CAN_ASK_HA = bool(TOKEN or (HA_URL and HA_TOKEN))

if os.name == "nt":
    # Windows starts scheduled tasks at below-normal priority, so a busy Blue Iris PC starves the video
    # reading. The app itself needs little; asking for a bit more than normal keeps it at full speed.
    try:
        import ctypes
        ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), 0x8000)
    except Exception:
        pass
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
    """GET from the Supervisor, or straight from Home Assistant when running on another computer."""
    if not TOKEN and HA_URL and HA_TOKEN:
        if not path.startswith("/core/"):
            raise ApiError("only Home Assistant itself can be asked from another computer")
        req = urllib.request.Request(HA_URL + path.removeprefix("/core"), headers={"Authorization": f"Bearer {HA_TOKEN}"})
        try:
            with urllib.request.urlopen(req, timeout=10) as a:
                return json.load(a)
        except urllib.error.HTTPError as e:
            raise ApiError(f"{e.code} {e.reason}") from None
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
    if OPT.get("mqtt_username") or ALONE:
        return {"host": OPT.get("mqtt_host") or "core-mosquitto", "port": int(OPT.get("mqtt_port") or 1883),
                "username": OPT.get("mqtt_username") or "", "password": OPT.get("mqtt_password", "")}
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
        "p85": ("85% of cars at or under today", "mph", "mdi:speedometer-slow", "{{ value_json.p85 }}", "today"),
        "show_vehicles": ("Show watchers tonight", "vehicles", "mdi:car-side", "{{ value_json.vehicles }}", "show"),
        "show_people": ("People watching the show tonight", "people", "mdi:account-group", "{{ value_json.people }}", "show"),
        "show_slowed": ("Cars that slowed for the show tonight", "vehicles", "mdi:car-clock", "{{ value_json.slowed | default(0) }}", "show"),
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
        self.c.on_message = self._message
        self.WATCHERS = OPT.get("watchers_topic", "show/watchers")
        self.SLOW = OPT.get("slow_topic", "show/slow")
        self.code = self._code_stamp()
        self.day, self.speeds = self._load()
        self.show = self._load_show()
        self.status_now = "Starting"
        self.ai_url = (OPT.get("ai_url") or "").strip() or (
            f"http://{OPT.get('blueiris_host') or 'localhost'}:32168" if not OPT.get("stream_url") else "")
        self.ai_told = 0.0
        self.chart_due, self.chart_at = True, 0.0
        self.jobs = queue.Queue()
        threading.Thread(target=self._worker, daemon=True).start()
        self.c.connect_async(s["host"], int(s["port"]))
        self.c.loop_start()

    # Slow work (asking the AI, drawing the chart) happens here, so the camera is never kept waiting.
    def _worker(self):
        while True:
            job, *args = self.jobs.get()
            try:
                getattr(self, job)(*args)
            except Exception as e:
                log(f"Problem in {job}:", type(e).__name__, e)
            finally:
                self.jobs.task_done()

    def car(self, r):
        self.jobs.put(("_car", r))

    def roll(self):
        self.jobs.put(("_roll",))

    def tick(self):
        """Once a minute: redraw the chart if new cars came in."""
        self.jobs.put(("_tick",))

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
                # The daily car count only goes up until midnight, so Home Assistant can chart cars per hour from it.
                p["state_class"] = "total_increasing" if key == "count" else "measurement"
            if key == "speed":
                p["json_attributes_topic"] = f"{BASE}/last"
            c.publish(f"homeassistant/sensor/{BASE}/{key}/config", json.dumps(p), qos=1, retain=True)
        c.publish(f"homeassistant/image/{BASE}/picture/config", json.dumps({
            "name": "Last car picture", "unique_id": f"{BASE}_picture", "default_entity_id": f"image.{BASE}_picture",
            "image_topic": f"{BASE}/picture", "content_type": "image/jpeg", "device": dev,
            "availability_topic": f"{BASE}/available"}), qos=1, retain=True)
        c.publish(f"homeassistant/image/{BASE}/chart/config", json.dumps({
            "name": "Speeds chart", "unique_id": f"{BASE}_chart", "default_entity_id": f"image.{BASE}_chart",
            "image_topic": f"{BASE}/chart", "content_type": "image/png", "device": dev,
            "availability_topic": f"{BASE}/available"}), qos=1, retain=True)
        c.publish(f"{BASE}/available", "online", qos=1, retain=True)
        self.today()
        self._show_publish()
        c.publish(f"{BASE}/status", self.status_now, retain=True)
        for t in (self.WATCHERS, self.SLOW):
            if t:
                c.subscribe(t, qos=1)
        self.chart_due = True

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

    def _roll(self):
        now = datetime.now().strftime("%Y-%m-%d")
        if now != self.day:
            self.day, self.speeds = now, []
            self._save()
            self.today()
            self._tidy()
            self.chart_due = True
        if self.show["night"] != self._night():
            self.show = {"night": self._night(), "vehicles": 0, "people": 0, "slowed": 0, "last": None}
            self._show_save()
            self._show_publish()

    @staticmethod
    def _code_stamp():
        names = ("main.py", "tracker.py", "extras.py", "calibration.json", "options.json")
        return [os.path.getmtime(os.path.join(HERE, n)) if os.path.exists(os.path.join(HERE, n)) else 0 for n in names]

    def _tick(self):
        if ALONE and self._code_stamp() != self.code:
            # New files or settings were copied in: stop, and start.bat starts the new version in 30 seconds.
            log("The app's files or settings changed, restarting")
            self.c.publish(f"{BASE}/available", "offline", qos=1, retain=True).wait_for_publish(5)
            os._exit(0)
        self._roll()
        if self.chart_due and time.time() - self.chart_at > 600:
            self.chart_due, self.chart_at = False, time.time()
            cars = extras.read_cars(f"{SHARE}/speeds.csv", days=7)
            png = extras.draw_chart(cars, OPT.get("speed_limit_mph", 20), OPT["alert_mph"])
            self.c.publish(f"{BASE}/chart", png, retain=True)

    # ---------- show watchers, counted from Blue Iris's messages ----------
    @staticmethod
    def _night():
        """A show night runs noon to noon, so after midnight still counts as the same night."""
        return (datetime.now() - timedelta(hours=12)).strftime("%Y-%m-%d")

    def _load_show(self):
        try:
            d = json.load(open(f"{DATA}/show.json"))
            if d["night"] == self._night():
                return d
        except (OSError, ValueError, KeyError):
            pass
        return {"night": self._night(), "vehicles": 0, "people": 0, "slowed": 0, "last": None}

    def _show_save(self):
        tmp = f"{DATA}/show.tmp"
        with open(tmp, "w") as f:
            json.dump(self.show, f)
        os.replace(tmp, f"{DATA}/show.json")

    def _show_publish(self):
        self.c.publish(f"{BASE}/show", json.dumps(self.show), qos=1, retain=True)

    def _message(self, c, userdata, msg):
        self.jobs.put(("_watcher", msg.payload.decode("utf-8", "replace"), msg.topic == self.SLOW))

    def _watcher(self, text, slow=False):
        """Blue Iris says what it saw, like "car:90%" or "person:85%"."""
        pause = (OPT.get("pause_while_on") or "").strip()
        if pause and CAN_ASK_HA:
            try:
                if api(f"/core/api/states/{pause}")["state"] != "on":
                    return                                    # only count while the show is on
            except Exception as e:
                log(f"Could not read {pause}:", type(e).__name__)
        self._roll()
        text = text.lower()
        vehicle = any(w in text for w in ("car", "truck", "bus", "vehicle", "motorcycle"))
        if slow:                       # from the "slowed down" camera: vehicles only
            kind = "slowed" if vehicle else None
        else:
            kind = "people" if "person" in text else "vehicles" if vehicle else None
        if not kind:
            return
        self.show[kind] = self.show.get(kind, 0) + 1
        self.show["last"] = datetime.now().astimezone().isoformat(timespec="seconds")
        self._show_save()
        self._show_publish()
        what = {"vehicles": "vehicle stopped", "people": "person", "slowed": "vehicle slowed down"}[kind]
        log(f"Show watcher: {what} ({self.show['vehicles']} stopped, {self.show.get('slowed', 0)} slowed, {self.show['people']} people tonight)")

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

    @staticmethod
    def _jpg(r):
        if r.get("picture") is None:
            return None
        ok, jpg = cv2.imencode(".jpg", r["picture"], [cv2.IMWRITE_JPEG_QUALITY, 90])
        return jpg if ok else None

    def _kind(self, jpg):
        """What CodeProject.AI on the Blue Iris PC says the vehicle is, if it can be reached."""
        if not self.ai_url or self.ai_url == "off" or jpg is None:
            return None
        try:
            return extras.ai_type(self.ai_url, jpg.tobytes(), timeout=10)
        except Exception as e:
            if time.time() - self.ai_told > 3600:
                log(f"Could not ask the AI at {self.ai_url} for the vehicle type:", type(e).__name__, e)
                self.ai_told = time.time()
            return None

    def _picture(self, r, when, jpg):
        """Save the car's picture, show it in Home Assistant, and return its file name."""
        if jpg is None or not OPT["keep_pictures_days"]:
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
            "fastest": max(s) if s else None, "over": sum(v >= OPT["alert_mph"] for v in s),
            "p85": extras.p85(s)}), qos=1, retain=True)

    @staticmethod
    def notify_mph():
        """Speed at which a phone alert is worth sending: the alert speed plus notify_over_percent."""
        return round(OPT["alert_mph"] * (1 + OPT.get("notify_over_percent", 10) / 100), 1)

    def _car(self, r):
        self._roll()
        when = datetime.now().astimezone()
        jpg = self._jpg(r)
        kind, color = self._kind(jpg), r.get("color")
        if kind in ("bicycle", "person") and r["mph"] < 20:
            log(f"Not counted: a {kind} at {r['mph']} mph")
            self._csv(when, r, "", kind, color)
            return
        self.speeds.append(r["mph"])
        self._save()
        pic = self._picture(r, when, jpg)
        what = " ".join(x for x in (color, kind) if x) or None
        msg = json.dumps({"mph": r["mph"], "direction": r["direction"], "lane": r["lane"], "picture": pic,
                          "measured_at": when.isoformat(timespec="seconds"), "type": kind, "color": color, "vehicle": what,
                          "over_alert_speed": r["mph"] >= OPT["alert_mph"],
                          "notify": r["mph"] >= self.notify_mph(), "notify_mph": self.notify_mph()})
        self.c.publish(f"{BASE}/last", msg, qos=1, retain=True)
        self.c.publish(f"{BASE}/car", msg, qos=1, retain=False)      # one message per car, for automations
        self.today()
        self._csv(when, r, pic, kind, color)
        self.chart_due = True
        log(f"{r['mph']} mph, {r['direction']}, {r['lane']} lane" + (f", {what}" if what else ""))

    HEAD = ["time", "mph", "direction", "lane", "picture", "type", "color"]

    def _csv(self, when, r, pic, kind, color):
        try:
            os.makedirs(SHARE, exist_ok=True)
            path = f"{SHARE}/speeds.csv"
            if os.path.exists(path):
                with open(path, newline="") as f:
                    head = next(csv.reader(f), [])
                if head != self.HEAD:                       # older file: give it the new columns' names
                    with open(path, newline="") as f:
                        rows = list(csv.reader(f))[1:]
                    with open(path + ".tmp", "w", newline="") as f:
                        csv.writer(f).writerows([self.HEAD] + rows)
                    os.replace(path + ".tmp", path)
            new = not os.path.exists(path)
            with open(path, "a", newline="") as f:
                w = csv.writer(f)
                if new:
                    w.writerow(self.HEAD)
                w.writerow([when.strftime("%Y-%m-%d %H:%M:%S"), r["mph"], r["direction"], r["lane"], pic, kind or "", color or ""])
        except OSError as e:
            log("Could not write the log file:", e)


class Daylight:
    """Says whether to watch: only in daylight, and not while the light show is on."""
    def __init__(self):
        self.ok, self.next, self.why = True, 0, ""

    def _state(self, entity):
        return api(f"/core/api/states/{entity}")

    def __call__(self):
        if CAN_ASK_HA and time.time() > self.next:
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
            if gone >= self.PROVE and not self.trusted:
                # Only a first check. A busy computer that falls behind the video also makes the camera
                # clock look slow, so a mismatch here is no reason to give up on the camera's own times.
                self.trusted = True
        self.t, self.w = t, wall
        return t, smooth


def watch(ha, daylight, tracker):
    live = not os.environ.get("TEST_FILE")
    src = os.environ.get("TEST_FILE") or stream_url()
    opts = {"rtsp_transport": "tcp"} if src.startswith("rtsp") else {}
    with av.open(src, options=opts, timeout=(15, 15)) as box:
        v = box.streams.video[0]
        v.thread_type = "AUTO"                         # spread decoding over the cores
        clock, used, first = Clock(), -1.0, []
        beat, seen = time.monotonic(), 0
        # Timing report every 10 minutes: how evenly the camera's pictures arrive.
        report, gaps, last_pts, wall0, pts0, decoded = time.monotonic(), [], None, None, None, 0
        behind_ref, skipped_late = None, 0
        ha.status("Checking the video")
        for frame in box.decode(v):
            if len(first) < 8:
                first.append("none" if frame.time is None else f"{frame.time:.2f}")
                if len(first) == 8:
                    log(f"Video is {frame.width}x{frame.height} {v.codec_context.name}, first timestamps:", " ".join(first))
            if frame.time is not None:
                if last_pts is not None:
                    gaps.append(frame.time - last_pts)
                if wall0 is None:
                    wall0, pts0 = time.monotonic(), frame.time
                last_pts = frame.time
            decoded += 1
            if live and time.monotonic() - report > 600 and gaps:
                g = np.array(gaps)
                wall = time.monotonic() - wall0
                log(f"Timing: {decoded / (time.monotonic() - report):.1f} pictures/s from the camera, gaps median "
                    f"{np.median(g) * 1000:.0f} ms, 95% under {np.percentile(g, 95) * 1000:.0f} ms, longest "
                    f"{g.max() * 1000:.0f} ms, {np.mean(g <= 0) * 100:.0f}% repeated or backwards; camera clock "
                    f"{(last_pts - pts0) / wall:.3f}x real time; using {clock.mode} times; "
                    f"{skipped_late} pictures skipped to keep up")
                report, gaps, decoded, skipped_late = time.monotonic(), [], 0, 0
            got = clock(frame.time, time.monotonic() if live else frame.time)
            if got is None:
                continue
            t, smooth = got
            if not smooth:
                tracker.tracks = []                       # never time a car across a break
                behind_ref = None
            # Falling behind the live video: skip pictures until caught up, rather than timing cars late.
            if live and clock.mode == "camera":
                wall_now = time.monotonic()
                if behind_ref is None:
                    behind_ref = (t, wall_now)
                behind = (wall_now - behind_ref[1]) - (t - behind_ref[0])
                if behind < 0:
                    behind_ref = (t, wall_now)            # running ahead just means it caught up
                elif behind > 0.5:
                    skipped_late += 1
                    continue
            if t - used < 1 / LOOK_FPS - 0.004:
                continue
            used, seen = t, seen + 1
            before = dict(tracker.rejects)
            for r in tracker.process(t, frame.to_ndarray(format="bgr24")):
                if clock.trusted or not live:
                    if tracker.detail:
                        log(f"  measured {r['mph']} mph from: {tracker.detail}")
                    ha.car(r)
            for why, n in tracker.rejects.items():
                if n > before.get(why, 0):
                    log("Skipped a vehicle:", why + (f" [{tracker.detail}]" if tracker.detail and why != "did not cross the whole stretch" else ""))
            if clock.trusted and ha.status_now == "Checking the video":
                log(f"Ready, using {clock.mode} times")
                ha.status("Watching")
            now = time.monotonic()
            if now - beat > 60:
                fps, seen, beat = seen / (now - beat), 0, now
                ha.tick()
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
        ha.tick()
        if not daylight():
            ha.status(daylight.why)
            time.sleep(60)
            continue
        tracker = SpeedTracker(os.path.join(HERE, "calibration.json"), OPT.get("far_lane_ft", 54.4), OPT.get("near_lane_ft", 55.0))
        began = time.monotonic()
        try:
            why = watch(ha, daylight, tracker)
            if tracker.rejects:
                log("Not counted:", tracker.rejects)
            if os.environ.get("TEST_FILE"):
                ha.jobs.join()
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
