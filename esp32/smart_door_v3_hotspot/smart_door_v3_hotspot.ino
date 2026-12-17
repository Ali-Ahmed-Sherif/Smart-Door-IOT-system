// =====================================================================
//  Smart door: RFID + ultrasonic + servo + I2C LCD + Wi-Fi events + web control
//  Door logic runs on core 1 (loop). Wi-Fi/HTTP run on core 0 (netTask),
//  so the network can never slow down or block the door.
//  Web control: every 2 s the ESP32 calls POST /sync (live state); the reply
//  carries any system ON/OFF command waiting from the dashboard.
//  Libraries: ESP32Servo, RFID_MFRC522v2, LiquidCrystal I2C
// =====================================================================
#include <WiFi.h>
#include <HTTPClient.h>
#include <SPI.h>
#include <Wire.h>
#include <MFRC522v2.h>
#include <MFRC522DriverSPI.h>
#include <MFRC522DriverPinSimple.h>
#include <MFRC522Debug.h>
#include <ESP32Servo.h>
#include <LiquidCrystal_I2C.h>

// ---------- Private settings: Wi-Fi, laptop IP, API key ----------
// Edit them in the secrets.h tab (kept out of git). New copy? Start from secrets.example.h.
#include "secrets.h"

// ---------- Pins ----------
const int SERVO_PIN = 13;
const int TRIG_PIN  = 26;
const int ECHO_PIN  = 34;   // through the 1k/2k divider
const int RFID_SS   = 5;    // RC522 SDA
const int RFID_RST  = 4;    // RC522 RST
// RC522 SCK=18, MOSI=23, MISO=19, 3.3V -> 3V3 pin | LCD SDA=21, SCL=22, VCC -> 5V

// ---------- Settings ----------
const int   OPEN_ANGLE   = 90;
const int   CLOSED_ANGLE = 0;
const float OPEN_CM      = 10.0;            // closer than this -> open instantly
const unsigned long CLOSE_DELAY_MS  = 2000; // close 2 s after the hand is removed
const unsigned long TAG_COOLDOWN_MS = 2000; // ignore repeat scans
const unsigned long MSG_SHOW_MS     = 2000; // how long short LCD messages stay
const unsigned long SYNC_MS         = 2000;  // live state + check for dashboard commands every 2 s

// ---------- Allowed tags ----------
const bool  ACCEPT_ANY_TAG = false;
const char* ALLOWED_UIDS[] = { "2A 7F 28 03" };
const int   NUM_ALLOWED = sizeof(ALLOWED_UIDS) / sizeof(ALLOWED_UIDS[0]);

// ---------- Objects ----------
MFRC522DriverPinSimple ss_pin(RFID_SS);
MFRC522DriverSPI driver{ss_pin};
MFRC522 rfid{driver};
Servo door;
LiquidCrystal_I2C* lcd = nullptr;

// ---------- Door state ----------
volatile bool systemEnabled = false;
volatile bool doorOpen = false;
volatile bool forceSync = false;        // send live state right away (after a lock/unlock)
unsigned long lastNearAt = 0;
unsigned long lastTagAt = 0;
unsigned long lastPrintAt = 0;
float lastCm = -1;

// ---------- LCD state ----------
String lcdMsg = "";
unsigned long lcdMsgUntil = 0;
String shownLine1 = "", shownLine2 = "";
unsigned long lastLcdAt = 0;

// =====================================================================
//  Event queue: loop() drops events in, netTask sends them to the server
// =====================================================================
struct NetEvent {
  char  type[20];
  char  uid[32];
  char  system[4];
  char  door[8];
  char  source[8];
  float distance;
};

QueueHandle_t eventQueue;
const int QUEUE_LEN = 20;     // events kept while Wi-Fi/server is down

void queueEvent(const char* type, const char* uid = nullptr, float distance = -1,
                const char* source = nullptr) {
  NetEvent e = {};
  strncpy(e.type, type, sizeof(e.type) - 1);
  if (uid) strncpy(e.uid, uid, sizeof(e.uid) - 1);
  if (source) strncpy(e.source, source, sizeof(e.source) - 1);
  strncpy(e.system, systemEnabled ? "ON" : "OFF", sizeof(e.system) - 1);
  strncpy(e.door, doorOpen ? "OPEN" : "CLOSED", sizeof(e.door) - 1);
  e.distance = distance;

  if (xQueueSend(eventQueue, &e, 0) != pdTRUE) {   // never wait: door logic must stay fast
    NetEvent dropped;
    xQueueReceive(eventQueue, &dropped, 0);         // queue full: drop the oldest
    xQueueSend(eventQueue, &e, 0);
    Serial.println("[NET] Queue full, dropped oldest event");
  }
}

bool postEvent(const NetEvent& e) {
  char body[220];
  int n = snprintf(body, sizeof(body), "{\"type\":\"%s\",\"system\":\"%s\",\"door\":\"%s\"",
                   e.type, e.system, e.door);
  if (e.uid[0])        n += snprintf(body + n, sizeof(body) - n, ",\"uid\":\"%s\"", e.uid);
  if (e.distance >= 0) n += snprintf(body + n, sizeof(body) - n, ",\"distance_cm\":%.1f", e.distance);
  if (e.source[0])     n += snprintf(body + n, sizeof(body) - n, ",\"source\":\"%s\"", e.source);
  snprintf(body + n, sizeof(body) - n, "}");

  HTTPClient http;
  http.begin(String(SERVER_BASE) + "/events");
  http.setTimeout(2000);
  http.addHeader("Content-Type", "application/json");
  http.addHeader("X-API-Key", API_KEY);
  int code = http.POST(String(body));
  http.end();

  Serial.printf("[NET] %s -> HTTP %d\n", e.type, code);
  if (code == 401) Serial.println("[NET] 401 = API_KEY doesn't match .env");
  if (code < 0)    Serial.println("[NET] Can't reach server: check laptop IP, Docker, firewall");
  return code == 200;
}

// =====================================================================
//  Web control: /sync sends our live state; the reply may carry a command.
//  netTask (core 0) only puts the command in cmdQueue; loop() (core 1)
//  applies it, exactly like a tag scan.
// =====================================================================
struct SysCmd { bool turnOn; };
QueueHandle_t cmdQueue;

bool postSync() {
  char body[160];
  snprintf(body, sizeof(body),
           "{\"system\":\"%s\",\"door\":\"%s\",\"rssi\":%d,\"uptime_s\":%lu}",
           systemEnabled ? "ON" : "OFF", doorOpen ? "OPEN" : "CLOSED",
           (int)WiFi.RSSI(), millis() / 1000);

  HTTPClient http;
  http.begin(String(SERVER_BASE) + "/sync");
  http.setTimeout(2000);
  http.addHeader("Content-Type", "application/json");
  http.addHeader("X-API-Key", API_KEY);
  int code = http.POST(String(body));
  String reply = (code == 200) ? http.getString() : String("");
  http.end();

  if (code != 200) {
    Serial.printf("[NET] sync -> HTTP %d\n", code);
    return false;
  }
  // Reply is {"command": null} or {"command": "system_on" | "system_off", "id": "..."}
  SysCmd c;
  if (reply.indexOf("\"system_on\"") >= 0)        c.turnOn = true;
  else if (reply.indexOf("\"system_off\"") >= 0)  c.turnOn = false;
  else return true;                                // nothing waiting
  Serial.printf("[NET] Dashboard command: system %s\n", c.turnOn ? "ON" : "OFF");
  xQueueSend(cmdQueue, &c, 0);
  return true;
}

void netTask(void*) {
  bool everConnected = false;
  bool wasConnected = false;
  unsigned long lastAttempt = 0;
  unsigned long lastSync = 0;

  for (;;) {
    if (WiFi.status() != WL_CONNECTED) {
      if (wasConnected) {
        Serial.println("[WIFI] Disconnected, door keeps working offline");
        wasConnected = false;
      }
      if (millis() - lastAttempt > 5000) {        // retry every 5 s
        lastAttempt = millis();
        WiFi.disconnect();
        WiFi.begin(WIFI_SSID, WIFI_PASS);
      }
      vTaskDelay(pdMS_TO_TICKS(500));
      continue;
    }

    if (!wasConnected) {
      wasConnected = true;
      Serial.printf("[WIFI] Connected, ESP32 IP: %s\n", WiFi.localIP().toString().c_str());
      if (everConnected) queueEvent("wifi_reconnect");
      everConnected = true;
      lastSync = 0;                               // sync right away
    }

    NetEvent e;
    if (xQueuePeek(eventQueue, &e, pdMS_TO_TICKS(200)) == pdTRUE) {
      if (postEvent(e)) {
        xQueueReceive(eventQueue, &e, 0);         // sent OK: remove it
      } else {
        vTaskDelay(pdMS_TO_TICKS(2000));          // failed: keep it, retry later
      }
    } else if (forceSync || lastSync == 0 || millis() - lastSync >= SYNC_MS) {
      forceSync = false;
      postSync();                                 // only when no events are waiting
      lastSync = millis();
    }
  }
}

// =====================================================================
//  LCD
// =====================================================================
String pad16(String s) {
  if (s.length() > 16) s = s.substring(0, 16);
  while (s.length() < 16) s += " ";
  return s;
}

void lcdFlash(const char* msg) {
  lcdMsg = msg;
  lcdMsgUntil = millis() + MSG_SHOW_MS;
  lastLcdAt = 0;
}

void updateLcd() {
  if (!lcd) return;
  unsigned long now = millis();
  if (now - lastLcdAt < 250) return;
  lastLcdAt = now;

  String line1 = pad16(systemEnabled ? "System: ON" : "System: OFF");
  line1.setCharAt(15, WiFi.status() == WL_CONNECTED ? 'W' : '-');   // Wi-Fi indicator

  String line2;
  if (now < lcdMsgUntil) {
    line2 = lcdMsg;
  } else if (!systemEnabled) {
    line2 = "Scan tag...";
  } else {
    char buf[17], dist[8];
    if (lastCm < 0) snprintf(dist, sizeof(dist), "--");
    else            snprintf(dist, sizeof(dist), "%.0fcm", lastCm);
    snprintf(buf, sizeof(buf), "Door:%-5s %s", doorOpen ? "OPEN" : "SHUT", dist);
    line2 = buf;
  }
  line2 = pad16(line2);

  if (line1 != shownLine1) { lcd->setCursor(0, 0); lcd->print(line1); shownLine1 = line1; }
  if (line2 != shownLine2) { lcd->setCursor(0, 1); lcd->print(line2); shownLine2 = line2; }
}

byte findLcdAddress() {
  byte candidates[] = { 0x27, 0x3F };
  for (byte addr : candidates) {
    Wire.beginTransmission(addr);
    if (Wire.endTransmission() == 0) return addr;
  }
  for (byte addr = 1; addr < 127; addr++) {
    Wire.beginTransmission(addr);
    if (Wire.endTransmission() == 0) return addr;
  }
  return 0;
}

// =====================================================================
//  Servo
// =====================================================================
void openDoor(float cm) {
  door.write(OPEN_ANGLE);
  doorOpen = true;
  Serial.printf("[SERVO] OPEN  -> %d deg\n", OPEN_ANGLE);
  queueEvent("door_open", nullptr, cm);
}

void closeDoor() {
  door.write(CLOSED_ANGLE);
  doorOpen = false;
  Serial.printf("[SERVO] CLOSE -> %d deg\n", CLOSED_ANGLE);
  queueEvent("door_close");
}

// =====================================================================
//  Ultrasonic
// =====================================================================
float readCm() {
  digitalWrite(TRIG_PIN, LOW);  delayMicroseconds(2);
  digitalWrite(TRIG_PIN, HIGH); delayMicroseconds(10);
  digitalWrite(TRIG_PIN, LOW);
  unsigned long us = pulseIn(ECHO_PIN, HIGH, 30000);
  if (us == 0) return -1;
  return us * 0.0343 / 2.0;
}

// =====================================================================
//  System ON/OFF: one function for both the tag and the dashboard
// =====================================================================
void setSystemState(bool on, const char* source, const char* uid) {
  bool web = strcmp(source, "web") == 0;
  if (systemEnabled == on) {
    Serial.printf("[SYSTEM] Already %s (request by %s)\n", on ? "ON" : "OFF", source);
    lcdFlash(on ? "Already ON" : "Already OFF");
    forceSync = true;
    return;
  }
  systemEnabled = on;
  Serial.printf("[SYSTEM] %s (by %s)\n", on ? "ON" : "OFF", source);
  if (web) lcdFlash(on ? "Unlocked (web)" : "Locked (web)");
  else     lcdFlash(on ? "Welcome!" : "Locked. Bye!");
  if (!on && doorOpen) closeDoor();
  queueEvent(on ? "system_on" : "system_off", uid, -1, source);
  forceSync = true;                          // dashboard sees the change right away
}

void handleCommands() {                           // runs on core 1, in loop()
  SysCmd c;
  while (xQueueReceive(cmdQueue, &c, 0) == pdTRUE) {
    setSystemState(c.turnOn, "web", nullptr);
  }
}

// =====================================================================
//  RFID
// =====================================================================
String uidToString() {
  String s = "";
  for (byte i = 0; i < rfid.uid.size; i++) {
    char buf[4];
    sprintf(buf, "%02X", rfid.uid.uidByte[i]);
    if (i > 0) s += " ";
    s += buf;
  }
  return s;
}

bool isAllowed(const String& uid) {
  if (ACCEPT_ANY_TAG) return true;
  for (int i = 0; i < NUM_ALLOWED; i++) {
    if (uid.equalsIgnoreCase(ALLOWED_UIDS[i])) return true;
  }
  return false;
}

void handleRfid() {
  if (!rfid.PICC_IsNewCardPresent() || !rfid.PICC_ReadCardSerial()) return;

  String uid = uidToString();
  unsigned long now = millis();
  Serial.printf("[RFID] Tag scanned, UID: %s\n", uid.c_str());

  if (now - lastTagAt < TAG_COOLDOWN_MS) {
    Serial.println("[RFID] Ignored (scanned again too quickly)");
  } else if (isAllowed(uid)) {
    lastTagAt = now;
    Serial.println("[RFID] ACCEPTED");
    setSystemState(!systemEnabled, "tag", uid.c_str());
  } else {
    lastTagAt = now;
    Serial.println("[RFID] DENIED -> unknown tag");
    lcdFlash("Access denied");
    queueEvent("tag_denied", uid.c_str(), -1, "tag");
  }

  rfid.PICC_HaltA();
  rfid.PCD_StopCrypto1();
}

// =====================================================================
//  Setup
// =====================================================================
void setup() {
  Serial.begin(115200);
  delay(500);
  Serial.println("\n=== Smart door: RFID + ultrasonic + servo + LCD + Wi-Fi ===");

  // LCD
  Wire.begin(21, 22);
  byte addr = findLcdAddress();
  if (addr == 0) {
    Serial.println("[LCD] NOT found on I2C! Check SDA=21, SCL=22, VCC, GND.");
  } else {
    Serial.printf("[LCD] Found at 0x%02X\n", addr);
    lcd = new LiquidCrystal_I2C(addr, 16, 2);
    lcd->init();
    lcd->backlight();
    lcd->setCursor(0, 0); lcd->print("Smart Door");
    lcd->setCursor(0, 1); lcd->print("Starting...");
  }

  // Ultrasonic
  pinMode(TRIG_PIN, OUTPUT);
  pinMode(ECHO_PIN, INPUT);

  // Network: queue + background task on core 0
  eventQueue = xQueueCreate(QUEUE_LEN, sizeof(NetEvent));
  cmdQueue = xQueueCreate(5, sizeof(SysCmd));
  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  Serial.printf("[WIFI] Connecting to %s (in background)\n", WIFI_SSID);
  xTaskCreatePinnedToCore(netTask, "netTask", 8192, nullptr, 1, nullptr, 0);

  // Servo (direct write at boot, no event)
  door.setPeriodHertz(50);
  door.attach(SERVO_PIN, 500, 2400);
  door.write(CLOSED_ANGLE);
  doorOpen = false;

  // RFID
  pinMode(RFID_RST, OUTPUT);
  digitalWrite(RFID_RST, HIGH);
  SPI.begin();
  rfid.PCD_Init();
  MFRC522Debug::PCD_DumpVersionToSerial(rfid, Serial);

  queueEvent("boot");
  Serial.println("[SYSTEM] OFF (locked) -> scan your tag to turn the sensor ON");

  delay(1000);
  if (lcd) lcd->clear();
}

// =====================================================================
//  Loop (core 1): door logic only, never waits on the network
// =====================================================================
void loop() {
  handleCommands();                // dashboard commands (picked up by /sync)
  handleRfid();
  unsigned long now = millis();

  if (!systemEnabled) {
    lastCm = -1;
    if (now - lastPrintAt >= 3000) {
      lastPrintAt = now;
      Serial.println("[SYSTEM] OFF (locked) -> scan tag to enable sensor");
    }
    updateLcd();
    return;
  }

  float cm = readCm();
  lastCm = cm;
  bool near = (cm > 0 && cm < OPEN_CM);

  if (now - lastPrintAt >= 300) {
    lastPrintAt = now;
    if (cm < 0) Serial.printf("[US] no echo | door=%s\n", doorOpen ? "OPEN" : "CLOSED");
    else        Serial.printf("[US] %.1f cm | door=%s\n", cm, doorOpen ? "OPEN" : "CLOSED");
  }

  if (near) {
    lastNearAt = now;
    if (!doorOpen) {
      Serial.printf("[LOGIC] Hand at %.1f cm -> opening instantly\n", cm);
      openDoor(cm);
    }
  } else if (doorOpen && now - lastNearAt >= CLOSE_DELAY_MS) {
    Serial.println("[LOGIC] Hand removed for 2 s -> closing");
    closeDoor();
  }

  updateLcd();
}
