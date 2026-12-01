/* Umbria dryer: ESP8266 + RC522 + DHT11 + two active-LOW relays.
 * Server: checks RFID, stores telemetry, forwards manual stop requests.
 * ESP8266: controls drying, temperature cutoff, cooldown and both relays.
 * Serial Monitor: 115200 baud. All messages use ASCII.
 */
#include <Arduino.h>
#include <ESP8266WiFi.h>
#include <ESP8266HTTPClient.h>
#include <ArduinoJson.h>
#include <SPI.h>
#include <MFRC522.h>
#include <DHT.h>

// Fill these in before uploading. Use your actual Django server address.
const char* WIFI_SSID = "YOUR_WIFI";
const char* WIFI_PASSWORD = "YOUR_PASSWORD";
const char* SERVER_URL = "http://193.233.217.190";
const char* DEVICE_TOKEN = "BMSTU2026";

// NodeMCU / Wemos D1 mini. These are GPIO numbers, not D-label numbers.
constexpr uint8_t RFID_SS_PIN = 2;       // D4
constexpr uint8_t RFID_RST_PIN = 0;      // D3
constexpr uint8_t DHT_PIN = 4;           // D2
constexpr uint8_t HEATER_PIN = 5;        // D1
constexpr uint8_t FAN_PIN = 16;          // D0: move fan relay input from D8!
// RC522 SPI: SCK=D5(GPIO14), MISO=D6(GPIO12), MOSI=D7(GPIO13).
// Active LOW: LOW=ON, HIGH=OFF. D8/GPIO15 is LOW during boot; do not use it.
constexpr uint8_t RELAY_ON = LOW;
constexpr uint8_t RELAY_OFF = HIGH;
constexpr float HUMIDITY_LIMIT = 45.0f;
constexpr float TEMP_LIMIT = 45.0f;
constexpr unsigned long SENSOR_MS = 2000;
constexpr unsigned long TELEMETRY_MS = 2000;
constexpr unsigned long RETRY_MS = 1000;
constexpr unsigned long DEBUG_MS = 2000;
constexpr unsigned long MAX_DRYING_MS = 30UL * 60UL * 1000UL;
constexpr unsigned long COOLING_MS = 60000;

enum class Mode { Idle, Drying, Cooling };
Mode mode = Mode::Idle;
MFRC522 rfid(RFID_SS_PIN, RFID_RST_PIN);
DHT dht(DHT_PIN, DHT11);
WiFiClient wifiClient;
String umbrellaUid;
String lastScannedUid;
bool armed = false;
bool sensorValid = false;
bool hasSample = false;
bool heaterOn = false;
bool fanOn = false;
bool telemetryDirty = true;
float temperature = 0;
float humidity = 0;
uint32_t stopAckId = 0;
unsigned long lastSensor = 0;
unsigned long lastTelemetryAttempt = 0;
unsigned long lastDebug = 0;
unsigned long cycleStarted = 0;
unsigned long coolingStarted = 0;
const char* eventName = "status";

const char* modeName() {
    if (mode == Mode::Drying) return "DRYING";
    if (mode == Mode::Cooling) return "COOLING";
    return "IDLE";
}

void setRelay(uint8_t pin, bool on, bool& stored, const char* name) {
    digitalWrite(pin, on ? RELAY_ON : RELAY_OFF);
    if (stored != on) {
        Serial.printf("[%lu ms] RELAY %s -> %s | GPIO%u=%s\n",
                      millis(), name, on ? "ON" : "OFF", pin, on ? "LOW" : "HIGH");
    }
    stored = on;
}

void relays(bool heater, bool fan) {
    setRelay(HEATER_PIN, heater, heaterOn, "HEATER");
    setRelay(FAN_PIN, fan, fanOn, "FAN");
}

void printStatus() {
    Serial.printf("[%lu ms] mode=%s T=%.1f C H=%.1f%% sensor=%s armed=%s WiFi=%s\n",
                  millis(), modeName(), temperature, humidity,
                  sensorValid ? "OK" : "ERROR", armed ? "yes" : "no",
                  WiFi.status() == WL_CONNECTED ? "OK" : "OFFLINE");
    Serial.printf("  HEATER=%s GPIO%u=%s | FAN=%s GPIO%u=%s | UID=%s\n",
                  heaterOn ? "ON" : "OFF", HEATER_PIN,
                  digitalRead(HEATER_PIN) == LOW ? "LOW" : "HIGH",
                  fanOn ? "ON" : "OFF", FAN_PIN,
                  digitalRead(FAN_PIN) == LOW ? "LOW" : "HIGH", umbrellaUid.c_str());
}

void stopCycle(bool finished, const char* reason) {
    // Outputs are switched OFF before any network operation.
    relays(false, false);
    mode = Mode::Idle;
    armed = false;
    eventName = finished ? "finished" : "stopped";
    telemetryDirty = true;
    // Keep UID for subsequent telemetry and keep duplicate-scan protection.
    Serial.printf("STOP: %s\n", reason);
    printStatus();
}

void readSensor() {
    lastSensor = millis();
    const float t = dht.readTemperature();
    const float h = dht.readHumidity();
    sensorValid = isfinite(t) && isfinite(h) && h >= 0 && h <= 100;
    if (sensorValid) {
        temperature = t;
        humidity = h;
        hasSample = true;
    } else {
        Serial.println("DHT ERROR: start blocked; last valid sample retained for telemetry");
    }
}

void controlDryer() {
    if (mode != Mode::Idle) {
        if (!sensorValid) {
            stopCycle(false, "sensor error");
            return;
        }
        if (temperature > TEMP_LIMIT) {
            stopCycle(false, "temperature ABOVE 45 C");
            return;
        }
    }
    if (mode == Mode::Drying) {
        if (millis() - cycleStarted >= MAX_DRYING_MS) {
            stopCycle(false, "30 minute timeout");
        } else if (humidity <= HUMIDITY_LIMIT) {
            mode = Mode::Cooling;
            coolingStarted = millis();
            relays(false, true);
            telemetryDirty = true;
            Serial.println("DRY: heater OFF; fan cooldown for 60 s");
        } else {
            relays(true, true);
        }
    } else if (mode == Mode::Cooling) {
        relays(false, true);
        if (millis() - coolingStarted >= COOLING_MS) {
            stopCycle(true, "drying and cooldown finished");
        }
    } else {
        relays(false, false);
        if (armed && sensorValid && humidity > HUMIDITY_LIMIT && temperature <= TEMP_LIMIT) {
            armed = false;
            mode = Mode::Drying;
            cycleStarted = millis();
            eventName = "start";
            relays(true, true);
            telemetryDirty = true;
            Serial.println("START: RFID verified, humidity ABOVE 45%, temperature <= 45 C");
            printStatus();
        }
    }
}

bool postJson(const char* path, const String& body, String& response) {
    if (WiFi.status() != WL_CONNECTED) return false;
    HTTPClient http;
    http.setTimeout(1000);
    const String url = String(SERVER_URL) + path;
    if (!http.begin(wifiClient, url)) return false;
    http.addHeader("Content-Type", "application/json");
    http.addHeader("X-Device-Token", DEVICE_TOKEN);
    const int code = http.POST(body);
    response = code > 0 ? http.getString() : "";
    http.end();
    if (code != 200) {
        Serial.printf("HTTP %s -> %d: %s\n", path, code, response.c_str());
        return false;
    }
    return true;
}

bool verifyUid(const String& uid) {
    StaticJsonDocument<256> request;
    request["uid"] = uid;
    String body, response;
    serializeJson(request, body);
    if (!postJson("/api/dryer/check/", body, response)) return false;
    StaticJsonDocument<256> result;
    if (deserializeJson(result, response)) return false;
    return result["ok"].is<bool>() && result["ok"].as<bool>() &&
           result["registered"].is<bool>() && result["registered"].as<bool>();
}

void sendTelemetry() {
    if (!hasSample) return;
    lastTelemetryAttempt = millis();
    StaticJsonDocument<384> request;
    request["uid"] = umbrellaUid;
    request["temp"] = temperature;
    request["humidity"] = humidity;
    request["is_drying"] = mode != Mode::Idle;
    request["stop_ack_id"] = stopAckId;
    request["event"] = eventName;
    String body, response;
    serializeJson(request, body);
    if (!postJson("/api/dryer/", body, response)) return;
    StaticJsonDocument<256> result;
    if (deserializeJson(result, response) || result["ok"] != true) return;
    telemetryDirty = false;
    if (result["stop_requested"] == true && result["stop_request_id"].is<uint32_t>()) {
        const uint32_t id = result["stop_request_id"].as<uint32_t>();
        if (id != 0 && id != stopAckId) {
            stopAckId = id;
            stopCycle(false, "operator stop request");
            // Acknowledge in the next exchange; never call sendTelemetry recursively.
        }
    }
}

void armUid(const String& uid) {
    armed = false;
    Serial.printf("RFID CHECK: %s\n", uid.c_str());
    if (!verifyUid(uid)) {
        Serial.println("RFID REJECTED or server offline; relays remain OFF");
        return;
    }
    umbrellaUid = uid;
    lastScannedUid = uid;
    eventName = "status";
    Serial.println("RFID VERIFIED; checking pending stop before arming");
    // A pending operator request must be handled before starting a new cycle.
    armed = true;
    telemetryDirty = true;
    sendTelemetry();
    if (telemetryDirty) {
        armed = false;
        Serial.println("Start blocked: telemetry not accepted or stop pending; scan again using r");
    }
    // Refresh sensor after the HTTP requests, before deciding whether to heat.
    if (millis() - lastSensor >= SENSOR_MS) readSensor();
    printStatus();
}

void scanRfid() {
    if (mode != Mode::Idle || !rfid.PICC_IsNewCardPresent() || !rfid.PICC_ReadCardSerial()) return;
    String uid;
    for (byte i = 0; i < rfid.uid.size; ++i) {
        if (rfid.uid.uidByte[i] < 0x10) uid += '0';
        uid += String(rfid.uid.uidByte[i], HEX);
    }
    uid.toUpperCase();
    rfid.PICC_HaltA();
    rfid.PCD_StopCrypto1();
    if (uid != lastScannedUid) armUid(uid);
}

void handleSerial() {
    while (Serial.available()) {
        const char command = Serial.read();
        if (command == 'x') {
            stopCycle(false, "local Serial stop");
        } else if (command == 'r' && mode == Mode::Idle) {
            armed = false;
            lastScannedUid = "";
            Serial.println("RFID rescan enabled");
        } else if (command == 's' && mode == Mode::Idle && umbrellaUid.length()) {
            armUid(umbrellaUid);
        } else if (command == '?') {
            Serial.println("x=stop, r=allow RFID rescan, s=recheck last UID and arm, ?=status");
            printStatus();
        }
    }
}

void setup() {
    // HIGH=OFF for both active-LOW relay inputs, before Wi-Fi or sensors.
    digitalWrite(HEATER_PIN, RELAY_OFF);
    digitalWrite(FAN_PIN, RELAY_OFF);
    pinMode(HEATER_PIN, OUTPUT);
    pinMode(FAN_PIN, OUTPUT);
    Serial.begin(115200);
    Serial.println("\nUMBRIA ESP8266 | relays ACTIVE LOW | H > 45% | T <= 45 C");
    SPI.begin();
    rfid.PCD_Init();
    dht.begin();
    WiFi.persistent(false);
    WiFi.mode(WIFI_STA);
    WiFi.setAutoReconnect(true);
    WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
    printStatus();
}

void loop() {
    handleSerial();
    if (millis() - lastSensor >= SENSOR_MS) readSensor();
    controlDryer();
    scanRfid();
    controlDryer();
    if (hasSample && millis() - lastTelemetryAttempt >=
        (telemetryDirty ? RETRY_MS : TELEMETRY_MS)) {
        sendTelemetry();
    }
    // Check local stop and sensor/timeout conditions after network calls too.
    handleSerial();
    if (millis() - lastSensor >= SENSOR_MS) readSensor();
    controlDryer();
    if (millis() - lastDebug >= DEBUG_MS) {
        lastDebug = millis();
        printStatus();
    }
    delay(10);
}
