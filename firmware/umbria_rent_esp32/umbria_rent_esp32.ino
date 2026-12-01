/* Umbria rental terminal: classic ESP32 DevKit + RC522 + relay + DFPlayer.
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

constexpr uint8_t RFID_SCK = 18;
constexpr uint8_t RFID_MISO = 19;
constexpr uint8_t RFID_MOSI = 23;
constexpr uint8_t RFID_SS_PIN = 5;
constexpr uint8_t RFID_RST_PIN = 4;
// GPIO2 is a boot-strapping pin: relay input must not force it HIGH during upload.
constexpr uint8_t RELAY_PIN = 2;
constexpr bool LOCK_ACTIVE_LOW = true;
constexpr uint8_t DFPLAYER_RX = 16;       // ESP RX <- DFPlayer TX
constexpr uint8_t DFPLAYER_TX = 17;       // ESP TX -> DFPlayer RX (via 1k resistor)
constexpr uint8_t DGPLAYER_VOL = 30;   // 0..30
constexpr bool ENABLE_MP3 = true;   // false if no player is connected
constexpr unsigned long OPEN_MS = 8000;
constexpr unsigned long CARD_COOLDOWN_MS = 5000;
constexpr unsigned long PRESENCE_POLL_MS = 150;
constexpr uint8_t ABSENT_SAMPLES = 4;
// Server compares UserTag.pass_tag exactly. Default matches "93 94 31 30".
constexpr bool UID_WITH_SPACES = true;

MFRC522 rfid(RFID_SS_PIN, RFID_RST_PIN);
HardwareSerial mp3Serial(2);
DFRobotDFPlayerMini player;
WiFiClient client;
bool mp3Ready = false;
bool lockOpen = false;
bool rfidReady = false;
bool waitingForRemoval = false;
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

uint8_t absentSamples = 0;
String lastUid;
unsigned long openedAt = 0;
unsigned long lastPresencePoll = 0;
unsigned long lastCardAt = 0;
unsigned long lastStatusAt = 0;
int lastSoundRequested = 0;
int lastSoundSent = 0;
const char* lastSoundEvent = "none";

void setLock(bool open) {
    const int level = (open != LOCK_ACTIVE_LOW) ? HIGH : LOW;
    digitalWrite(RELAY_PIN, level);
    if (lockOpen != open) {
        Serial.printf("LOCK -> %s | GPIO%u=%s\n", open ? "OPEN" : "CLOSED",
                      RELAY_PIN, level == LOW ? "LOW" : "HIGH");
    }
    lockOpen = open;
    if (open) openedAt = millis();
}

void updateLock() {
    if (lockOpen && millis() - openedAt >= OPEN_MS) setLock(false);
}

const char* soundLabel(int track) {
    switch (track) {
        case 0: return "No sound";
        case 1: return "Take umbrella";
        case 2: return "Put umbrella into box";
        case 3: return "Umbrella returned";
        case 4: return "Card not registered";
        case 5: return "No available umbrellas / error";
        default: return "Unknown sound";
    }
}

void playTrack(int track) {
    lastSoundRequested = track;
    if (track == 0) {
        Serial.println("SOUND: no playback command (sound=0)");
        return;
    }
    if (track < 1 || track > 5) {
        Serial.printf("SOUND INVALID: track=%d\n", track);
        return;
    }
    Serial.printf("[%lu ms] SOUND REQUEST: /MP3/%04d.mp3 | %s | volume=%u\n",
                  millis(), track, soundLabel(track), DGPLAYER_VOL);
    if (!mp3Ready) {
        lastSoundEvent = "skipped: DFPlayer unavailable";
        Serial.println("SOUND SKIPPED: DFPlayer unavailable; check SD, power, RX/TX");
        return;
    }
    player.playMp3Folder(track);
    lastSoundSent = track;
    lastSoundEvent = "play command sent";
    Serial.printf("SOUND COMMAND SENT: /MP3/%04d.mp3 (not proof of audible playback)\n", track);
}

const char* playerErrorLabel(int error) {
    switch (error) {
        case Busy: return "SD card missing / player busy";
        case Sleeping: return "Player sleeping";
        case SerialWrongStack: return "Invalid UART packet";
        case CheckSumNotMatch: return "UART checksum mismatch";
        case FileIndexOut: return "Track index out of range";
        case FileMismatch: return "File missing or does not match";
        case Advertise: return "Advertisement command unavailable";
        default: return "Unknown player error";
    }
}

void handlePlayerEvents() {
    if (!ENABLE_MP3 || !player.available()) return;
    const uint8_t type = player.readType();
    const int value = player.read();
    switch (type) {
        case DFPlayerPlayFinished:
            lastSoundEvent = "device reported track finished";
            // Device track index can differ from the /MP3/nnnn.mp3 filename.
            Serial.printf("SOUND FINISHED: device_track=%d | last_sent=/MP3/%04d.mp3 | %s\n",
                          value, lastSoundSent, soundLabel(lastSoundSent));
            break;
        case DFPlayerError:
            lastSoundEvent = "player error";
            Serial.printf("SOUND ERROR: code=%d | %s | last_sent=/MP3/%04d.mp3\n",
                          value, playerErrorLabel(value), lastSoundSent);
            break;
        case TimeOut:
            lastSoundEvent = "UART timeout";
            Serial.println("SOUND ERROR: UART timeout; check DFPlayer power and RX/TX");
            break;
        case WrongStack:
            lastSoundEvent = "invalid UART response";
            Serial.println("SOUND ERROR: invalid UART response");
            break;
        case DFPlayerCardInserted:
            lastSoundEvent = "SD inserted";
            Serial.println("SOUND SD: inserted");
            break;
        case DFPlayerCardRemoved:
            lastSoundEvent = "SD removed";
            Serial.println("SOUND SD: removed");
            break;
        case DFPlayerCardOnline:
            lastSoundEvent = "SD online";
            Serial.println("SOUND SD: online");
            break;
        default:
            Serial.printf("SOUND EVENT: type=%u value=%d\n", type, value);
            break;
    }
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

void checkRemoval() {
    if (!waitingForRemoval || millis() - lastPresencePoll < PRESENCE_POLL_MS) return;
    lastPresencePoll = millis();
    byte atqa[2];
    byte size = sizeof(atqa);
    const MFRC522::StatusCode status = rfid.PICC_WakeupA(atqa, &size);
    if (status == MFRC522::STATUS_TIMEOUT) {
        if (++absentSamples >= ABSENT_SAMPLES) {
            waitingForRemoval = false;
            absentSamples = 0;
            Serial.println("Card removed; reader ready");
        }
    } else {
        // Communication errors are not proof of removal. Re-select and halt
        // a present card so it can be polled again without posting rent.
        absentSamples = 0;
        if (status == MFRC522::STATUS_OK || status == MFRC522::STATUS_COLLISION) {
            rfid.PICC_ReadCardSerial();
            rfid.PICC_HaltA();
            rfid.PCD_StopCrypto1();
        }
    }
}

void scanCard() {
    if (!rfidReady) return;
    checkRemoval();
    if (waitingForRemoval || (lockOpen && !awaitingUmbrella) || needsReconciliation) return;
    if (!rfid.PICC_IsNewCardPresent() || !rfid.PICC_ReadCardSerial()) return;
    const String uid = readUid();
    rfid.PICC_HaltA();
    rfid.PCD_StopCrypto1();
    waitingForRemoval = true;
    absentSamples = 0;
    if (uid == lastUid && millis() - lastCardAt < CARD_COOLDOWN_MS) {
        Serial.println("Repeated card ignored: cooldown");
        return;
    }
    lastUid = uid;
    lastCardAt = millis();
    rentByCard(uid);
}

void printStatus() {
    Serial.printf("RETURN state=%s\n", awaitingUmbrella ? "WAIT_UMBRELLA (rental active)" : "NONE");
    Serial.printf("SOUND STATUS: last_requested=%d last_sent=%d event=%s\n",
                  lastSoundRequested, lastSoundSent, lastSoundEvent);
    Serial.printf("WiFi=%s RFID=%s DFPlayer=%s lock=%s wait_removal=%s reconcile=%s\n",
                  WiFi.status() == WL_CONNECTED ? "OK" : "OFFLINE",
                  rfidReady ? "OK" : "ERROR", mp3Ready ? "OK" : "OFF",
                  lockOpen ? "OPEN" : "CLOSED", waitingForRemoval ? "yes" : "no",
                  needsReconciliation ? "REQUIRED" : "no");
}

void handleSerial() {
    while (Serial.available()) {
        const char command = Serial.read();
        if (command >= '1' && command <= '5') playTrack(command - '0');
        else if (command == 'c') setLock(false);
        else if (command == 'r') {
            needsReconciliation = false;
            clearReturnSession();
            Serial.println("Operator cleared uncertainty; remove card and tap again");
        } else if (command == '?') {
            Serial.println("1..5=test sound; c=close lock; r=resume after checking DB; ?=status");
            printStatus();
        }
    }
}

void setup() {
    digitalWrite(RELAY_PIN, LOCK_ACTIVE_LOW ? HIGH : LOW);
    pinMode(RELAY_PIN, OUTPUT);
    Serial.begin(115200);
    Serial.println("\nUMBRIA ESP32 RENT | one card reader | lock relay + DFPlayer");
    SPI.begin(RFID_SCK, RFID_MISO, RFID_MOSI, RFID_SS_PIN);
    rfid.PCD_Init();
    const byte version = rfid.PCD_ReadRegister(MFRC522::VersionReg);
    rfidReady = version != 0x00 && version != 0xFF;
    Serial.printf("RC522 version=0x%02X ready=%s\n", version, rfidReady ? "yes" : "no");
    if (ENABLE_MP3) {
        mp3Serial.begin(9600, SERIAL_8N1, DFPLAYER_RX, DFPLAYER_TX);
        mp3Ready = player.begin(mp3Serial);
        if (mp3Ready) {
            player.volume(DGPLAYER_VOL);
            Serial.printf("SOUND READY: volume=%u RX=%u TX=%u; send 1..5 to test\n",
                          DGPLAYER_VOL, DFPLAYER_RX, DFPLAYER_TX);
        }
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
    handlePlayerEvents();
    updateLock();
    handleSerial();
    scanCard();
    handlePlayerEvents();
    updateLock();
    if (millis() - lastStatusAt >= 5000) {
        lastStatusAt = millis();
        printStatus();
    }
    delay(10);
}
