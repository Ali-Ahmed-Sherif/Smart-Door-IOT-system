"""
Shared settings and MongoDB connection, used by server.py and dashboard.py.
"""
import os
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from pymongo import MongoClient

load_dotenv()

API_KEY = os.getenv("API_KEY", "change-me")
MONGO_URI = os.getenv("MONGO_URI", "mongodb://localhost:27017")
MONGO_DB = os.getenv("MONGO_DB", "smarthome")
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
LOCAL_TZ = ZoneInfo(os.getenv("TIMEZONE", "Africa/Cairo"))

DASHBOARD_USER = os.getenv("DASHBOARD_USER", "admin")
DASHBOARD_PASSWORD = os.getenv("DASHBOARD_PASSWORD", "")   # empty = no login (not recommended)

ONLINE_TIMEOUT_S = 90    # dashboard shows "online" if the ESP32 was heard from within this time

# Web control (polling): the ESP32 calls POST /sync every ~2 s and picks up a pending command.
COMMAND_EXPIRY_S = 30    # a command not picked up within 30 s is dropped (no surprise unlock later)
CONTROL_ONLINE_S = 10    # buttons are enabled only if the ESP32 synced within the last 10 s

client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=3000)
db = client[MONGO_DB]
events = db["events"]     # one document per event
device = db["device"]     # one document: the ESP32's latest heartbeat


def utc(t: datetime) -> datetime:
    """MongoDB returns naive UTC datetimes; make them timezone-aware."""
    return t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t


def local(t: datetime) -> datetime:
    return utc(t).astimezone(LOCAL_TZ)
