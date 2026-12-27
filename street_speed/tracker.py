"""Vehicle speed from one fixed camera. No network code here, so it can be tested on clips."""
import json
from collections import deque

import cv2
import numpy as np

FT_S_TO_MPH = 15 / 22


class SpeedTracker:
    # Vehicles in the near lane sit lower in the picture. In the measured picture size, the bottom of a
    # far-lane vehicle is at about 319-327 and a near-lane one at about 346. Between the two is the split.
    LANE_SPLIT_Y = 337

    def __init__(self, calibration, far_lane_ft=55.0, near_lane_ft=None):
        self.detail = ""
        c = json.load(open(calibration))
        self.w, self.h = c["measured_width"], c["measured_height"]
        self.y0, self.y1 = c["band"]
        self.lo, self.hi = c["window"]
        self.horizon, self.k = c["horizon_y"], c["k"]
        near_lane_ft = far_lane_ft if near_lane_ft is None else near_lane_ft
        self.scale = {"far": far_lane_ft / c["calibrated_distance_ft"], "near": near_lane_ft / c["calibrated_distance_ft"]}
        self.ruler = [np.array(c[n]).T for n in ("ruler_left", "ruler_right")]
        self.samples = deque(maxlen=25)
        self.bg = None
        self.last_sample = self.last_bg = -1e9
        self.tracks = []
        self.rejects = {}

    # ---------- picture -> moving shapes ----------
    def _crop(self, frame):
        if frame.shape[1] != self.w or frame.shape[0] != self.h:
            inter = cv2.INTER_AREA if frame.shape[1] > self.w else cv2.INTER_LINEAR
            frame = cv2.resize(frame, (self.w, self.h), interpolation=inter)
        return frame[self.y0:self.y1]

    def _learn(self, t, crop, busy):
        # Only learn the empty street, unless something has been sitting there a long time.
        if (not busy or len(self.samples) < 5) and t - self.last_sample >= 1.0:
            self.samples.append(crop.copy())
            self.last_sample = t
            if self.bg is None or len(self.samples) < 10 or t - self.last_bg >= 5:
                self.bg = np.median(np.stack(self.samples), axis=0).astype(np.uint8)
                self.last_bg = t

    def _blobs(self, crop):
        d = cv2.absdiff(crop, self.bg).max(axis=2)
        m = (d > 35).astype(np.uint8)
        if m.mean() > 0.55:            # whole picture changed: lighting, not a car
            return None
        m = cv2.morphologyEx(m, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
        m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((15, 25), np.uint8))
        n, _, st, _ = cv2.connectedComponentsWithStats(m)
        return [(int(x), int(x + w), int(y + h + self.y0)) for x, y, w, h, a in st[1:n] if a > 700 and w > 40]

    # ---------- follow shapes from frame to frame ----------
    def process(self, t, frame):
        """Feed one picture taken at time t (seconds). Returns a list of finished passes."""
        crop, done = self._crop(frame), []
        busy = bool(self.tracks)
        stuck = any(t - tr["start"] > 20 for tr in self.tracks)
        self._learn(t, crop, busy and not stuck)
        if self.bg is None or len(self.samples) < 5:
            return done
        blobs = self._blobs(crop)
        if blobs is None:
            self.samples.clear(); self.bg = None; self.tracks = []
            return done
        free = list(blobs)
        for tr in self.tracks:
            c = (tr["p"][-1][1] + tr["p"][-1][2]) / 2
            reach = 60 + 2200 * (t - tr["p"][-1][0])
            near = min(free, key=lambda b: abs((b[0] + b[1]) / 2 - c), default=None)
            if near and abs((near[0] + near[1]) / 2 - c) < reach:
                tr["p"].append((t, *near)); free.remove(near)
                self._photo(tr, near, frame)
        for b in free:
            self.tracks.append({"start": t, "p": [(t, *b)]})
        alive = []
        for tr in self.tracks:
            if t - tr["p"][-1][0] > 0.4:
                r = self._measure(tr["p"])
                if r:
                    r["picture"] = tr.get("photo")
                    r["color"] = vehicle_color(tr["pixels"]) if "pixels" in tr else None
                    done.append(r)
            else:
                alive.append(tr)
        self.tracks = alive
        return done

    def _photo(self, tr, b, frame):
        """Keep the clearest view: the car nearest the middle of the measured stretch."""
        off = abs((b[0] + b[1]) / 2 - 500)
        if off > 120 or off >= tr.get("off", 1e9):
            return
        tr["off"] = off
        sx, sy = frame.shape[1] / self.w, frame.shape[0] / self.h
        wide = b[1] - b[0]
        top, low = b[2] - max(80, 0.48 * wide) - 12, b[2] + 8
        tr["photo"] = frame[max(0, int(top * sy)):int(low * sy), max(0, int((b[0] - 15) * sx)):int((b[1] + 15) * sx)].copy()
        # The vehicle's own pixels, for its color: what differs from the empty street, in the band
        # between the windows and the wheels (shadows lie lower down, on the road).
        crop = self._crop(frame)[:, b[0]:b[1]]
        street = self.bg[:, b[0]:b[1]]
        moved = cv2.absdiff(crop, street).max(axis=2) > 35
        moved[b[2] - self.y0 + 1:] = False
        cols = moved.any(axis=0)
        if cols.sum() > 10:
            top = np.where(cols, moved.argmax(axis=0), 0)
            rows = np.arange(moved.shape[0])[:, None]
            tall = b[2] - self.y0 - top
            body = moved & (rows >= top + 0.45 * tall) & (rows <= top + 0.75 * tall)
            tr["pixels"] = crop[body]

    # ---------- followed shape -> speed ----------
    def _no(self, why):
        self.rejects[why] = self.rejects.get(why, 0) + 1
        return None

    def _describe(self, info):
        """One line about how each end of the vehicle was timed, for working out why cars are skipped."""
        parts = []
        for name, d in zip(("front", "back"), info):
            if d is None:
                parts.append(f"{name} -")
                continue
            parts.append(f"{name} {d['mph']:.1f} ({d['n']} pts, kept {d['kept']:.0%}, rms {d['rms']:.2f} ft, "
                         f"gaps {d['gap_med'] * 1000:.0f}/{d['gap_max'] * 1000:.0f} ms)")
        return "; ".join(parts)

    def _measure(self, pts):
        p = np.array(pts, float)
        span = self.hi - self.lo
        if p[:, 1].min() > self.hi or p[:, 2].max() < self.lo:
            return None                                   # never entered the measured stretch
        fits, why, info = [], "did not cross the whole stretch", [None, None]
        self.detail = ""
        for e in (0, 1):
            x = p[:, 1 + e]
            ok = (x > self.lo) & (x < self.hi)
            if ok.sum() < 5 or np.ptp(x[ok]) < 0.75 * span:
                fits.append(None)
                continue
            t = p[ok, 0] - p[ok, 0][0]
            ft = np.interp(x[ok], self.ruler[e][0], self.ruler[e][1])
            # A vehicle's own shadow can join or leave one end of it, so that end jumps.
            # Fit a straight line, drop points far off it, fit again.
            keep = np.ones(len(t), bool)
            for _ in range(3):
                slope, icpt = np.polyfit(t[keep], ft[keep], 1)
                keep = np.abs(slope * t + icpt - ft) < 2.0
                if keep.sum() < 5:
                    break
            rms = float(np.sqrt(np.mean((slope * t[keep] + icpt - ft[keep]) ** 2))) if keep.any() else 99.0
            gaps = np.diff(t) if len(t) > 1 else np.array([0.0])
            info[e] = {"mph": abs(slope) * FT_S_TO_MPH, "n": int(ok.sum()), "kept": float(keep.mean()), "rms": rms,
                       "gap_med": float(np.median(gaps)), "gap_max": float(gaps.max())}
            good = (keep.sum() >= 5 and keep.mean() >= 0.6 and np.ptp(x[ok][keep]) >= 0.6 * span and rms <= 1.0)
            if not good:
                why = "did not move smoothly"
                fits.append(None)
                continue
            fits.append((slope * FT_S_TO_MPH, keep.mean()))
        if fits[0] and fits[1]:
            a, b = fits[0][0], fits[1][0]
            if a * b <= 0 or abs(abs(a) - abs(b)) > 0.12 * max(abs(a), abs(b)):
                if min(fits[0][1], fits[1][1]) >= 0.95:
                    self.detail = self._describe(info)
                    return self._no("front and back disagreed")
                a = b = (fits[0] if fits[0][1] > fits[1][1] else fits[1])[0]   # trust the cleaner end
        elif fits[0] or fits[1]:
            a = b = (fits[0] or fits[1])[0]                                       # only one end was clean
        else:
            self.detail = self._describe(info)
            return self._no(why)
        self.detail = self._describe(info)
        mid = (p[:, 1] + p[:, 2]) / 2
        near = (mid > 380) & (mid < 620)
        if not near.any():
            return self._no("no clear view")
        bottom = float(np.median(p[near, 3]))
        lane = "near" if bottom >= self.LANE_SPLIT_Y else "far"
        mph = self.k * (abs(a) + abs(b)) / 2 / (bottom - self.horizon) * self.scale[lane]
        if not 3 <= mph <= 90:
            return self._no("impossible speed")
        return {"mph": round(float(mph), 1),
                "direction": "right to left" if a > 0 else "left to right",
                "lane": lane,
                "time": float(p[near, 0].mean())}


HUES = [("red", 0, 9), ("orange", 9, 20), ("yellow", 20, 35), ("green", 35, 85), ("blue", 85, 130), ("purple", 130, 165), ("red", 165, 181)]


def vehicle_color(body):
    """Main color of a vehicle from the BGR pixels of its body (N x 3)."""
    if len(body) < 150:
        return None
    hsv = cv2.cvtColor(body.reshape(-1, 1, 3), cv2.COLOR_BGR2HSV).reshape(-1, 3).astype(int)
    h, sat, v = hsv.T
    colored = (sat >= 50) & (v >= 35)          # very dark pixels have no reliable hue
    shares = {}
    for name, a, b in HUES:
        shares[name] = shares.get(name, 0) + (colored & (h >= a) & (h < b)).mean()
    best = max(shares, key=shares.get)
    # A real paint color covers much of the body and is one hue, not the mix that low sun casts on dark paint.
    if shares[best] >= 0.3 and shares[best] >= 0.65 * colored.mean():
        return ("dark " if np.median(v[colored]) < 80 else "") + best
    mid = np.median(v)
    return "black" if mid < 50 else "dark gray" if mid < 95 else "silver/gray" if mid < 140 else "white"
