# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

IoT smart-door project. An ESP32 (RFID tag, ultrasonic sensor, servo "door" and I2C LCD) reports events over HTTP to a FastAPI backend. The backend stores them in MongoDB and serves a web dashboard. A separate Telegram bot answers commands and free-text questions, using a Groq LLM with read-only tool calling.

## Commands

There is no test suite, linter or build step.

```bash
# Full stack (MongoDB + server + bot)
docker compose up -d --build
docker compose logs -f
docker compose down            # data persists in the mongo-data volume

# Local, without Docker (needs a MongoDB at MONGO_URI)
pip install -r requirements.txt
uvicorn server:app --host 0.0.0.0 --port 8000   # dashboard at /, API docs at /docs, /health
python bot.py

# Send a test event the way the ESP32 does
curl -X POST http://localhost:8000/events -H "X-API-Key: $API_KEY" -H "Content-Type: application/json" -d '{"type":"door_open","system":"ON","door":"OPEN","distance_cm":7.5}'
```

Configuration comes from `.env` (copy `.env.example`). `env.example` and `dockerignore` (without the dot) are stale duplicates. Use `.env.example` and `.dockerignore`.

## Architecture

**Data flow:** ESP32 → `POST /events` (one document per event) and `POST /heartbeat` (every ~15 s; upserts a single doc `_id: "esp32"` in the `device` collection) → MongoDB `smarthome` db. Both endpoints require the `X-API-Key` header, which must match `API_KEY`. The server stamps `time` in UTC because the ESP32 has no real clock.

**Python modules:**
- `db.py`: shared env settings, Mongo client, the `events`/`device` collections, and the `utc()`/`local()` helpers. Mongo returns naive UTC datetimes, so always pass them through `utc()`/`local()`. Display and "today" boundaries use `TIMEZONE` (Africa/Cairo by default).
- `server.py`: FastAPI app, ESP32 ingest endpoints, the API-key-protected `GET /events`, and Telegram push alerts (`ALERT_MESSAGES`, sent as a BackgroundTask after the response so the ESP32 never waits).
- `dashboard.py`: an `APIRouter` mounted by `server.py`. It serves `/`, `/api/status`, `/api/stats` and `/api/events` behind HTTP Basic auth (`DASHBOARD_USER`/`DASHBOARD_PASSWORD`; an empty password disables login). The frontend is the single file `static/dashboard.html`, which polls these endpoints.
- `bot.py`: python-telegram-bot polling app that runs as its own process/container. It responds only to `TELEGRAM_CHAT_ID`. Commands query Mongo directly; non-command text goes to `assistant.ask()` in a thread, with per-chat in-memory history (6 turns). Note: it builds its own Mongo client and `local()` instead of importing `db.py`, but it imports `assistant`, which imports `db`.
- `assistant.py`: Groq agent loop (max 5 tool rounds) over read-only tools (`get_events`, `count_events`, `last_event`, `summarize_period`, `get_current_status`). The model fallback chain comes from `GROQ_MODELS` (or `GROQ_MODEL`), and the last working model is tried first. The tools take local-time `since`/`until` strings and convert them to UTC. The system prompt limits the bot to door questions and forbids door control.

**Event types** are defined in several places that must stay in sync: `EventType` in `server.py`, `EVENT_TYPES`/`EVENT_MEANING` in `assistant.py`, the `queueEvent(...)` calls in the sketch, and the labels in `static/dashboard.html`. Current types: `boot`, `system_on`, `system_off`, `door_open`, `door_close`, `tag_denied`, `wifi_reconnect`.

**"Online" status:** the device counts as online if its last heartbeat is newer than `ONLINE_TIMEOUT_S` (90 s, in `db.py`).

## ESP32 firmware

- `esp32/smart_door_v2/smart_door_v2.ino` is the current sketch, with heartbeat, LCD and Wi-Fi reconnect events. `esp32/smart_door/smart_door.ino/smart_door.ino.ino` is the older version.
- It is built with the Arduino IDE (ESP32 core). Libraries: MFRC522v2, ESP32Servo, LiquidCrystal_I2C.
- Dual-core design: door logic runs in `loop()` on core 1 and must never block. All HTTP runs in `netTask`, pinned to core 0, which reads a FreeRTOS queue of 20 events (when the queue is full, the oldest event is dropped). New events must go through `queueEvent()`, never a direct HTTP call.
- `WIFI_SSID`, `WIFI_PASS`, `SERVER_BASE` (the laptop's LAN IP, port 8000) and `API_KEY` are hard-coded at the top of the sketch. `API_KEY` must match `.env`. Pin assignments and the tag allow-list (`ACCEPT_ANY_TAG`, `ALLOWED_UIDS`) are also defined there.
