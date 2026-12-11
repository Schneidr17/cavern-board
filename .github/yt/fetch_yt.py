"""Cavern Board: live YouTube numbers for the Channel tab.

Runs every 10 minutes on GitHub Actions. Reads the channel without any API key:
- the public channel page: name, handle, subscribers (rounded like YouTube shows them),
  total views and number of videos,
- the public RSS feed: the 15 latest videos with their view and like counts.
It keeps a history in yt.json (in the private cavern-data checkout in ./data) so the app
can show views in the last hour, 24 hours and 7 days, and how much each video grew in 24 h.

The channel is found by its permanent id, so renaming the channel or its handle changes nothing.
The run log is public (this repository is public), so it prints counts only.
"""
import json
import os
import re
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET

DATA = os.environ.get("CAVERN_DATA_DIR", "data")
OUT = os.path.join(DATA, "yt.json")
CHANNEL_ID = os.environ.get("YT_CHANNEL_ID", "UCNU9XUGgZztDf4qe8s3WNSg")
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)", "Accept-Language": "en-US,en;q=0.9"}
HOUR = 3600


def get(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read().decode("utf-8", "replace")


def num(text):
    """'55.7K subscribers' -> 55700, '40,732,107 views' -> 40732107."""
    if not text:
        return None
    m = re.search(r"([\d.,]+)\s*([KMB]?)", text.replace(" ", " "))
    if not m:
        return None
    n, unit = m.group(1), m.group(2)
    if unit:
        return int(round(float(n.replace(",", "")) * {"K": 1e3, "M": 1e6, "B": 1e9}[unit]))
    return int(n.replace(",", "").replace(".", ""))


def page_info():
    html = get(f"https://www.youtube.com/channel/{CHANNEL_ID}/about")
    pick = lambda key: (re.search(r'"%s":"([^"]*)"' % key, html) or [None, None])[1]
    title = (re.search(r"<title>(.*?) - YouTube</title>", html) or [None, None])[1]
    handle = (re.search(r'"canonicalBaseUrl":"/(@[^"]+)"', html) or [None, None])[1]
    subs_text = pick("subscriberCountText")
    return {
        "title": title, "handle": handle, "subsText": subs_text,
        "subs": num(subs_text), "views": num(pick("viewCountText")), "videos": num(pick("videoCountText")),
    }


def feed():
    xml = get(f"https://www.youtube.com/feeds/videos.xml?channel_id={CHANNEL_ID}")
    ns = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015",
          "m": "http://search.yahoo.com/mrss/"}
    root = ET.fromstring(xml)
    out = []
    for e in root.findall("a:entry", ns):
        vid = e.findtext("yt:videoId", default="", namespaces=ns)
        pub = e.findtext("a:published", default="", namespaces=ns)
        stats = e.find("m:group/m:community/m:statistics", ns)
        rating = e.find("m:group/m:community/m:starRating", ns)
        title = re.sub(r"#\S+", "", e.findtext("a:title", default="", namespaces=ns)).strip()
        try:
            at = int(time.mktime(time.strptime(pub[:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone) * 1000
        except ValueError:
            at = 0
        out.append({"id": vid, "title": title, "at": at,
                    "views": int(stats.get("views", 0)) if stats is not None else 0,
                    "likes": int(rating.get("count", 0)) if rating is not None else 0})
    return out


def thin(points, now):
    """Keep every reading of the last 48 h, one per hour before that, nothing older than 15 days."""
    keep, last_hour = [], None
    for p in sorted(points, key=lambda x: x[0]):
        age = now - p[0]
        if age > 15 * 86400:
            continue
        if age > 48 * HOUR:
            h = p[0] // HOUR
            if h == last_hour:
                continue
            last_hour = h
        keep.append(p)
    return keep


def delta(points, now, secs):
    """Growth over the last `secs` seconds from a list of [time, value]; None if the history is too short."""
    if len(points) < 2:
        return None
    base = None
    for t, v in points:
        if t <= now - secs:
            base = (t, v)
    # the reference reading must sit near the start of the window, not long before it
    if base is None or base[1] is None or points[-1][1] is None or base[0] < now - secs * 1.5:
        return None
    return max(0, points[-1][1] - base[1])


def main():
    try:
        with open(OUT, encoding="utf-8") as f:
            old = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        old = {}
    now = int(time.time())
    try:
        info = page_info()
    except Exception as e:  # keep going with the feed alone
        print("channel page failed:", type(e).__name__)
        info = {}
    try:
        recent = feed()
    except Exception as e:
        print("feed failed:", type(e).__name__)
        recent = old.get("recent", [])
    if not info and not recent:
        print("nothing read")
        return 1

    hist = old.get("hist", [])           # [time, total views, subscribers]
    if info.get("views"):
        hist.append([now, info["views"], info.get("subs")])
    hist = thin(hist, now)

    vhist = old.get("vhist", {})         # video id -> [[time, views], ...]
    ids = {v["id"] for v in recent}
    vhist = {k: v for k, v in vhist.items() if k in ids}
    for v in recent:
        vhist.setdefault(v["id"], []).append([now, v["views"]])
        vhist[v["id"]] = [p for p in thin(vhist[v["id"]], now) if now - p[0] <= 50 * HOUR]
        v["d24"] = delta(vhist[v["id"]], now, 24 * HOUR)
        v["d1"] = delta(vhist[v["id"]], now, HOUR)

    views_pts = [[p[0], p[1]] for p in hist]
    out = {
        "at": now * 1000, "id": CHANNEL_ID,
        "title": info.get("title") or old.get("title"), "handle": info.get("handle") or old.get("handle"),
        "subs": info.get("subs") or old.get("subs"), "subsText": info.get("subsText") or old.get("subsText"),
        "views": info.get("views") or old.get("views"), "videos": info.get("videos") or old.get("videos"),
        "views1h": delta(views_pts, now, HOUR), "views24h": delta(views_pts, now, 24 * HOUR),
        "views7d": delta(views_pts, now, 7 * 86400),
        "since": hist[0][0] * 1000 if hist else None,
        "recent": recent, "hist": hist, "vhist": vhist,
    }
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    print(f"videos {len(recent)} · history {len(hist)} · page {'ok' if info else 'failed'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
