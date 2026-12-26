"""Vehicle type from CodeProject.AI, and the speeds chart. No MQTT here, so both can be tested alone."""
import csv
import io
import json
import time
import urllib.request
import uuid
from datetime import datetime, timedelta

VEHICLES = {"car", "truck", "bus", "motorcycle", "bicycle", "person"}


def ai_type(url, jpg, timeout=4):
    """Ask CodeProject.AI what the picture shows. Returns 'car', 'truck', 'bus', 'motorcycle',
    'bicycle', 'person', or None. Raises OSError or ValueError if the AI can't be reached."""
    edge = uuid.uuid4().hex
    body = (f"--{edge}\r\nContent-Disposition: form-data; name=\"min_confidence\"\r\n\r\n0.4\r\n"
            f"--{edge}\r\nContent-Disposition: form-data; name=\"image\"; filename=\"car.jpg\"\r\n"
            f"Content-Type: image/jpeg\r\n\r\n").encode() + jpg + f"\r\n--{edge}--\r\n".encode()
    req = urllib.request.Request(url.rstrip("/") + "/v1/vision/detection", data=body,
                                 headers={"Content-Type": f"multipart/form-data; boundary={edge}"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        ans = json.load(r)
    if not ans.get("success", True) and not ans.get("predictions"):
        raise ValueError(ans.get("error") or "the AI said no")
    best, size = None, 0
    for p in ans.get("predictions") or []:
        if p.get("label") in VEHICLES:
            a = (p.get("x_max", 0) - p.get("x_min", 0)) * (p.get("y_max", 0) - p.get("y_min", 0))
            if a > size:
                best, size = p["label"], a
    return best


def read_cars(path, days=7, now=None):
    """Cars from speeds.csv in the last few days: list of (datetime, mph). Not bicycles or people."""
    now = now or datetime.now()
    start = (now - timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0)
    out = []
    try:
        with open(path, newline="") as f:
            rows = csv.reader(f)
            head = next(rows, [])
            kind = head.index("type") if "type" in head else None
            for row in rows:
                try:
                    when, mph = datetime.strptime(row[0], "%Y-%m-%d %H:%M:%S"), float(row[1])
                except (ValueError, IndexError):
                    continue
                if when >= start and not (kind is not None and len(row) > kind and row[kind] in ("bicycle", "person")):
                    out.append((when, mph))
    except OSError:
        pass
    return out


def p85(speeds):
    """The speed 85% of cars stay at or under."""
    s = sorted(speeds)
    if not s:
        return None
    i = 0.85 * (len(s) - 1)
    lo = int(i)
    return round(s[lo] + (s[min(lo + 1, len(s) - 1)] - s[lo]) * (i - lo), 1)


def clock(h):
    """12 -> '12 pm', without strftime flags that Windows lacks."""
    h %= 24
    return f"{h % 12 or 12} {'am' if h < 12 else 'pm'}"


def draw_chart(cars, limit, alert, days=7):
    """PNG bytes: each car's speed by time of day, and cars per hour, over the last few days."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    INK, MUTED, GRID, DOT, LINE = "#191919", "#666666", "#e6e6e6", "#257de0", "#f47230"
    plt.rcParams.update({"font.size": 11, "text.color": INK, "axes.labelcolor": MUTED,
                         "xtick.color": MUTED, "ytick.color": MUTED, "axes.edgecolor": GRID})
    fig, (top, low) = plt.subplots(2, 1, figsize=(10, 6.6), dpi=100, height_ratios=[2.3, 1], sharex=True)
    fig.patch.set_facecolor("white")
    hours = [c[0].hour + c[0].minute / 60 for c in cars]
    mph = [c[1] for c in cars]
    first = min((h for h in hours), default=7)
    last = max((h for h in hours), default=17)
    x0, x1 = max(0, min(7, int(first))), min(24, max(18, int(last) + 1))

    for ax in (top, low):
        ax.set_facecolor("white")
        for side in ("top", "right", "left"):
            ax.spines[side].set_visible(False)
        ax.grid(axis="y", color=GRID, linewidth=1)
        ax.set_axisbelow(True)
        ax.tick_params(length=0)

    top.scatter(hours, mph, s=36, color=DOT, edgecolor="white", linewidth=1.2, zorder=3, label="One car")
    # 85th percentile per hour: what traffic engineers judge a street by
    per = {}
    for h, v in zip(hours, mph):
        per.setdefault(int(h), []).append(v)
    hs = sorted(h for h in per if len(per[h]) >= 3)
    if hs:
        top.plot([h + 0.5 for h in hs], [p85(per[h]) for h in hs], color=LINE, linewidth=2, zorder=4,
                 marker="o", markersize=5, markeredgecolor="white", label="85% of cars at or under")
    ymax = max([alert + 5, limit + 10] + mph) + 2
    floor = min(mph + [limit]) - 3
    top.set_ylim(max(0, 5 * int(floor // 5)), ymax)
    for value, text in ((limit, f"Limit {limit:g}"), (alert, f"Alert {alert:g}")):
        top.axhline(value, color=MUTED, linewidth=1, linestyle=(0, (4, 3)), zorder=2)
        top.text(x1, value, f" {text}", va="center", ha="left", color=MUTED, fontsize=10)
    top.set_ylabel("mph")
    top.legend(loc="lower left", bbox_to_anchor=(0, 1.0), frameon=False, ncol=2, fontsize=10, borderaxespad=0.2)
    span = f"last {days} days" if days > 1 else "today"
    top.set_title(f"Street speeds by time of day, {span} ({len(cars)} car{'' if len(cars) == 1 else 's'})", loc="left", fontsize=13,
                  color=INK, pad=30)

    nd = max(1, len({c[0].date() for c in cars}))
    count = {}
    for h in hours:
        count[int(h)] = count.get(int(h), 0) + 1
    bars = sorted(count)
    low.bar([h + 0.5 for h in bars], [count[h] / nd for h in bars], width=0.86, color=DOT, zorder=3)
    low.set_ylabel("cars an hour\n(average day)")
    ticks = list(range(int(x0 + 0.5), int(x1) + 1))
    low.set_xticks(ticks, [clock(h) for h in ticks])
    low.set_xlim(x0, x1)
    now = datetime.now()
    fig.text(0.01, 0.005, f"Drawn {now:%b} {now.day}, {clock(now.hour)[:-3]}:{now:%M} {clock(now.hour)[-2:]}. "
             "Bicycles and people left out.",
             color=MUTED, fontsize=9)
    fig.tight_layout(rect=(0, 0.02, 0.97, 1), h_pad=2.5)
    out = io.BytesIO()
    fig.savefig(out, format="png")
    plt.close(fig)
    return out.getvalue()
