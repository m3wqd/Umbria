/* Umbria rental terminal: ESP32-WROVER-E / WROVER development board + RC522 + relay + DFPlayer.
 * POST /api/rent/card/ -> action, open_door, sound (inventory/urls.py).
 * Rental decisions belong to Django. This terminal only reads cards,
 * plays the selected track and pulses the lock relay when authorized.
 * Serial Monitor: 115200 baud. No dryer control is included here.
 */
#include <Arduino.h>
#include <WiFi.h>
#include <HTTPClient.h>
#include <ArduinoJson.h>
#include <SPI.h>
#include <MFRC522.h>
#include <DFRobotDFPlayerMini.h>

// Configure before upload. No trailing slash in SERVER_URL.
const char* WIFI_SSID = "mewqd";
const char* WIFI_PASSWORD = "tesper12";
const char* SERVER_URL = "http://83.141.95.60:8000";
const char* DEVICE_TOKEN = "BMSTU2026";

// WROVER: GPIO16/17 are reserved for PSRAM; do not wire peripherals there.
// RC522 SPI remapped: SCK=14, MISO=27, MOSI=13, SS=21, RST=22.
// UART2 is remapped to GPIO32/33. External JTAG must not use GPIO13/14.
constexpr uint8_t RFID_SCK = 14;
constexpr uint8_t RFID_MISO = 27;
constexpr uint8_t RFID_MOSI = 13;
constexpr uint8_t RFID_SS = 21;
constexpr uint8_t RFID_RST = 22;
constexpr uint8_t LOCK_PIN = 26;
constexpr bool LOCK_ACTIVE_LOW = true;
constexpr uint8_t MP3_RX = 32;       // ESP RX <- DFPlayer TX
constexpr uint8_t MP3_TX = 33;       // ESP TX -> DFPlayer RX (via 1k resistor)
static_assert(MP3_RX != 16 && MP3_RX != 17 && MP3_TX != 16 && MP3_TX != 17,
              "WROVER GPIO16/17 are reserved for PSRAM");
constexpr uint8_t MP3_VOLUME = 22;   // 0..30
constexpr bool ENABLE_MP3 = true;   // false if no player is connected
constexpr unsigned long OPEN_MS = 8000;
constexpr unsigned long CARD_COOLDOWN_MS = 5000;
constexpr unsigned long PRESENCE_POLL_MS = 150;
constexpr bool PERIODIC_STATUS = false; // use ? to request status without log flooding
// Server compares UserTag.pass_tag exactly. Default matches "93 94 31 30".
constexpr bool UID_WITH_SPACES = true;

MFRC522 rfid(RFID_SS, RFID_RST);
HardwareSerial mp3Serial(2);
DFRobotDFPlayerMini player;
WiFiClient client;
bool mp3Ready = false;
bool lockOpen = false;
bool rfidReady = false;
bool needsReconciliation = false;
bool awaitingUmbrella = false;
String returnSessionToken;
unsigned long returnStartedAt = 0;
unsigned long returnTimeoutMs = 120000;

void clearReturnSession() {
    awaitingUmbrella = false;
    returnSessionToken = "";
}

void expireReturnSession() {
    if (awaitingUmbrella && millis() - returnStartedAt >= returnTimeoutMs) {
        clearReturnSession();
        Serial.println("RETURN TIMEOUT: rental stays active; scan pass card again");
    }
}

unsigned long lastReaderErrorAt = 0;
String lastUid;
unsigned long openedAt = 0;
unsigned long lastPresencePoll = 0;
unsigned long lastCardAt = 0;
unsigned long lastStatusAt = 0;

void setLock(bool open) {
    const int level = (open != LOCK_ACTIVE_LOW) ? HIGH : LOW;
    digitalWrite(LOCK_PIN, level);
    if (lockOpen != open) {
        Serial.printf("LOCK -> %s | GPIO%u=%s\n", open ? "OPEN" : "CLOSED",
                      LOCK_PIN, level == LOW ? "LOW" : "HIGH");
    }
    lockOpen = open;
    if (open) openedAt = millis();
}

void updateLock() {
    if (lockOpen && millis() - openedAt >= OPEN_MS) setLock(false);
}

void playTrack(int track) {
    if (track < 1 || track > 5) return;
    Serial.printf("SOUND: /MP3/%04d.mp3\n", track);
    if (mp3Ready) player.playMp3Folder(track);
    else Serial.println("DFPlayer unavailable; sound skipped");
}

bool knownAction(const String& action) {
    return action == "take" || action == "return" || action == "wait_return" ||
           action == "ok" || action == "empty" || action == "error";
}

bool canUnlock(int httpCode, const String& action, bool serverOpen) {
    return httpCode >= 200 && httpCode < 300 && serverOpen &&
           (action == "take" || action == "return" || action == "wait_return");
}

void markUncertain(const char* reason) {
    setLock(false);
    needsReconciliation = true;
    clearReturnSession();
    Serial.printf("RESULT UNCERTAIN: %s\n", reason);
    Serial.println("No automatic retry: check active rentals in panel, then send r via Serial");
}

void rentByCard(const String& uid) {
    expireReturnSession();
    if (needsReconciliation || (lockOpen && !awaitingUmbrella)) return;
    if (WiFi.status() != WL_CONNECTED) {
        Serial.println("OFFLINE: card not sent; lock stays CLOSED; tap again after reconnect");
        return;
    }
    StaticJsonDocument<384> request;
    const bool confirmingReturn = awaitingUmbrella;
    const char* path = confirmingReturn ? "/api/rent/umbrella/" : "/api/rent/card/";
    if (confirmingReturn) {
        request["umbrella"] = uid;
        request["session_token"] = returnSessionToken;
    } else {
        request["card"] = uid;
        request["box_has_umbrella"] = true;
    }
    String body;
    serializeJson(request, body);

    HTTPClient http;
    http.setConnectTimeout(1500);
    http.setTimeout(2500);
    if (!http.begin(client, String(SERVER_URL) + path)) {
        Serial.println("HTTP begin failed; request not sent");
        return;
    }
    http.addHeader("Content-Type", "application/json");
    http.addHeader("X-Device-Token", DEVICE_TOKEN);
    Serial.printf("RFID %s: %s -> %s\n", confirmingReturn ? "UMBRELLA" : "PASS", uid.c_str(), path);
    // Exactly one POST. Retrying a successful-but-lost response can toggle
    // the current server from issue to return, or from return to issue.
    const int code = http.POST(body);
    const String response = code > 0 ? http.getString() : "";
    http.end();
    Serial.printf("HTTP %d\n", code);
    if (code == 500) Serial.println("SERVER ERROR: inspect Django traceback and apply migrations");
    if (code == 401) Serial.println("AUTH ERROR: DEVICE_TOKEN must match server ARDUINO_TOKEN");
    if (code <= 0 || code >= 500 || (code >= 300 && code < 400)) {
        markUncertain("network error, redirect or server failure");
        return;
    }

    StaticJsonDocument<2048> result;
    if (deserializeJson(result, response) || !result["action"].is<const char*>() ||
        !result["open_door"].is<bool>() || !result["sound"].is<int>()) {
        if (code >= 200 && code < 300) markUncertain("invalid server response");
        else Serial.println("Server rejected request; lock stays CLOSED");
        return;
    }
    const char* errorCode = result["error_code"] | "";
    if (errorCode[0]) Serial.printf("SERVER REJECTED: %s\n", errorCode);
    const String action = result["action"].as<const char*>();
    const bool serverOpen = result["open_door"].as<bool>();
    const int sound = result["sound"].as<int>();
    if (!knownAction(action) || sound < 0 || sound > 5) {
        if (code >= 200 && code < 300) markUncertain("unknown action or invalid sound");
        return;
    }
    Serial.printf("SERVER action=%s open_door=%s sound=%d umbrella=%s\n",
                  action.c_str(), serverOpen ? "true" : "false", sound,
                  result["umbrella"] | "");
    if (code >= 200 && code < 300 && action == "wait_return") {
        const char* token = result["session_token"] | "";
        const int expires = result["expires_in"] | 0;
        if (!token[0] || expires <= 0 || expires > 120) {
            markUncertain("return session missing or invalid");
            return;
        }
        returnSessionToken = token;
        returnStartedAt = millis();
        returnTimeoutMs = static_cast<unsigned long>(expires) * 1000UL;
        awaitingUmbrella = true;
        Serial.printf("RETURN WAIT: remove pass, then scan umbrella %s within %d seconds\n",
                      result["umbrella"] | "", expires);
        Serial.println("Rental remains ACTIVE until the matching umbrella is confirmed");
    } else if ((code >= 200 && code < 300 && (action == "return" || action == "take")) ||
               result["return_session_expired"] == true) {
        clearReturnSession();
    }
    // Do not print the server's Cyrillic message: keep UART logs ASCII.
    if (canUnlock(code, action, serverOpen)) {
        setLock(true);
    } else {
        setLock(false);
        if (code >= 200 && code < 300 &&
            (serverOpen || action == "take" || action == "return" || action == "wait_return")) {
            markUncertain("inconsistent door authorization");
            return;
        }
    }
    playTrack(sound);  // Also plays server errors (e.g. unknown card = track 4).
}

String readUid() {
    String uid;
    for (byte i = 0; i < rfid.uid.size; ++i) {
        if (UID_WITH_SPACES && i) uid += ' ';
        if (rfid.uid.uidByte[i] < 0x10) uid += '0';
        uid += String(rfid.uid.uidByte[i], HEX);
    }
    uid.toUpperCase();
    return uid;
}

void initRfid(bool recovering) {
    rfid.PCD_StopCrypto1();
    pinMode(RFID_RST, OUTPUT);
    digitalWrite(RFID_RST, LOW);
    delay(2);
    digitalWrite(RFID_RST, HIGH);
    delay(50);
    rfid.PCD_Init();
    delay(10);
    const byte version = rfid.PCD_ReadRegister(MFRC522::VersionReg);
    rfidReady = version != 0x00 && version != 0xFF;
    Serial.printf("RFID %s: version=0x%02X ready=%s\n",
                  recovering ? "MANUAL RESET" : "INIT", version, rfidReady ? "yes" : "no");
    if (recovering) Serial.println("Remove card before reset; then tap it again");
}

void readerError(const char* reason) {
    if (millis() - lastReaderErrorAt < 3000) return;
    lastReaderErrorAt = millis();
    Serial.printf("RFID ERROR: %s; no request sent, no automatic reset\n", reason);
}

void scanCard() {
    if (!rfidReady || needsReconciliation || (lockOpen && !awaitingUmbrella)) return;
    if (millis() - lastPresencePoll < PRESENCE_POLL_MS) return;
    lastPresencePoll = millis();
    // Standard MFRC522 REQA -> SELECT -> HALT. A halted, held card ignores
    // REQA; removing/re-presenting it makes the same UID readable again.
    // Do not repeatedly wake or reset it: that defeats held-card suppression.
    if (!rfid.PICC_IsNewCardPresent()) return;
    if (!rfid.PICC_ReadCardSerial()) {
        readerError("UID read failed");
        return;
    }
    const String uid = readUid();
    const MFRC522::StatusCode halted = rfid.PICC_HaltA();
    rfid.PCD_StopCrypto1();
    if (halted != MFRC522::STATUS_OK) {
        readerError("card halt failed");
        return;
    }
    if (uid == lastUid && millis() - lastCardAt < CARD_COOLDOWN_MS) {
        Serial.println("RFID COOLDOWN: remove card; tap after 5 seconds");
        return;
    }
    lastUid = uid;
    lastCardAt = millis();
    Serial.printf("RFID ACCEPTED: %s\n", uid.c_str());
    rentByCard(uid);
    Serial.println(awaitingUmbrella ? "NEXT: remove pass and scan umbrella tag" : "NEXT: remove tag before next tap");
}

void printStatus() {
    Serial.printf("RETURN state=%s\n", awaitingUmbrella ? "WAIT_UMBRELLA (rental active)" : "NONE");
    if (!rfidReady) Serial.println("RFID BLOCKED: check wiring/power; remove card and send i for manual reset");
    else if (needsReconciliation) Serial.println("RFID BLOCKED: check rental in DB, then send r");
    else if (lockOpen && !awaitingUmbrella) Serial.println("RFID WAIT: lock is open; closes automatically after 8 seconds");
    else Serial.println("RFID READY: waiting for next tap");
    Serial.printf("WiFi=%s RFID=%s DFPlayer=%s lock=%s reconcile=%s\n",
                  WiFi.status() == WL_CONNECTED ? "OK" : "OFFLINE",
                  rfidReady ? "OK" : "ERROR", mp3Ready ? "OK" : "OFF",
                  lockOpen ? "OPEN" : "CLOSED",
                  needsReconciliation ? "REQUIRED" : "no");
}

void handleSerial() {
    while (Serial.available()) {
        const char command = Serial.read();
        if (command == 'c') setLock(false);
        else if (command == 'r') {
            needsReconciliation = false;
            clearReturnSession();
            initRfid(true);
            Serial.println("Operator cleared uncertainty; remove card and tap again");
        } else if (command == 'i') {
            initRfid(true);
        } else if (command == '?') {
            Serial.println("c=close lock; i=reset RFID; r=resume after checking DB; ?=status");
            printStatus();
        }
    }
}

void setup() {
    digitalWrite(LOCK_PIN, LOCK_ACTIVE_LOW ? HIGH : LOW);
    pinMode(LOCK_PIN, OUTPUT);
    Serial.begin(115200);
    Serial.println("\nUMBRIA ESP32-WROVER-E RENT | one card reader | lock relay + DFPlayer");
    SPI.begin(RFID_SCK, RFID_MISO, RFID_MOSI, RFID_SS);
    initRfid(false);
    if (ENABLE_MP3) {
        mp3Serial.begin(9600, SERIAL_8N1, MP3_RX, MP3_TX);
        mp3Ready = player.begin(mp3Serial);
        if (mp3Ready) player.volume(MP3_VOLUME);
        else Serial.println("DFPlayer not detected; check SD card, power and UART wiring");
    }
    WiFi.persistent(false);
    WiFi.mode(WIFI_STA);
    WiFi.setAutoReconnect(true);
    WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
    printStatus();
}

void loop() {
    expireReturnSession();
    updateLock();
    handleSerial();
    scanCard();
    updateLock();
    if (PERIODIC_STATUS && millis() - lastStatusAt >= 5000) {
        lastStatusAt = millis();
        printStatus();
    }
    delay(10);
}
