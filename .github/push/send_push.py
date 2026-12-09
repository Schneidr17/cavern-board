"""Cavern Board phone notifications.

Runs every few minutes on GitHub Actions. It reads the synced board (board.json) and the
calendar feed (agenda.json) from the private cavern-data checkout in ./data, works out
which notifications are due, and sends them with Web Push to every device that turned
phone notifications on in the app (state.pushSubs).

What it sends:
- a reminder before each timed calendar event (pushCfg.lead minutes before),
- a morning summary (overdue, due today, Top 3, bills),
- an evening nudge for the habits not done yet,
- a test message whenever the app asks for one (state.pushTest).

The run log is public (this repository is public), so it prints counts only, never titles.
What was already sent is kept in data/push-state.json so nothing arrives twice.
"""
import datetime as dt
import json
import os
import sys
from zoneinfo import ZoneInfo

from pywebpush import WebPushException, webpush

DATA = os.environ.get("CAVERN_DATA_DIR", "data")
STATE_FILE = os.path.join(DATA, "push-state.json")
SITE = "https://schneidr17.github.io/cavern-board/"
LATE_LIMIT = dt.timedelta(hours=2)   # after a long outage, skip alerts older than this


def load(name, default):
    try:
        with open(os.path.join(DATA, name), encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def hhmm(value, fallback):
    try:
        h, m = (int(x) for x in str(value).split(":")[:2])
        return h, m
    except ValueError:
        return fallback


def build(board, agenda, now, sent):
    """Return the notifications due now as (id, title, body, tag)."""
    cfg = board.get("pushCfg") or {}
    tz = now.tzinfo
    today = now.date().isoformat()
    out = []

    def due(nid, fire, title, body, tag, until=None):
        if nid in sent or now < fire or now - fire > LATE_LIMIT:
            return
        if until is not None and now >= until:
            return
        out.append((nid, title, body, tag))

    # test message requested from the app
    t = board.get("pushTest")
    if t:
        fire = dt.datetime.fromtimestamp(int(t) / 1000, tz)
        due(f"test:{t}", fire, "✅ Cavern", "Notificações no celular funcionando! Pode fechar o app.", "cavern-test")

    # calendar events with a start time
    if cfg.get("events", True):
        lead = dt.timedelta(minutes=int(cfg.get("lead", 10)))
        hidden = set(board.get("agHidden") or [])
        for ev in (agenda.get("events") or []):
            start = (ev.get("start") or {}).get("dateTime")
            if not start or ev.get("status") == "cancelled" or ev.get("_calId") in hidden:
                continue
            s = dt.datetime.fromisoformat(start).astimezone(tz)
            title = "⏰ " + (ev.get("summary") or "Evento")
            body = "Começa às " + s.strftime("%H:%M")
            if ev.get("location"):
                body += " · " + ev["location"]
            due(f"ev:{ev.get('id')}:{start}", s - lead, title, body, "ev-" + str(ev.get("id"))[:40], until=s)

    # morning summary
    if cfg.get("morningOn", True):
        h, m = hhmm(cfg.get("morning", "07:00"), (7, 0))
        fire = now.replace(hour=h, minute=m, second=0, microsecond=0)
        live = [c for c in (board.get("cards") or []) if c.get("status") != "done"]
        overdue = sum(1 for c in live if c.get("due") and c["due"] < today)
        due_today = sum(1 for c in live if c.get("due") == today)
        top = [c.get("title", "") for c in live if c.get("pinned")]
        parts = []
        if overdue:
            parts.append(f"{overdue} atrasada{'s' if overdue > 1 else ''}")
        if due_today:
            parts.append(f"{due_today} para hoje")
        bills = []
        month = today[:7]
        for b in ((board.get("finance") or {}).get("bills") or []):
            if (b.get("paid") or {}).get(month):
                continue
            day = int(b.get("day") or 1)
            if day <= now.day + 1:
                bills.append(b.get("name", "conta"))
        if bills:
            parts.append("Contas: " + ", ".join(bills))
        if top:
            parts.append("Top 3: " + " · ".join(top))
        body = " — ".join(parts) if parts else "Nada vencendo hoje. Escolha seu Top 3!"
        due(f"am:{today}", fire, "☀️ Bom dia! Seu dia no Cavern", body, "cavern-morning")

    # evening habits
    if cfg.get("habitsOn", True):
        h, m = hhmm(cfg.get("evening", "21:30"), (21, 30))
        fire = now.replace(hour=h, minute=m, second=0, microsecond=0)
        done = (board.get("habitLog") or {}).get(today) or {}
        missing = [x.get("name", "") for x in (board.get("habits") or []) if not done.get(x.get("id"))]
        if missing:
            due(f"pm:{today}", fire, "🔥 Hábitos de hoje", "Ainda falta: " + ", ".join(missing), "cavern-habits")

    return out


def main():
    board = load("board.json", None)
    if board is None:
        print("board.json not found")
        return 0
    agenda = load("agenda.json", {})
    state = load("push-state.json", {"sent": {}, "dead": []})
    state.setdefault("sent", {})
    state.setdefault("dead", [])

    subs = [s for s in (board.get("pushSubs") or [])
            if s.get("endpoint") and (s.get("keys") or {}).get("p256dh") and s["endpoint"] not in state["dead"]]
    if not subs:
        print("no devices")
        return 0

    tz = ZoneInfo((board.get("pushCfg") or {}).get("tz") or "America/Sao_Paulo")
    now = dt.datetime.now(tz)
    items = build(board, agenda, now, state["sent"])

    key = os.environ.get("VAPID_PRIVATE", "").strip()
    if items and not key:
        print("VAPID_PRIVATE secret missing")
        return 1

    delivered = 0
    for nid, title, body, tag in items:
        payload = json.dumps({"title": title, "body": body, "tag": tag, "url": SITE}, ensure_ascii=False)
        for s in subs:
            if s["endpoint"] in state["dead"]:
                continue
            try:
                webpush(subscription_info={"endpoint": s["endpoint"], "keys": s["keys"]}, data=payload,
                        vapid_private_key=key, vapid_claims={"sub": "https://schneidr17.github.io"}, ttl=3600)
                delivered += 1
            except WebPushException as e:
                code = getattr(e.response, "status_code", None)
                if code in (404, 410):          # the device unsubscribed or the app was removed
                    state["dead"].append(s["endpoint"])
                else:
                    print(f"push failed with status {code}")
        state["sent"][nid] = int(now.timestamp())

    cutoff = now.timestamp() - 3 * 86400
    state["sent"] = {k: v for k, v in state["sent"].items() if v > cutoff}
    state["dead"] = state["dead"][-50:]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    print(f"devices {len(subs)} · notifications {len(items)} · deliveries {delivered}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
