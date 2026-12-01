/*
 * ═══════════════════════════════════════════════════════════
 *   UMBRIA — СТАНЦИЯ СУШКИ ЗОНТОВ
 *   Плата:    ESP8266 (NodeMCU / Wemos D1 mini)
 *   Датчики:  RC522 (RFID) + DHT11 (температура/влажность)
 *   Реле:     ТЭН 220В + кулер 12В
 *   Сервер:   Django на 193.233.217.190
 * ═══════════════════════════════════════════════════════════
 *
 *   ЛОГИКА РАБОТЫ:
 *   1. Читает RFID и сверяет UID с базой на сервере до запуска.
 *   2. Сама запускает и останавливает ТЭН и кулер.
 *   3. Сушит до 40% влажности с контролем температуры и таймаута.
 *   4. Передаёт температуру и is_drying; принимает ручной запрос остановки.
 *
 *   КОМАНДЫ ЧЕРЕЗ SERIAL (115200):
 *     s  = ручной старт сушки
 *     x  = ручная остановка
 *     t  = тест реле
 *     h  = имитация влажности 80%
 *     l  = имитация влажности 30%
 *     r  = сброс UID
 *     ?  = справка
 * ═══════════════════════════════════════════════════════════
 */

#include <Arduino.h>
#include <ESP8266WiFi.h>
#include <ESP8266HTTPClient.h>
#include <ArduinoJson.h>
#include <SPI.h>
#include <MFRC522.h>
#include <DHT.h>

// ╔═══════════════════════════════════════════════════════╗
// ║              НАСТРОЙКИ (ЗАПОЛНИТЕ!)                   ║
// ╚═══════════════════════════════════════════════════════╝

// ─── Wi-Fi ────────────────────────────────────────────────
const char* WIFI_SSID     = "ваш_WiFi_SSID";
const char* WIFI_PASSWORD = "ваш_пароль";

// ─── Сервер Django ────────────────────────────────────────
const char* DRYER_URL     = "http://193.233.217.190/api/dryer/";
const char* RFID_CHECK_URL = "http://193.233.217.190/api/dryer/check/";
const char* DEVICE_TOKEN  = "BMSTU2026";

// ╔═══════════════════════════════════════════════════════╗
// ║                   ПИНЫ (ESP8266)                      ║
// ╚═══════════════════════════════════════════════════════╝

// ─── RC522 (RFID) ─────────────────────────────────────────
//   3.3V → 3V3
//   GND  → GND
//   SDA/SS → D4 (GPIO2)
//   SCK  → D5 (GPIO14)  ← аппаратный SPI
//   MOSI → D7 (GPIO13)  ← аппаратный SPI
//   MISO → D6 (GPIO12)  ← аппаратный SPI
//   RST  → D3 (GPIO0)
#define RST_PIN       0    // D3
#define SS_PIN        2    // D4

// ─── DHT11 (температура/влажность) ────────────────────────
//   VCC  → 3V3
//   GND  → GND
//   DATA → D2 (GPIO4)
#define DHTPIN        4    // D2

// ─── РЕЛЕ ─────────────────────────────────────────────────
//   IN1 (ТЭН)   → D1 (GPIO5)
//   IN2 (Кулер) → D8 (GPIO15)
//   VCC         → 5V (от блока питания!)
//   GND         → GND
#define RELAY_HEATER  5    // D1 — ТЭН 220В
#define RELAY_FAN     15   // D8 — Кулер 12В

// ╔═══════════════════════════════════════════════════════╗
// ║              ПАРАМЕТРЫ СУШКИ                          ║
// ╚═══════════════════════════════════════════════════════╝

const float HUMIDITY_WET = 65.0;      // % → мокрый зонт
const float HUMIDITY_DRY = 40.0;      // % → зонт высох
const float MAX_TEMP     = 45.0;      // °C → защита от перегрева

const unsigned long DRYING_TIMEOUT       = 30UL * 60UL * 1000UL;  // 30 минут макс
const unsigned long COOLDOWN_SECONDS     = 60;                     // остывание после сушки
const unsigned long SENSOR_READ_INTERVAL = 2000;                   // чтение DHT11
const unsigned long CONTROL_POLL_INTERVAL = 2000;                 // получение запроса остановки при сушке
const unsigned long STATUS_SEND_INTERVAL = 15000;                  // отправка статуса

// ╔═══════════════════════════════════════════════════════╗
// ║              ГЛОБАЛЬНЫЕ ПЕРЕМЕННЫЕ                    ║
// ╚═══════════════════════════════════════════════════════╝

MFRC522 mfrc522(SS_PIN, RST_PIN);
DHT dht(DHTPIN, DHT11);
WiFiClient wifiClient;

String currentUmbrellaID = "";
float   temp = 0;
float   humidity = 0;

bool    isDrying = false;
bool    wasInterrupted = false;
unsigned long stopAckID = 0;
bool    umbrellaVerified = false;
bool    isCooling = false;
bool    sensorValid = false;
bool    hasSensorReading = false;
unsigned long coolingStartTime = 0;
unsigned long dryingStartTime  = 0;
unsigned long lastSensorRead   = 0;
unsigned long lastWiFiRetry    = 0;
unsigned long lastStatusSend   = 0;
unsigned long lastReportedTime = 0;
String  lastRfidUID = "";

void connectToWiFi();
void readSensors();
void checkRFID();
void startDrying();
void manageDrying();
void stopDrying(bool success);
void interruptDrying();
void finishDrying();
bool verifyUmbrella(const String& uid);
void sendStatus();
String sendToServer(const String& jsonBody, bool silent, const char* url);
void handleSerialCommands();

// ═══════════════════════════════════════════════════════════
//                         SETUP
// ═══════════════════════════════════════════════════════════
void setup() {
    Serial.begin(115200);
    delay(100);

    Serial.println("\n\n==========================================");
    Serial.println("| UMBRIA ESP8266 DRYER v2 |");
    Serial.println("| Local drying + server RFID check |");
    Serial.println("==========================================\n");

    // Пины реле (изначально ВЫКЛ)
    digitalWrite(RELAY_HEATER, LOW);
    digitalWrite(RELAY_FAN, LOW);
    pinMode(RELAY_HEATER, OUTPUT);
    pinMode(RELAY_FAN, OUTPUT);

    // RFID
    SPI.begin();
    mfrc522.PCD_Init();
    byte ver = mfrc522.PCD_ReadRegister(mfrc522.VersionReg);
    Serial.print("RC522: ");
    if (ver == 0x00 || ver == 0xFF) {
        Serial.println("NOT FOUND! Check wiring.");
    } else {
        Serial.printf("OK (v0x%02X)\n", ver);
    }

    // DHT11
    dht.begin();
    Serial.println("DHT11: initialized");

    // Wi-Fi
    connectToWiFi();

    // Первое чтение датчиков
    delay(1500);
    readSensors();

    Serial.println("\n===========================================");
    Serial.println("System ready");
    Serial.println("Waiting for RFID tag");
    Serial.println("===========================================");
    Serial.println("Serial commands: s x t h l r ?\n");
}

// ═══════════════════════════════════════════════════════════
//                         LOOP
// ═══════════════════════════════════════════════════════════
void loop() {
    // Wi-Fi reconnect
    if (WiFi.status() != WL_CONNECTED && millis() - lastWiFiRetry >= 10000) {
        WiFi.reconnect();
        lastWiFiRetry = millis();
    }

    // Чтение DHT11
    if (millis() - lastSensorRead >= SENSOR_READ_INTERVAL) {
        readSensors();
        lastSensorRead = millis();
    }

    // Управление работает и при отсутствии сервера/Wi-Fi.
    if (isCooling) {
        if (millis() - coolingStartTime >= COOLDOWN_SECONDS * 1000UL) {
            finishDrying();
        }
    } else if (isDrying) {
        manageDrying();
    } else {
        checkRFID();
    }

    // Периодический статус
    if (millis() - lastStatusSend >= (isDrying ? CONTROL_POLL_INTERVAL : STATUS_SEND_INTERVAL)) {
        sendStatus();
        lastStatusSend = millis();
    }

    // Команды Serial
    if (Serial.available()) {
        handleSerialCommands();
    }

    delay(50);
}

// ═══════════════════════════════════════════════════════════
//                       WI-FI
// ═══════════════════════════════════════════════════════════
void connectToWiFi() {
    Serial.print("Wi-Fi");
    WiFi.mode(WIFI_STA);
    WiFi.begin(WIFI_SSID, WIFI_PASSWORD);

    int attempts = 0;
    while (WiFi.status() != WL_CONNECTED && attempts < 40) {
        delay(500);
        Serial.print(".");
        attempts++;
    }

    if (WiFi.status() == WL_CONNECTED) {
        Serial.print(" IP: ");
        Serial.println(WiFi.localIP());
    } else {
        Serial.println(" connection failed");
    }
}

// ═══════════════════════════════════════════════════════════
//                   ЧТЕНИЕ ДАТЧИКОВ
// ═══════════════════════════════════════════════════════════
void readSensors() {
    float t = dht.readTemperature();
    float h = dht.readHumidity();
    sensorValid = !isnan(t) && !isnan(h);
    if (sensorValid) {
        hasSensorReading = true;
        temp = t;
        humidity = h;
    }

    // Короткий лог
    if (isDrying) {
        // (в процессе сушки печатается из manageDrying)
    } else {
        Serial.printf("IDLE %lus | T=%.1f C | H=%.1f%%\n",
                      millis() / 1000, temp, humidity);
    }
}

// ═══════════════════════════════════════════════════════════
//      ЛОКАЛЬНЫЙ RFID — ЕСЛИ МЕТКУ ПРИЛОЖИЛИ НАПРЯМУЮ
// ═══════════════════════════════════════════════════════════
void checkRFID() {
    if (!mfrc522.PICC_IsNewCardPresent()) return;
    if (!mfrc522.PICC_ReadCardSerial())   return;

    String uid = "";
    for (byte i = 0; i < mfrc522.uid.size; i++) {
        if (mfrc522.uid.uidByte[i] < 0x10) uid += "0";
        uid += String(mfrc522.uid.uidByte[i], HEX);
    }
    uid.toUpperCase();

    mfrc522.PICC_HaltA();
    mfrc522.PCD_StopCrypto1();
    if (uid == lastRfidUID) return;

    // Подтверждение регистрации обязательно до включения реле.
    umbrellaVerified = false;
    currentUmbrellaID = "";
    if (!verifyUmbrella(uid)) {
        Serial.println("RFID not verified by server; start blocked");
        return;
    }
    currentUmbrellaID = uid;
    umbrellaVerified = true;
    lastRfidUID = uid;
    Serial.print("RFID found in database: ");
    Serial.println(uid);

    if (!sensorValid) {
        Serial.println("Sensor error; start blocked");
    } else if (humidity > HUMIDITY_WET) {
        Serial.println("Umbrella wet; starting drying");
        startDrying();
    } else if (humidity < HUMIDITY_DRY) {
        Serial.println("Umbrella already dry; drying not needed");
    } else {
        Serial.println("Humidity normal; drying not needed");
    }

    sendStatus();
    delay(1500);
}

// ═══════════════════════════════════════════════════════════
//                    ЗАПУСК СУШКИ
// ═══════════════════════════════════════════════════════════
void startDrying() {
    if (!sensorValid || !umbrellaVerified || currentUmbrellaID.length() == 0) return;
    wasInterrupted = false;
    isDrying = true;
    dryingStartTime = millis();
    lastReportedTime = 0;

    digitalWrite(RELAY_HEATER, temp < MAX_TEMP ? HIGH : LOW);
    digitalWrite(RELAY_FAN, HIGH);

    Serial.println("\nDRYING STARTED");
    Serial.println("Heater: controlled locally");
    Serial.println("Fan: ON\n");

    sendStatus();
}

// ═══════════════════════════════════════════════════════════
//                  ПРОЦЕСС СУШКИ
// ═══════════════════════════════════════════════════════════
void manageDrying() {
    unsigned long dryingTime = (millis() - dryingStartTime) / 1000;

    if (!sensorValid) {
        stopDrying(false);
        return;
    }

    // Защита от перегрева
    if (temp >= MAX_TEMP) {
        if (digitalRead(RELAY_HEATER) == HIGH) {
            Serial.println("Temperature limit reached; heater OFF");
            digitalWrite(RELAY_HEATER, LOW);
        }
    } else if (temp <= MAX_TEMP - 3 &&
               digitalRead(RELAY_HEATER) == LOW &&
               humidity > HUMIDITY_DRY) {
        Serial.println("Temperature normal; heater ON");
        digitalWrite(RELAY_HEATER, HIGH);
    }

    // Зонт высох
    if (humidity <= HUMIDITY_DRY && dryingTime > 10) {
        Serial.println("\n===========================================");
        Serial.printf("Umbrella dry after %lu s\n", dryingTime);
        Serial.println("===========================================");
        stopDrying(true);
        return;
    }

    // Таймаут
    if (dryingTime > DRYING_TIMEOUT / 1000) {
        Serial.println("\n===========================================");
        Serial.println("Drying timeout");
        Serial.println("===========================================");
        stopDrying(false);
        return;
    }

    // Лог каждые 10 сек
    if (dryingTime % 10 == 0 && dryingTime > 0 && dryingTime != lastReportedTime) {
        lastReportedTime = dryingTime;
        Serial.printf("DRYING %lus | T=%.1f C | H=%.1f%% | heater=%s\n",
                      dryingTime, temp, humidity,
                      digitalRead(RELAY_HEATER) ? "ON" : "OFF");
    }
}

// ═══════════════════════════════════════════════════════════
//                  ОСТАНОВКА СУШКИ
// ═══════════════════════════════════════════════════════════
void stopDrying(bool success) {
    digitalWrite(RELAY_HEATER, LOW);
    if (success) {
        // Неблокирующее остывание: датчики и телеметрия продолжают работать.
        isCooling = true;
        coolingStartTime = millis();
        sendStatus();
    } else {
        interruptDrying();
    }
}

void interruptDrying() {
    // Отключаем оба реле до любых сетевых запросов.
    String stoppedUID = currentUmbrellaID;
    wasInterrupted = true;
    finishDrying();
    // Та же метка не должна сразу повторно запускать остановленный цикл.
    lastRfidUID = stoppedUID;
}

void finishDrying() {
    digitalWrite(RELAY_HEATER, LOW);
    digitalWrite(RELAY_FAN, LOW);
    isDrying = false;
    isCooling = false;
    sendStatus();
    currentUmbrellaID = "";
    umbrellaVerified = false;
    lastReportedTime = 0;
    lastRfidUID = "";
}

// Сервер подтверждает только наличие RFID в БД, решение о сушке локальное.
bool verifyUmbrella(const String& uid) {
    StaticJsonDocument<256> request;
    request["uid"] = uid;
    String body;
    serializeJson(request, body);
    String response = sendToServer(body, false, RFID_CHECK_URL);
    if (response.length() == 0) return false;
    StaticJsonDocument<256> result;
    if (deserializeJson(result, response)) return false;
    return result["ok"].is<bool>() && result["ok"].as<bool>() &&
           result["registered"].is<bool>() && result["registered"].as<bool>();
}

// Arduino передаёт телеметрию и принимает только ручной запрос остановки.
void sendStatus() {
    if (!hasSensorReading) return;
    StaticJsonDocument<256> doc;
    doc["uid"] = currentUmbrellaID;
    doc["temp"] = temp;
    doc["humidity"] = humidity;
    doc["is_drying"] = isDrying;
    doc["stop_ack_id"] = stopAckID;
    if (wasInterrupted) doc["event"] = "stopped";
    String body;
    serializeJson(doc, body);
    String response = sendToServer(body, true, DRYER_URL);
    StaticJsonDocument<256> result;
    if (deserializeJson(result, response)) return;
    if (result["ok"] != true || result["stop_requested"] != true ||
        !result["stop_request_id"].is<unsigned long>()) return;
    unsigned long requestID = result["stop_request_id"].as<unsigned long>();
    if (requestID == 0 || requestID == stopAckID) return;
    stopAckID = requestID;
    // finishDrying отправит подтверждение с is_drying=false и stop_ack_id.
    interruptDrying();
}

// ═══════════════════════════════════════════════════════════
//      УНИВЕРСАЛЬНАЯ ОТПРАВКА POST JSON
//      silent = true — не логировать успешные запросы
// ═══════════════════════════════════════════════════════════
String sendToServer(const String& jsonBody, bool silent, const char* url) {
    if (WiFi.status() != WL_CONNECTED) {
        if (!silent) Serial.println("No Wi-Fi");
        return "";
    }

    HTTPClient http;
    http.setTimeout(3000);

    if (!http.begin(wifiClient, url)) {
        if (!silent) Serial.println("http.begin failed");
        return "";
    }

    http.addHeader("Content-Type", "application/json");
    http.addHeader("X-Device-Token", DEVICE_TOKEN);

    int code = http.POST(jsonBody);
    String response = "";

    if (code >= 200 && code < 300) {
        response = http.getString();
        if (!silent) {
            Serial.printf("HTTP %d response: %s\n", code, response.c_str());
        }
    } else {
        if (!silent) {
            Serial.printf("HTTP error: %s\n", http.errorToString(code).c_str());
        }
    }

    http.end();
    return response;
}

// ══════════════════════════════════════════════════���════════
//                КОМАНДЫ ЧЕРЕЗ SERIAL
// ═══════════════════════════════════════════════════════════
void handleSerialCommands() {
    char cmd = Serial.read();

    switch (cmd) {
        case 's':
            Serial.println("\nMANUAL START");
            if (!isDrying && umbrellaVerified) {
                startDrying();
            } else {
                Serial.println("Scan a registered RFID tag first; dryer must be idle");
            }
            break;

        case 'x':
            Serial.println("\nMANUAL STOP");
            if (isDrying) {
                interruptDrying();
            } else {
                Serial.println("Dryer is idle");
            }
            break;

        case 't':
            Serial.println("\nRELAY TEST (3 s each):");
            Serial.print("Heater... ");
            digitalWrite(RELAY_HEATER, HIGH); delay(3000); digitalWrite(RELAY_HEATER, LOW);
            Serial.println("OFF");
            Serial.print("Fan... ");
            digitalWrite(RELAY_FAN, HIGH); delay(3000); digitalWrite(RELAY_FAN, LOW);
            Serial.println("OFF");
            break;

        case 'h':
            humidity = 80.0;
            Serial.println("\nSimulate H=80% (wet)");
            break;

        case 'l':
            humidity = 30.0;
            Serial.println("\nSimulate H=30% (dry)");
            break;

        case 'r':
            lastRfidUID = "";
            Serial.println("\nRFID UID reset");
            break;

        case '?':
            Serial.println("\n=======================================");
            Serial.println("s - manual start");
            Serial.println("x - manual stop");
            Serial.println("t - relay test");
            Serial.println("h - simulate 80% humidity");
            Serial.println("l - simulate 30% humidity");
            Serial.println("r - reset UID");
            Serial.println("? - help");
            Serial.println("=======================================\n");
            break;
    }
}
