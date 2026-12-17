"""
Dashboard routes: the web page and the JSON data it reads.
All routes here are protected by the dashboard login (DASHBOARD_USER / DASHBOARD_PASSWORD).
"""
import secrets
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
import uuid

from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel
from pymongo import DESCENDING

from db import (COMMAND_EXPIRY_S, CONTROL_ONLINE_S, DASHBOARD_PASSWORD, DASHBOARD_USER, LOCAL_TZ,
                ONLINE_TIMEOUT_S, device, events, local, utc)

security = HTTPBasic(auto_error=False)


def require_login(creds: Optional[HTTPBasicCredentials] = Depends(security)):
    if not DASHBOARD_PASSWORD:      # no password set in .env -> open dashboard
        return
    ok = creds is not None \
        and secrets.compare_digest(creds.username, DASHBOARD_USER) \
        and secrets.compare_digest(creds.password, DASHBOARD_PASSWORD)
    if not ok:
        raise HTTPException(status_code=401, detail="Login required",
                            headers={"WWW-Authenticate": 'Basic realm="Smart Door"'})


router = APIRouter(dependencies=[Depends(require_login)])


def event_out(e: dict) -> dict:
    t = local(e["time"])
    return {
        "type": e["type"],
        "time": t.isoformat(),
        "uid": e.get("uid"),
        "system": e.get("system"),
        "door": e.get("door"),
        "distance_cm": e.get("distance_cm"),
        "source": e.get("source"),
    }


@router.get("/", include_in_schema=False)
def page():
    return FileResponse("static/dashboard.html")


@router.get("/api/status")
def status():
    now = datetime.now(timezone.utc)
    hb = device.find_one({"_id": "esp32"})
    last_ev = events.find_one(sort=[("time", DESCENDING)])

    if hb and hb.get("last_seen"):
        age = (now - utc(hb["last_seen"])).total_seconds()
        system, door = hb.get("system"), hb.get("door")
        # An event newer than the last heartbeat is fresher info (e.g. unlocked from the web a second ago)
        sys_ev = events.find_one({"type": {"$in": ["system_on", "system_off"]}}, sort=[("time", DESCENDING)])
        if sys_ev and utc(sys_ev["time"]) > utc(hb["last_seen"]):
            system = "ON" if sys_ev["type"] == "system_on" else "OFF"
        door_ev = events.find_one({"type": {"$in": ["door_open", "door_close"]}}, sort=[("time", DESCENDING)])
        if door_ev and utc(door_ev["time"]) > utc(hb["last_seen"]):
            door = "OPEN" if door_ev["type"] == "door_open" else "CLOSED"
        dev = {
            "online": age < ONLINE_TIMEOUT_S,
            "last_seen": local(hb["last_seen"]).isoformat(),
            "seconds_ago": int(age),
            "system": system,
            "door": door,
            "rssi": hb.get("rssi"),
            "uptime_s": hb.get("uptime_s"),
        }
    else:
        dev = {"online": False, "last_seen": None, "seconds_ago": None,
               "system": None, "door": None, "rssi": None, "uptime_s": None}

    dev["control_online"] = control_online(hb, now)          # ESP32 is polling for commands right now
    pending = (hb or {}).get("pending_command")
    dev["command_pending"] = bool(pending and (now - utc(pending["created"])).total_seconds() <= COMMAND_EXPIRY_S)
    return {"device": dev, "last_event": event_out(last_ev) if last_ev else None,
            "server_time": local(now).isoformat()}


def control_online(hb, now) -> bool:
    """True if the ESP32 called /sync recently (only the v3 sketch does; v2 can't take commands)."""
    return bool(hb and hb.get("last_sync") and (now - utc(hb["last_sync"])).total_seconds() < CONTROL_ONLINE_S)


class SystemCommand(BaseModel):
    state: Literal["on", "off"]


@router.post("/api/system")
def set_system(cmd: SystemCommand):
    """
    Dashboard button: put a system ON/OFF command in the ESP32's "mailbox" (a field in the
    device document). The ESP32 picks it up on its next /sync, within ~2 s.
    A newer click replaces an older one that hasn't been picked up yet.
    """
    now = datetime.now(timezone.utc)
    if not control_online(device.find_one({"_id": "esp32"}), now):
        raise HTTPException(status_code=409, detail="ESP32 is offline, command not sent")
    cmd_id = uuid.uuid4().hex[:12]
    device.update_one(
        {"_id": "esp32"},
        {"$set": {"pending_command": {"id": cmd_id, "command": "system_on" if cmd.state == "on" else "system_off",
                                      "source": "web", "created": now}}},
    )
    return {"ok": True, "command_id": cmd_id,
            "message": f"Queued. The ESP32 picks it up within 2 seconds."}


@router.get("/api/stats")
def stats(days: int = Query(7, ge=1, le=90)):
    now_local = datetime.now(LOCAL_TZ)
    today_start = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    first_day = today_start - timedelta(days=days - 1)
    since = first_day.astimezone(timezone.utc)

    docs = list(events.find({"time": {"$gte": since}}, {"_id": 0, "type": 1, "time": 1, "uid": 1}))

    per_day = Counter()
    per_hour = Counter()
    today = Counter()
    for d in docs:
        t = local(d["time"])
        if d["type"] == "door_open":
            per_day[t.date().isoformat()] += 1
            per_hour[t.hour] += 1
        if t >= today_start:
            today[d["type"]] += 1

    day_list = [(first_day + timedelta(days=i)).date() for i in range(days)]
    denied = sorted((d for d in docs if d["type"] == "tag_denied"), key=lambda d: d["time"], reverse=True)

    return {
        "days": days,
        "openings_per_day": [{"date": d.isoformat(), "label": d.strftime("%a %d"), "count": per_day[d.isoformat()]}
                             for d in day_list],
        "openings_per_hour": [{"hour": h, "count": per_hour[h]} for h in range(24)],
        "today": {
            "door_open": today["door_open"],
            "tag_denied": today["tag_denied"],
            "toggles": today["system_on"] + today["system_off"],
            "total": sum(today.values()),
        },
        "denied_recent": [{"time": local(d["time"]).isoformat(), "uid": d.get("uid")} for d in denied[:10]],
    }


@router.get("/api/events")
def recent_events(type: Optional[str] = None, limit: int = Query(50, ge=1, le=500)):
    query = {"type": type} if type else {}
    docs = events.find(query).sort("time", DESCENDING).limit(limit)
    return [event_out(e) for e in docs]
