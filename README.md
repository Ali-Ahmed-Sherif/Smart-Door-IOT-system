# Smart Door Access Control System

An ESP32 IoT door with **RFID authorization**, **contactless opening**, a **live web dashboard** with remote lock/unlock,
**Telegram alerts** and an **AI assistant** that answers questions about the door's history.

![ESP32](https://img.shields.io/badge/ESP32-Arduino-00979D?logo=arduino&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-Python%203.12-009688?logo=fastapi&logoColor=white)
![MongoDB](https://img.shields.io/badge/MongoDB-8-47A248?logo=mongodb&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)
![Telegram](https://img.shields.io/badge/Telegram-Bot-26A5E4?logo=telegram&logoColor=white)
![Groq](https://img.shields.io/badge/Groq-LLM%20tool%20calling-F55036)

> Final project for **Internet of Things (IoT)**, Semester 7, Alexandria National University.
> The full written report is in [`report/Smart_Door_Report.pdf`](report/Smart_Door_Report.pdf).

<p align="center">
  <img src="report/img/hardware.jpeg" width="48%" alt="Smart door prototype">
  <img src="report/img/dashboard.png" width="50%" alt="Web dashboard">
</p>

---

## Contents

- [Features](#features)
- [System architecture](#system-architecture)
- [Hardware](#hardware)
- [How it works](#how-it-works)
- [Screenshots](#screenshots)
- [Getting started](#getting-started)
- [Configuration](#configuration)
- [API reference](#api-reference)
- [Project structure](#project-structure)
- [Troubleshooting](#troubleshooting)
- [Budget](#budget)
- [Challenges and solutions](#challenges-and-solutions)
- [Team](#team)

---

## Features

| | |
|---|---|
| 🔑 **RFID authorization** | Only registered tag UIDs can arm or disarm the system. Unknown tags are refused, logged and reported. |
| ✋ **Contactless opening** | While the system is armed, the door opens as soon as a hand comes within 10 cm, and closes 2 s after it leaves. |
| 📟 **LCD status** | Shows system ON/OFF, door state, measured distance, short messages ("Welcome!", "Access denied") and a Wi-Fi indicator. |
| 📊 **Live dashboard** | Online status, Wi-Fi signal, uptime, today's counters, openings per day and per hour, full event log. |
| 🔒 **Remote lock / unlock** | Password-protected dashboard buttons, delivered to the ESP32 within about 2 s. |
| 🔔 **Telegram alerts** | Push notifications for unknown tags, system ON/OFF (with the source: tag or dashboard) and ESP32 restarts. |
| 🤖 **AI assistant** | Ask the Telegram bot in plain language ("How many times did the door open today?"). It answers from the database through read-only tools. |
| 📶 **Offline tolerance** | The door keeps working without Wi-Fi. Up to 20 events are queued on the ESP32 and sent when the connection returns. |
| 🐳 **One-command backend** | MongoDB, the API server and the bot run with `docker compose up`. |

---

## System architecture

![System architecture](report/img/architecture.svg)

The system has three parts:

1. **Device:** the ESP32 at the door runs the `smart_door_v3` firmware.
2. **Backend:** three Docker containers on a laptop on the same network:
   - `server`: FastAPI and Uvicorn. Receives ESP32 data, serves the dashboard, sends Telegram alerts.
   - `bot`: the Telegram bot and the AI assistant.
   - `mongo`: MongoDB 8, with data kept in the `mongo-data` volume.
3. **User interfaces:** a web browser (dashboard) and Telegram (alerts and chat).

The ESP32 never talks to the database directly. Everything passes through the FastAPI server, which validates the data
(Pydantic) and checks the API key.

---

## Hardware

### Components

| Component | Role | Supply | ESP32 pins |
|---|---|---|---|
| **ESP32 DevKit** (30-pin, CP2102, USB-C) | Main controller, Wi-Fi | 5 V USB (3.3 V logic) | — |
| **RFID RC522** module + tag | Reads the tag UID to lock or unlock | **3.3 V** | SPI: SS 5, SCK 18, MOSI 23, MISO 19, RST 4 |
| **HC-SR04** ultrasonic sensor | Detects a hand within 10 cm | 5 V | TRIG 26, ECHO 34 (through a 1 kΩ / 2 kΩ divider) |
| **SG90** servo | Moves the door: 0° closed, 90° open | 5 V **external adapter** | PWM on GPIO 13 |
| **16×2 LCD** + I2C backpack | Status display | 5 V | I2C: SDA 21, SCL 22 |
| **5 V adapter** | Servo power supply | — | Ground shared with the ESP32 |
| Breadboard + jumper wires | Connections and power rails | — | — |

### Wiring

![Wiring schematic](report/img/wiring.svg)

- **RC522** runs on **3.3 V only**.
- **HC-SR04 ECHO** outputs 5 V, but ESP32 inputs accept at most 3.3 V. The divider brings it to 5 V × 2/3 ≈ **3.3 V**.
- **The servo has its own 5 V adapter**, because its current peaks are too high for the ESP32 board. The adapter's GND **must** be
  connected to the ESP32 GND (common ground) so the PWM signal has a reference.
- The LCD's I2C address (0x27 or 0x3F) is detected automatically at boot.

---

## How it works

### Door logic

1. At boot the system is **OFF (locked)** and the LCD shows `Scan tag...`.
2. Scanning a **registered tag** toggles the system ON or OFF. Repeat scans within 2 s are ignored.
3. While **ON**, the ultrasonic sensor is read continuously:
   - something closer than **10 cm** → the servo turns to **90°** (door open) immediately;
   - nothing detected for **2 s** → the servo turns back to **0°** (door closed).
4. An **unknown tag** shows `Access denied`. A `tag_denied` event is sent with the card's UID, and a Telegram alert follows.

### Firmware: two cores

![ESP32 firmware structure](report/img/esp32_cores.png)

- **Core 1, `loop()`:** RFID, ultrasonic sensor, servo and LCD. All timing uses `millis()` instead of `delay()`, so the
  loop never pauses and never waits for the network.
- **Core 0, `netTask`:** Wi-Fi (reconnects every 5 s) and all HTTP requests.
- **`eventQueue`** (20 slots) carries events from core 1 to core 0. A failed send stays in the queue and is retried every 2 s.
  When the queue is full, the oldest event is dropped.
- **`cmdQueue`** carries dashboard commands from core 0 to core 1, where they go through the same `setSystemState()`
  function as a tag scan.

### ESP32 ↔ server

![ESP32 to server communication](report/img/esp32_server_sequence.png)

| Request | When | Sends | Purpose |
|---|---|---|---|
| `POST /events` | Once per event | `type`, `system`, `door`, `uid`, `distance_cm`, `source` | Stores the event in MongoDB. The **server adds the timestamp**, because the ESP32 has no real-time clock. |
| `POST /sync` | Every 2 s | `system`, `door`, `rssi`, `uptime_s` | Updates the live state. The **reply carries any pending command**. |

Both require the `X-API-Key` header. Example event:

```json
{"type": "system_on", "system": "ON", "door": "CLOSED", "uid": "2A 7F 28 03", "source": "tag"}
```

### Remote lock / unlock (the "mailbox")

The server cannot open a connection to the ESP32, so commands wait for the ESP32 to collect them:

1. A dashboard click calls `POST /api/system {"state": "on"}`. The server stores `pending_command` in the `device`
   document. It answers **409** if the ESP32 hasn't synced in the last 10 s.
2. On its next `/sync`, the server reads **and** clears the command in one atomic `find_one_and_update`, so each
   command is delivered **exactly once**.
3. Commands older than **30 s** are dropped. A click made while the ESP32 was offline can never unlock the door hours later.
4. The ESP32 applies the command and reports a normal `system_on` / `system_off` event with `"source": "web"`.

### Dashboard

![Dashboard polling](report/img/dashboard_sequence.png)

The dashboard is a single HTML file with plain JavaScript and SVG charts, with no framework. It polls
`/api/status` every **3 s**, and `/api/stats` and `/api/events` every **15 s**. All routes require the dashboard login (HTTP Basic).

### Telegram bot and AI assistant

**Commands** (fixed MongoDB queries, no AI):

| Command | Reply |
|---|---|
| `/status` | Current system and door state |
| `/last` | Last 10 events |
| `/today` | Count of each event type today |
| `/denied` | Unknown tag attempts in the last 7 days |
| `/reset` | Clears the assistant's chat memory |

**Any other message** goes to the AI assistant ([`assistant.py`](assistant.py)). The language model (on Groq) cannot see the database.
It picks one of five **read-only tools**, the bot runs that tool against MongoDB, and the result goes back to the model.
This repeats until it can answer, for at most 5 rounds.

| Tool | Reads | Example question |
|---|---|---|
| `last_event` | Newest event, optionally of one type | "When was the door last opened?" |
| `count_events` | Number of events of a type in a time range | "How many times did it open today?" |
| `get_events` | List of events (newest first) | "What happened after 8 pm?" |
| `summarize_period` | Count of every event type in a range | "What happened yesterday?" |
| `get_current_status` | Live `device` document | "Is the system locked right now?" |

Safety measures:
- No tool can control the door.
- The system prompt limits the bot to door questions and forbids inventing data.
- The bot answers **only** the owner's chat ID.
- If a Groq model fails, the next one in the chain is used automatically (`gpt-oss-120b → llama-3.3-70b → gpt-oss-20b → llama-3.1-8b`).

To watch the model's tool decisions live: `docker compose logs -f bot`.

### Event types

| Type | Meaning | Telegram alert |
|---|---|:-:|
| `boot` | ESP32 restarted | ✅ |
| `system_on` | System unlocked (tag or dashboard) | ✅ |
| `system_off` | System locked (tag or dashboard) | ✅ |
| `tag_denied` | Unknown tag scanned | ✅ |
| `door_open` | Door opened (includes `distance_cm`) | |
| `door_close` | Door closed | |
| `wifi_reconnect` | ESP32 reconnected to Wi-Fi | |

---

## Screenshots

**Web dashboard:** live status, remote control, today's counters and charts

![Dashboard](report/img/dashboard.png)

**Telegram:** push alerts and AI answers

<img src="report/img/telegram.png" width="520" alt="Telegram bot">

**MongoDB Compass:** stored events (each document stores only the fields it has)

![MongoDB Compass](report/img/compass.png)

**Serial Monitor:** registered tag accepted

![Serial monitor](report/img/serial_rfid.png)

---

## Getting started

### Prerequisites

- [Docker Desktop](https://www.docker.com/products/docker-desktop/)
- [Arduino IDE](https://www.arduino.cc/en/software) with the **esp32** board package (Espressif)
- A Telegram bot token from [@BotFather](https://t.me/BotFather) and your numeric chat ID
- A [Groq API key](https://console.groq.com/keys)
- A **2.4 GHz** Wi-Fi network shared by the laptop and the ESP32

### 1. Backend

```bash
git clone https://github.com/Ali-Ahmed-Sherif/Smart-Door-IOT-system.git
cd Smart-Door-IOT-system
cp .env.example .env          # then fill in your values (see Configuration)
docker compose up -d --build
```

Check it with `http://localhost:8000/health`, which should return `{"server":"ok","mongo":"ok"}`.

### 2. Firmware

1. Open `esp32/smart_door_v3/smart_door_v3.ino` in the Arduino IDE.
2. Install the libraries **RFID_MFRC522v2**, **ESP32Servo** and **LiquidCrystal I2C** (Library Manager).
3. Copy `secrets.example.h` to `secrets.h` in the same folder and fill in:
   ```cpp
   const char* WIFI_SSID   = "YourWiFiName";
   const char* WIFI_PASS   = "YourWiFiPassword";
   const char* SERVER_BASE = "http://192.168.x.x:8000";   // the laptop's IPv4 from `ipconfig`
   const char* API_KEY     = "same-as-API_KEY-in-.env";
   ```
4. Upload the sketch to the ESP32 and open the Serial Monitor at **115200** baud.
5. **Register your tag:** scan it, copy the UID from `[RFID] Tag scanned, UID: ...` into `ALLOWED_UIDS`,
   keep `ACCEPT_ANY_TAG = false`, and upload again.

To test on a **phone hotspot**, use `esp32/smart_door_v3_hotspot/`. It's the same code with its own `secrets.h`.
Connect the laptop to the hotspot too, and use its new IP in `SERVER_BASE`.

### 3. Use it

- **Dashboard:** `http://<laptop-ip>:8000/` (log in with `DASHBOARD_USER` / `DASHBOARD_PASSWORD`)
- **API docs:** `http://localhost:8000/docs`
- **Telegram:** send `/start` to your bot
- **Database:** connect MongoDB Compass to `mongodb://localhost:27017` (database `smarthome`)

---

## Configuration

`.env` (never commit it; it's in `.gitignore`):

| Variable | Description |
|---|---|
| `API_KEY` | Shared secret the ESP32 sends in `X-API-Key`. Must match `secrets.h`. |
| `MONGO_URI` / `MONGO_DB` | MongoDB connection (Docker overrides the URI with `mongodb://mongo:27017`) |
| `TELEGRAM_TOKEN` | Bot token from @BotFather |
| `TELEGRAM_CHAT_ID` | The only chat that gets alerts and replies |
| `TIMEZONE` | Used for display and "today" (default `Africa/Cairo`) |
| `DASHBOARD_USER` / `DASHBOARD_PASSWORD` | Dashboard login (an empty password means no login, which isn't recommended) |
| `GROQ_API_KEY` | Groq key for the AI assistant |
| `GROQ_MODELS` | Optional comma-separated model fallback list |

Firmware settings (top of `smart_door_v3.ino`): `OPEN_CM` (10 cm), `CLOSE_DELAY_MS` (2 s), `TAG_COOLDOWN_MS` (2 s),
`SYNC_MS` (2 s), `OPEN_ANGLE` / `CLOSED_ANGLE`, `ACCEPT_ANY_TAG`, `ALLOWED_UIDS`.

---

## API reference

| Method | Path | Auth | Used by | Description |
|---|---|---|---|---|
| `POST` | `/events` | API key | ESP32 | Store one event |
| `POST` | `/sync` | API key | ESP32 | Live state in, pending command out |
| `POST` | `/heartbeat` | API key | (legacy) | Live state without commands |
| `GET` | `/events` | API key | Testing | Recent events (`?type=&limit=`) |
| `GET` | `/health` | — | Anyone | Server and MongoDB status |
| `GET` | `/` | Login | Browser | Dashboard page |
| `GET` | `/api/status` | Login | Dashboard | Device state, online flag, last event |
| `GET` | `/api/stats` | Login | Dashboard | Counters and chart data (`?days=7`) |
| `GET` | `/api/events` | Login | Dashboard | Event log (`?type=&limit=`) |
| `POST` | `/api/system` | Login | Dashboard | Queue lock/unlock (`{"state":"on"\|"off"}`) |

Interactive documentation: `http://localhost:8000/docs`.

---

## Project structure

```
├── esp32/
│   ├── smart_door_v3/            # ESP32 firmware (current)
│   │   ├── smart_door_v3.ino
│   │   └── secrets.example.h     # copy to secrets.h (gitignored)
│   └── smart_door_v3_hotspot/    # same firmware, phone-hotspot settings
├── server.py                     # FastAPI app: ESP32 endpoints, Telegram alerts
├── dashboard.py                  # dashboard routes (login protected)
├── static/dashboard.html         # dashboard UI (HTML + JS + SVG charts)
├── db.py                         # settings, MongoDB connection, time helpers
├── bot.py                        # Telegram bot: commands + chat
├── assistant.py                  # Groq AI assistant: agent loop + read-only tools
├── Dockerfile                    # image for the server and the bot
├── docker-compose.yml            # mongo + server + bot
├── requirements.txt
├── .env.example                  # copy to .env
└── report/                       # project report (PDF, HTML source, figures)
```

---

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| Serial: `HTTP 404` on `/sync` | The server container runs old code. Rebuild: `docker compose up -d --build`. |
| Serial: `HTTP 401` | `API_KEY` in `secrets.h` doesn't match `.env`. |
| Serial: `HTTP -1` | The server can't be reached. Check `SERVER_BASE` (laptop IP), that Docker is running, and that Windows treats the network as **Private** (the firewall may block port 8000). |
| ESP32 never connects | Wi-Fi must be **2.4 GHz**. On iPhone hotspots, enable *Maximize Compatibility*. |
| LCD lit but blank | Turn the contrast knob on the I2C backpack. |
| Servo jitters or ESP32 resets | Power the servo from the adapter and connect a **common GND**. |
| Dashboard buttons disabled | The ESP32 hasn't synced in the last 10 s (offline). |
| Code change has no effect | Python code is copied into the image. Rebuild with `--build`. |

Logs: `docker compose logs -f server` (ESP32 requests and events) · `docker compose logs -f bot` (AI tool calls).

---

## Budget

| Component | Price (EGP) |
|---|--:|
| ESP32 Development Board (30-pin, CP2102, Type-C) | 325 |
| Breadboard | 35 |
| LCD | 110 |
| Ultrasonic Sensor | 40 |
| RFID Module | 75 |
| Jumper Wires | 30 |
| Adapter | 60 |
| Servo Motor SG90 | 75 |
| **Total** | **750** |

---

## Challenges and solutions

| Challenge | Solution |
|---|---|
| **Servo power:** the SG90's current peaks are more than the ESP32 board can reliably supply. | Separate 5 V adapter for the servo, with its ground joined to the ESP32 ground (common ground). |
| **Repeated scans and door flapping:** a held tag is read many times per second, and distance readings fluctuate around the threshold. | A 2 s cooldown between tag scans. The door opens instantly but closes only after 2 s without a hand. Both are non-blocking `millis()` timers. |
| **LLM safety and reliability:** a model can invent answers or follow off-topic instructions, and individual models can be removed or rate-limited. | Read-only tools only, a restrictive system prompt, a 5-round limit, owner-only chat, and an automatic fallback chain of models. |

---

## Team

| Name | Student ID |
|---|---|
| Ali Ahmed Sherif | 2305266 |
| Yousef Midhat Wasfy | 2305314 |
| Abdelqader Ismail | 2305156 |
| Tarek Saed | 2305530 |

**Course:** Internet of Things (IoT), Semester 7, Alexandria National University, December 2026.
