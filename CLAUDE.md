# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

IoT smart-door project. An ESP32 (RFID tag, ultrasonic sensor, servo "door" and I2C LCD) reports events over HTTP to a FastAPI backend and picks up system ON/OFF commands from the dashboard by polling (`POST /sync` every ~2 s). The backend stores them in MongoDB and serves a web dashboard. A separate Telegram bot answers commands and free-text questions, using a Groq LLM with read-only tool calling.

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

Configuration comes from `.env` (copy `.env.example`). The project report (PDF) is built from `report/report.html` with headless Chrome: `chrome --headless --no-pdf-header-footer --print-to-pdf=report/Smart_Door_Report.pdf report/report.html`. It must stay at 10 pages. `README.md` reuses the images in `report/img/`.

## Architecture

**Data flow (ESP32 → server, HTTP):** ESP32 → `POST /events` (one document per event) and `POST /heartbeat` (every ~15 s; upserts a single doc `_id: "esp32"` in the `device` collection) → MongoDB `smarthome` db. Both endpoints require the `X-API-Key` header, which must match `API_KEY`. The server stamps `time` in UTC because the ESP32 has no real clock.

**Control flow (dashboard → ESP32, polling):** a dashboard button calls `POST /api/system` (`{"state":"on"|"off"}`), which writes `pending_command` `{id, command: system_on|system_off, source: "web", created}` into the `device` document (the "mailbox"; a newer click replaces an unpicked one). The ESP32 calls `POST /sync` every ~2 s with its live state. A single atomic `find_one_and_update` stores the state and `$unset`s `pending_command`, so the command is delivered exactly once. Commands older than `COMMAND_EXPIRY_S` (30 s) are dropped, so a click made while the ESP32 was offline can't unlock the door later. The ESP32 applies a command exactly like a tag scan and reports a normal event with `"source":"web"`. `/api/system` returns 409 unless the ESP32 synced within `CONTROL_ONLINE_S` (10 s). The dashboard can only switch the system ON/OFF. The door still opens only via the ultrasonic sensor.

**Python modules:**
- `db.py`: shared env settings, Mongo client, the `events`/`device` collections, and the `utc()`/`local()` helpers. Mongo returns naive UTC datetimes, so always pass them through `utc()`/`local()`. Display and "today" boundaries use `TIMEZONE` (Africa/Cairo by default).
- `server.py`: FastAPI app, ESP32 endpoints (`/events`, `/sync`, and the legacy `/heartbeat` for the v2 sketch), the API-key-protected `GET /events`, and Telegram push alerts (`ALERT_MESSAGES`, sent as a BackgroundTask after the response so the ESP32 never waits).
- `dashboard.py`: an `APIRouter` mounted by `server.py`. It serves `/`, `/api/status`, `/api/stats`, `/api/events` and `POST /api/system` behind HTTP Basic auth (`DASHBOARD_USER`/`DASHBOARD_PASSWORD`; an empty password disables login). The frontend is the single file `static/dashboard.html`, which polls these endpoints.
- `bot.py`: python-telegram-bot polling app that runs as its own process/container. It responds only to `TELEGRAM_CHAT_ID`. Commands query Mongo directly; non-command text goes to `assistant.ask()` in a thread, with per-chat in-memory history (6 turns). Note: it builds its own Mongo client and `local()` instead of importing `db.py`, but it imports `assistant`, which imports `db`.
- `assistant.py`: Groq agent loop (max 5 tool rounds) over read-only tools (`get_events`, `count_events`, `last_event`, `summarize_period`, `get_current_status`). The model fallback chain comes from `GROQ_MODELS` (or `GROQ_MODEL`), and the last working model is tried first. The tools take local-time `since`/`until` strings and convert them to UTC. The system prompt limits the bot to door questions and forbids door control.

**Event types** are defined in several places that must stay in sync: `EventType` in `server.py`, `EVENT_TYPES`/`EVENT_MEANING` in `assistant.py`, the `queueEvent(...)` calls in the sketch, and the labels in `static/dashboard.html`. Current types: `boot`, `system_on`, `system_off`, `door_open`, `door_close`, `tag_denied`, `wifi_reconnect`. Events may carry `source`: `tag`, `web` or `sensor`.

**"Online" status:** the dashboard shows online if the last heartbeat is newer than `ONLINE_TIMEOUT_S` (90 s, in `db.py`). Control buttons depend on a recent `/sync` (`device.last_sync`).

## ESP32 firmware

- `esp32/smart_door_v3/smart_door_v3.ino` is the current sketch: `/sync` every 2 s (live state + commands), LCD and Wi-Fi reconnect events. `esp32/smart_door_v3_hotspot/` is an identical copy whose `secrets.h` holds phone-hotspot Wi-Fi settings. Keep code changes in sync between the two. The older v1/v2 sketches were removed. The server's `/heartbeat` endpoint only exists for them.
- It is built with the Arduino IDE (ESP32 core). Libraries: RFID_MFRC522v2, ESP32Servo, LiquidCrystal I2C.
- `/sync` runs in `netTask` (core 0), which only pushes a received command to `cmdQueue`. `loop()` (core 1) drains it via `handleCommands()` → `setSystemState()`, the same path as a tag scan.
- Dual-core design: door logic runs in `loop()` on core 1 and must never block. All HTTP runs in `netTask`, pinned to core 0, which reads a FreeRTOS queue of 20 events (when the queue is full, the oldest event is dropped). New events must go through `queueEvent()`, never a direct HTTP call.
- `WIFI_SSID`, `WIFI_PASS`, `SERVER_BASE` (the laptop's LAN IP, port 8000) and `API_KEY` live in `secrets.h` next to the sketch. It is gitignored, and `secrets.example.h` is the template. `API_KEY` must match `.env`. Pin assignments and the tag allow-list (`ACCEPT_ANY_TAG`, `ALLOWED_UIDS`) are also defined there.
