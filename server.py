"""
Smart home backend: receives events + heartbeats from the ESP32 and stores them in MongoDB.
The dashboard lives in dashboard.py and static/dashboard.html.

Run:  uvicorn server:app --host 0.0.0.0 --port 8000
Dashboard: http://<laptop-ip>:8000/
API docs:  http://localhost:8000/docs
"""
from datetime import datetime, timezone
from typing import Literal, Optional

import httpx
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Query
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from pymongo import DESCENDING

import dashboard
from db import (API_KEY, COMMAND_EXPIRY_S, DASHBOARD_PASSWORD, MONGO_DB, TELEGRAM_CHAT_ID, TELEGRAM_TOKEN,
                client, device, events, utc)

# Event types the ESP32 is allowed to send
EventType = Literal[
    "boot", "system_on", "system_off",
    "door_open", "door_close",
    "tag_denied", "wifi_reconnect",
]

# Which events also send you a Telegram alert
ALERT_MESSAGES = {
    "tag_denied": "⚠️ Unknown tag tried to unlock the door! UID: {uid}",
    "system_on":  "🔓 System turned ON{by} (sensor active)",
    "system_off": "🔒 System turned OFF{by} (locked)",
    "boot":       "🔌 ESP32 restarted",
}
SOURCE_TEXT = {"web": " from the dashboard", "tag": " with the RFID tag"}

app = FastAPI(title="Smart Home Backend")
app.include_router(dashboard.router)
app.mount("/static", StaticFiles(directory="static"), name="static")


class EventIn(BaseModel):
    type: EventType
    system: Optional[Literal["ON", "OFF"]] = None
    door: Optional[Literal["OPEN", "CLOSED"]] = None
    uid: Optional[str] = None
    distance_cm: Optional[float] = None
    source: Optional[Literal["tag", "web", "sensor"]] = None   # who caused the event


class HeartbeatIn(BaseModel):
    system: Literal["ON", "OFF"]
    door: Literal["OPEN", "CLOSED"]
    rssi: Optional[int] = None        # Wi-Fi signal strength in dBm
    uptime_s: Optional[int] = None    # seconds since the ESP32 booted


def check_key(x_api_key: Optional[str]):
    if x_api_key != API_KEY:
        raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key")


def send_telegram(text: str):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        httpx.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": text},
            timeout=5,
        )
    except Exception as e:  # alerts must never break event saving
        print("[telegram] failed:", e)


@app.on_event("startup")
def startup():
    try:
        client.admin.command("ping")
        events.create_index([("time", DESCENDING)])
        events.create_index([("type", 1), ("time", DESCENDING)])
        print(f"[mongo] connected to {MONGO_DB}")
    except Exception as e:
        print("[mongo] NOT reachable:", e)
    if not DASHBOARD_PASSWORD:
        print("[dashboard] WARNING: DASHBOARD_PASSWORD is empty, dashboard has no login")


@app.get("/health")
def health():
    try:
        client.admin.command("ping")
        mongo = "ok"
    except Exception:
        mongo = "down"
    return {"server": "ok", "mongo": mongo}


@app.post("/events")
def add_event(ev: EventIn, background: BackgroundTasks, x_api_key: Optional[str] = Header(None)):
    check_key(x_api_key)
    doc = ev.model_dump(exclude_none=True)
    doc["time"] = datetime.now(timezone.utc)   # ESP32 has no real clock, server adds the time
    result = events.insert_one(doc)
    print("[event]", {k: v for k, v in doc.items() if k != "_id"})

    # Send the Telegram alert AFTER replying, so the ESP32 isn't kept waiting
    if ev.type in ALERT_MESSAGES:
        text = ALERT_MESSAGES[ev.type].format(uid=ev.uid or "unknown", by=SOURCE_TEXT.get(ev.source, ""))
        background.add_task(send_telegram, text)

    return {"ok": True, "id": str(result.inserted_id)}


@app.post("/heartbeat")
def heartbeat(hb: HeartbeatIn, x_api_key: Optional[str] = Header(None)):
    """Live state from older sketches (v2) every ~15 s. v3 uses /sync instead."""
    check_key(x_api_key)
    device.update_one(
        {"_id": "esp32"},
        {"$set": {**hb.model_dump(), "last_seen": datetime.now(timezone.utc)}},
        upsert=True,
    )
    return {"ok": True}


@app.post("/sync")
def sync(hb: HeartbeatIn, x_api_key: Optional[str] = Header(None)):
    """
    Called by the ESP32 every ~2 s: it reports its live state, and the reply carries
    any command waiting for it (set by the dashboard). This replaces the 15 s heartbeat.

    The command is taken out of the "mailbox" in the same atomic step, so it is
    delivered exactly once. Commands older than COMMAND_EXPIRY_S are dropped.
    """
    check_key(x_api_key)
    now = datetime.now(timezone.utc)
    before = device.find_one_and_update(          # returns the document as it was BEFORE this update
        {"_id": "esp32"},
        {"$set": {**hb.model_dump(), "last_seen": now, "last_sync": now},
         "$unset": {"pending_command": ""}},
        upsert=True,
    )
    cmd = (before or {}).get("pending_command")
    if not cmd:
        return {"command": None}
    age = (now - utc(cmd["created"])).total_seconds()
    if age > COMMAND_EXPIRY_S:
        print(f"[sync] dropped expired command {cmd['command']} ({age:.0f} s old)")
        return {"command": None}
    print(f"[sync] delivered {cmd['command']} (id {cmd['id']})")
    return {"command": cmd["command"], "id": cmd["id"]}


@app.get("/events")
def list_events(
    x_api_key: Optional[str] = Header(None),
    type: Optional[str] = None,
    limit: int = Query(20, ge=1, le=500),
):
    check_key(x_api_key)
    query = {"type": type} if type else {}
    docs = events.find(query, {"_id": 0}).sort("time", DESCENDING).limit(limit)
    return [{**d, "time": d["time"].isoformat()} for d in docs]
