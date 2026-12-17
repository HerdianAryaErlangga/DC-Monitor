"""DC Monitor: dashboard monitoring data center berbasis Flask + API Proxmox VE."""
import logging
import os
import sqlite3
import threading
import time
from contextlib import closing

import requests
from flask import Flask, jsonify, render_template, request

log = logging.getLogger("dcmon")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


def env(name, default=""):
    return os.environ.get(name, default)


PVE_HOST = env("PVE_HOST", "192.168.1.10")
PVE_PORT = env("PVE_PORT", "8006")
PVE_TOKEN_ID = env("PVE_TOKEN_ID")          # contoh: monitor@pve!monitoring
PVE_TOKEN_SECRET = env("PVE_TOKEN_SECRET")
PVE_VERIFY_SSL = env("PVE_VERIFY_SSL", "false").lower() == "true"

POLL_SECONDS = int(env("POLL_SECONDS", "15"))
CPU_LIMIT = float(env("CPU_LIMIT", "90"))
CPU_SUSTAINED_POLLS = int(env("CPU_SUSTAINED_POLLS", "4"))
MEM_LIMIT = float(env("MEM_LIMIT", "90"))
DISK_LIMIT = float(env("DISK_LIMIT", "85"))
HISTORY_DAYS = int(env("HISTORY_DAYS", "7"))
DB_PATH = env("DB_PATH", "dcmon.db")

TG_TOKEN = env("TELEGRAM_BOT_TOKEN")
TG_CHAT = env("TELEGRAM_CHAT_ID")
TG_NOTIFY_WARN = env("TELEGRAM_NOTIFY_WARN", "false").lower() == "true"

if not PVE_VERIFY_SSL:
    requests.packages.urllib3.disable_warnings()

app = Flask(__name__)

# ---------------------------------------------------------------- database


def db():
    return sqlite3.connect(DB_PATH, timeout=10)


def init_db():
    with closing(db()) as c:
        c.execute("CREATE TABLE IF NOT EXISTS samples (ts INTEGER, node TEXT, cpu REAL, mem REAL)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_samples ON samples (node, ts)")
        c.execute("CREATE TABLE IF NOT EXISTS events (ts INTEGER, level TEXT, text TEXT)")
        c.commit()


def log_event(level, text):
    with closing(db()) as c:
        c.execute("INSERT INTO events VALUES (?,?,?)", (int(time.time()), level, text))
        c.commit()


def save_samples(nodes):
    now = int(time.time())
    with closing(db()) as c:
        c.executemany(
            "INSERT INTO samples VALUES (?,?,?,?)",
            [(now, n["name"], n["cpu"], n["mem_pct"]) for n in nodes if n["status"] == "online"],
        )
        c.commit()


def prune():
    cutoff = int(time.time()) - HISTORY_DAYS * 86400
    with closing(db()) as c:
        c.execute("DELETE FROM samples WHERE ts < ?", (cutoff,))
        c.execute("DELETE FROM events WHERE ts < ?", (cutoff,))
        c.commit()


# ---------------------------------------------------------------- proxmox


def pct(used, total):
    return round(100 * used / total, 1) if total else 0.0


def fetch_resources():
    r = requests.get(
        f"https://{PVE_HOST}:{PVE_PORT}/api2/json/cluster/resources",
        headers={"Authorization": f"PVEAPIToken={PVE_TOKEN_ID}={PVE_TOKEN_SECRET}"},
        verify=PVE_VERIFY_SSL,
        timeout=10,
    )
    r.raise_for_status()
    return r.json()["data"]


def build_snapshot(data):
    nodes, guests, storage = {}, [], []
    for r in data:
        t = r.get("type")
        if t == "node":
            nodes[r["node"]] = {
                "name": r["node"],
                "status": r.get("status", "unknown"),
                "cpu": round(r.get("cpu", 0) * 100, 1),
                "mem_pct": pct(r.get("mem", 0), r.get("maxmem", 0)),
                "mem_used": r.get("mem", 0),
                "mem_total": r.get("maxmem", 0),
                "disk_pct": pct(r.get("disk", 0), r.get("maxdisk", 0)),
                "uptime": r.get("uptime", 0),
                "running": 0,
                "total": 0,
            }
        elif t in ("qemu", "lxc") and not r.get("template"):
            guests.append({
                "vmid": r.get("vmid"),
                "name": r.get("name", f"{t}-{r.get('vmid')}"),
                "type": "VM" if t == "qemu" else "LXC",
                "node": r.get("node"),
                "status": r.get("status", "unknown"),
                "cpu": round(r.get("cpu", 0) * 100, 1),
                "mem_pct": pct(r.get("mem", 0), r.get("maxmem", 0)),
                "uptime": r.get("uptime", 0),
            })
        elif t == "storage":
            storage.append({
                "name": r.get("storage"),
                "node": r.get("node"),
                "kind": r.get("plugintype", ""),
                "status": r.get("status", "unknown"),
                "pct": pct(r.get("disk", 0), r.get("maxdisk", 0)),
                "used": r.get("disk", 0),
                "total": r.get("maxdisk", 0),
            })
    for g in guests:
        n = nodes.get(g["node"])
        if n:
            n["total"] += 1
            n["running"] += g["status"] == "running"
    guests.sort(key=lambda g: (g["status"] != "running", g["vmid"] or 0))
    return {
        "ok": True,
        "error": "",
        "ts": int(time.time()),
        "nodes": sorted(nodes.values(), key=lambda n: n["name"]),
        "guests": guests,
        "storage": sorted(storage, key=lambda s: (s["node"] or "", s["name"] or "")),
    }


# ---------------------------------------------------------------- alerts


def notify(level, text):
    if not (TG_TOKEN and TG_CHAT):
        return
    if level == "warn" and not TG_NOTIFY_WARN:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={"chat_id": TG_CHAT, "text": text},
            timeout=10,
        )
    except requests.RequestException as e:
        log.warning("Telegram gagal: %s", e)


class AlertEngine:
    def __init__(self):
        self.active = {}        # key -> {level, message, since}
        self.cpu_hits = {}      # node -> jumlah poll berturut-turut di atas batas
        self.was_running = set()

    def evaluate(self, snap):
        wanted = {}
        if not snap["ok"]:
            wanted["api"] = ("crit", f"API Proxmox tidak dapat dihubungi: {snap['error']}")
        else:
            for n in snap["nodes"]:
                name = n["name"]
                if n["status"] != "online":
                    wanted[f"node:{name}"] = ("crit", f"Node {name} offline")
                    self.cpu_hits[name] = 0
                    continue
                self.cpu_hits[name] = self.cpu_hits.get(name, 0) + 1 if n["cpu"] >= CPU_LIMIT else 0
                if self.cpu_hits[name] >= CPU_SUSTAINED_POLLS:
                    wanted[f"cpu:{name}"] = ("warn", f"CPU node {name} {n['cpu']:.0f}% (batas {CPU_LIMIT:.0f}%)")
                if n["mem_pct"] >= MEM_LIMIT:
                    wanted[f"mem:{name}"] = ("warn", f"RAM node {name} {n['mem_pct']:.0f}% (batas {MEM_LIMIT:.0f}%)")
                if n["disk_pct"] >= DISK_LIMIT:
                    wanted[f"rootdisk:{name}"] = ("crit", f"Disk root node {name} {n['disk_pct']:.0f}% (batas {DISK_LIMIT:.0f}%)")
            for s in snap["storage"]:
                if s["status"] == "available" and s["pct"] >= DISK_LIMIT:
                    wanted[f"storage:{s['name']}@{s['node']}"] = (
                        "crit", f"Storage {s['name']} di {s['node']} {s['pct']:.0f}% (batas {DISK_LIMIT:.0f}%)")
            for g in snap["guests"]:
                if g["status"] == "running":
                    self.was_running.add(g["vmid"])
                elif g["vmid"] in self.was_running:
                    wanted[f"guest:{g['vmid']}"] = ("warn", f"{g['type']} {g['name']} ({g['vmid']}) berhenti")

        now = int(time.time())
        for key, (level, msg) in wanted.items():
            if key not in self.active:
                self.active[key] = {"level": level, "message": msg, "since": now}
                log_event(level, msg)
                notify(level, f"{'🔴' if level == 'crit' else '🟠'} {msg}")
        for key in list(self.active):
            if key not in wanted:
                old = self.active.pop(key)
                log_event("ok", f"Pulih: {old['message']}")
                notify(old["level"], f"✅ Pulih: {old['message']}")
        return sorted(self.active.values(), key=lambda a: (a["level"] != "crit", a["since"]))


# ---------------------------------------------------------------- poller

engine = AlertEngine()
state = {"snapshot": {"ok": False, "error": "Menunggu data pertama...", "ts": 0,
                      "nodes": [], "guests": [], "storage": []},
         "alerts": []}
_started = False
_start_lock = threading.Lock()


def poll_loop():
    last_prune = 0
    while True:
        try:
            snap = build_snapshot(fetch_resources())
            save_samples(snap["nodes"])
        except Exception as e:  # noqa: BLE001 - poller tidak boleh mati
            log.warning("Polling gagal: %s", e)
            snap = dict(state["snapshot"])
            snap["ok"] = False
            snap["error"] = str(e)[:140]
        state["alerts"] = engine.evaluate(snap)
        state["snapshot"] = snap
        if time.time() - last_prune > 3600:
            prune()
            last_prune = time.time()
        time.sleep(POLL_SECONDS)


def start_background():
    global _started
    with _start_lock:
        if _started:
            return
        _started = True
        init_db()
        threading.Thread(target=poll_loop, daemon=True, name="poller").start()


# ---------------------------------------------------------------- routes


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/api/overview")
def overview():
    return jsonify({
        **state["snapshot"],
        "alerts": state["alerts"],
        "config": {"cpu_limit": CPU_LIMIT, "mem_limit": MEM_LIMIT,
                   "disk_limit": DISK_LIMIT, "poll_seconds": POLL_SECONDS,
                   "telegram": bool(TG_TOKEN and TG_CHAT)},
    })


@app.get("/api/history/<node>")
def history(node):
    minutes = max(5, min(request.args.get("minutes", 60, type=int), HISTORY_DAYS * 1440))
    since = int(time.time()) - minutes * 60
    with closing(db()) as c:
        rows = c.execute(
            "SELECT ts, cpu, mem FROM samples WHERE node=? AND ts>? ORDER BY ts", (node, since)
        ).fetchall()
    return jsonify([{"t": r[0], "cpu": r[1], "mem": r[2]} for r in rows])


@app.get("/api/events")
def events():
    with closing(db()) as c:
        rows = c.execute("SELECT ts, level, text FROM events ORDER BY ts DESC LIMIT 30").fetchall()
    return jsonify([{"t": r[0], "level": r[1], "text": r[2]} for r in rows])


@app.get("/healthz")
def healthz():
    return jsonify({"status": "ok", "last_poll": state["snapshot"].get("ts", 0)})


if not env("DCMON_NO_POLL"):
    start_background()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(env("PORT", "8080")))
