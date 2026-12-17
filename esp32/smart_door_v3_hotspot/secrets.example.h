#pragma once
// =====================================================================
//  Private settings for the smart door (Wi-Fi password, API key). Copy this file to secrets.h and fill it in.
//  secrets.h is in .gitignore; this example file is safe to commit.
// =====================================================================

// Wi-Fi (must be a 2.4 GHz network)
const char* WIFI_SSID = "YourWiFiName";
const char* WIFI_PASS = "YourWiFiPassword";

// Laptop running Docker: its IPv4 from `ipconfig` (Wi-Fi section)
const char* SERVER_BASE = "http://192.168.x.x:8000";   // no slash at end

// Must match API_KEY in .env
const char* API_KEY   = "same-as-API_KEY-in-.env";                     // API_KEY
