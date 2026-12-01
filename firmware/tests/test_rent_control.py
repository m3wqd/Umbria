"""Host checks of actual ESP32 lock authorization and pulse functions."""
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest

SKETCH = pathlib.Path(__file__).resolve().parents[1] / "umbria_rent_esp32" / "umbria_rent_esp32.ino"


def extract(source, return_type, name):
    start = source.index(return_type + " " + name + "(")
    end = source.index("{", start) + 1
    depth = 1
    while depth:
        if source[end] == "{":
            depth += 1
        elif source[end] == "}":
            depth -= 1
        end += 1
    return source[start:end]


@unittest.skipUnless(shutil.which("g++"), "g++ required")
class RentLockTests(unittest.TestCase):
    sketch = SKETCH

    def test_authorization_lock_timer_and_uncertain_result(self):
        source = self.sketch.read_text()
        harness = r'''
#include <cassert>
#include <string>
#include <climits>
using String=std::string;
const int HIGH=1, LOW=0;
const unsigned long OPEN_MS=8000;
bool LOCK_ACTIVE_LOW=true,lockOpen=false,needsReconciliation=false;
unsigned long now=0,openedAt=0;
int pinLevel=HIGH;
unsigned long millis(){return now;}
void digitalWrite(int,int level){pinLevel=level;}
struct Logger{template<typename... T> void printf(T...){} template<typename... T> void println(T...){} } Serial;
void clearReturnSession() {}
'''
        pin = re.search(r"constexpr uint8_t (RELAY_PIN|LOCK_PIN) = (\d+);", source)
        self.assertIsNotNone(pin)
        harness += f"\nconst int {pin.group(1)}={pin.group(2)};\n"
        harness += "\n".join(extract(source, t, n) for t, n in [
            ("void", "setLock"), ("void", "updateLock"),
            ("bool", "knownAction"), ("bool", "canUnlock"), ("void", "markUncertain"),
        ])
        harness += r'''
int main(){
    for(int code : {200,201,400,401,404,500,-1}) {
        for(const char* a : {"take","return","wait_return","error","empty","ok","unknown"}) {
            const bool authorized=code>=200 && code<300 &&
                (std::string(a)=="take" || std::string(a)=="return" || std::string(a)=="wait_return");
            assert(canUnlock(code,a,true)==authorized);
            assert(!canUnlock(code,a,false));
        }
    }
    assert(!knownAction("unknown") && knownAction("wait_return"));
    setLock(false);assert(!lockOpen && pinLevel==HIGH);
    now=100;setLock(true);assert(lockOpen && pinLevel==LOW);
    now=100+OPEN_MS-1;updateLock();assert(lockOpen);
    now=100+OPEN_MS;updateLock();assert(!lockOpen && pinLevel==HIGH);
    now=ULONG_MAX-100;setLock(true);now=openedAt+OPEN_MS;updateLock();assert(!lockOpen);
    setLock(true);markUncertain("lost response");assert(!lockOpen && needsReconciliation && pinLevel==HIGH);
    LOCK_ACTIVE_LOW=false;setLock(true);assert(pinLevel==HIGH);
    setLock(false);assert(pinLevel==LOW);
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            cpp = pathlib.Path(tmp) / "lock.cpp"
            binary = pathlib.Path(tmp) / "lock"
            cpp.write_text(harness)
            subprocess.run(["g++", "-std=c++11", str(cpp), "-o", str(binary)], check=True)
            subprocess.run([str(binary)], check=True)


    def test_pending_return_expires_and_can_be_cleared(self):
        source = self.sketch.read_text()
        harness = r'''
#include <cassert>
#include <string>
using String=std::string;
bool awaitingUmbrella=true;
String returnSessionToken="token";
unsigned long now=1000,returnStartedAt=1000,returnTimeoutMs=120000;
unsigned long millis(){return now;}
struct Logger{template<typename... T> void println(T...){} } Serial;
'''
        harness += extract(source, "void", "clearReturnSession") + extract(source, "void", "expireReturnSession")
        harness += r'''
int main(){
    now=120999;expireReturnSession();assert(awaitingUmbrella && returnSessionToken=="token");
    now=121000;expireReturnSession();assert(!awaitingUmbrella && returnSessionToken.empty());
    awaitingUmbrella=true;returnSessionToken="new";clearReturnSession();assert(!awaitingUmbrella && returnSessionToken.empty());
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            cpp = pathlib.Path(tmp) / "return_timeout.cpp"
            binary = pathlib.Path(tmp) / "return_timeout"
            cpp.write_text(harness)
            subprocess.run(["g++", "-std=c++11", str(cpp), "-o", str(binary)], check=True)
            subprocess.run([str(binary)], check=True)

    def test_held_card_is_submitted_once_until_removed(self):
        source = self.sketch.read_text()
        harness = r'''
#include <cassert>
#include <string>
#include <cstdint>
using String=std::string;
using byte=uint8_t;
unsigned long now=10000,lastPresencePoll=0,lastCardAt=0;
const unsigned long PRESENCE_POLL_MS=150,CARD_COOLDOWN_MS=5000;
const uint8_t ABSENT_SAMPLES=4;
unsigned long millis(){return now;}
bool waitingForRemoval=false,lockOpen=false,needsReconciliation=false,rfidReady=true,awaitingUmbrella=false;
uint8_t absentSamples=0;
String lastUid;
int requests=0;
struct Logger{template<typename... T> void println(T...){} } Serial;
struct MFRC522 {
    enum StatusCode {STATUS_OK,STATUS_COLLISION,STATUS_TIMEOUT,STATUS_ERROR};
    bool present=true,error=false;
    StatusCode PICC_WakeupA(byte*,byte*) {return error ? STATUS_ERROR : (present ? STATUS_OK : STATUS_TIMEOUT);}
    bool PICC_IsNewCardPresent(){return present;}
    bool PICC_ReadCardSerial(){return present;}
    void PICC_HaltA(){}
    void PCD_StopCrypto1(){}
} rfid;
String readUid(){return "93 94 31 30";}
void rentByCard(const String&){++requests;}
'''
        harness += extract(source, "void", "checkRemoval") + extract(source, "void", "scanCard")
        harness += r'''
int main(){
    scanCard();assert(requests==1 && waitingForRemoval);
    for(int i=0;i<100;++i){now+=150;scanCard();}assert(requests==1);
    rfid.present=false;rfid.error=true;
    for(int i=0;i<10;++i){now+=150;scanCard();}assert(waitingForRemoval);
    rfid.error=false;
    for(int i=0;i<4;++i){now+=150;scanCard();}assert(!waitingForRemoval);
    rfid.present=true;scanCard();assert(requests==2);
    rfid.present=false;
    for(int i=0;i<4;++i){now+=150;scanCard();}
    now+=5000;rfid.present=true;lockOpen=true;scanCard();assert(requests==2);
    lockOpen=false;needsReconciliation=true;scanCard();assert(requests==2);
    needsReconciliation=false;scanCard();assert(requests==3);
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            cpp = pathlib.Path(tmp) / "reader.cpp"
            binary = pathlib.Path(tmp) / "reader"
            cpp.write_text(harness)
            subprocess.run(["g++", "-std=c++11", str(cpp), "-o", str(binary)], check=True)
            subprocess.run([str(binary)], check=True)


class WroverRentLockTests(RentLockTests):
    sketch = SKETCH.parent.parent / "umbria_rent_esp32_wrover_e" / "umbria_rent_esp32_wrover_e.ino"

    def test_held_card_is_submitted_once_until_removed(self):
        source = self.sketch.read_text()
        harness = r'''
#include <cassert>
#include <string>
#include <cstdint>
using String=std::string;using byte=uint8_t;
unsigned long now=10000,lastPresencePoll=0,lastCardAt=0,lastReaderInit=0;
const unsigned long PRESENCE_POLL_MS=150,CARD_COOLDOWN_MS=5000,READER_RETRY_MS=2000;
const uint8_t ABSENT_SAMPLES=4,MAX_READER_ERRORS=3;
unsigned long millis(){return now;}
void delay(unsigned long ms){now+=ms;}
const int RFID_RST=22,OUTPUT=1,LOW=0,HIGH=1;
void pinMode(int,int){}
void digitalWrite(int,int){}
bool waitingForRemoval=false,lockOpen=false,needsReconciliation=false,rfidReady=true,awaitingUmbrella=false;
uint8_t absentSamples=0,readerErrors=0;
String lastUid;
int requests=0;
struct Logger{template<typename... T> void println(T...){} template<typename... T> void printf(T...){} } Serial;
struct MFRC522 {
    enum StatusCode {STATUS_OK,STATUS_COLLISION,STATUS_TIMEOUT,STATUS_ERROR};
    enum {VersionReg=1};
    bool present=true,error=false,selectionFails=false,responsive=true;
    int initializations=0;
    byte PCD_ReadRegister(byte){return responsive ? 0x92 : 0xFF;}
    void PCD_Init(){++initializations;error=false;selectionFails=false;}
    StatusCode PICC_WakeupA(byte*,byte*){return error ? STATUS_ERROR : (present ? STATUS_OK : STATUS_TIMEOUT);}
    bool PICC_ReadCardSerial(){return present && !selectionFails;}
    void PICC_HaltA(){}
    void PCD_StopCrypto1(){}
} rfid;
String simulatedUid="93 94 31 30";
String readUid(){return simulatedUid;}
void rentByCard(const String&){++requests;}
'''
        harness += "\n".join(extract(source, "void", n) for n in ["initRfid", "readerError", "scanCard"])
        harness += r'''
void poll(int count){for(int i=0;i<count;++i){now+=PRESENCE_POLL_MS;scanCard();}}
void remove(){rfid.present=false;poll(4);assert(!waitingForRemoval);}
int main(){
    scanCard();assert(requests==1 && waitingForRemoval);
    poll(100);assert(requests==1); // Held card never toggles the rental.
    rfid.error=true;poll(3);assert(rfid.initializations==1 && waitingForRemoval && requests==1);
    poll(4);assert(requests==1); // Reader recovery does not bypass held-card latch.
    remove();rfid.present=true;poll(1);assert(requests==2); // Same UID can be returned.
    remove();now+=5000;rfid.present=true;lockOpen=true;poll(1);assert(requests==2);
    lockOpen=false;needsReconciliation=true;poll(1);assert(requests==2);
    needsReconciliation=false;poll(1);assert(requests==3);
    rfid.selectionFails=true;poll(3);assert(rfid.initializations==2 && waitingForRemoval && requests==3);
    remove();rfid.responsive=false;poll(3);assert(!rfidReady && waitingForRemoval);
    const int before=rfid.initializations;
    rfid.responsive=true;now+=READER_RETRY_MS;scanCard();assert(rfidReady && rfid.initializations==before+1);
    assert(waitingForRemoval && requests==3);
    remove();now+=5000;rfid.present=true;poll(1);assert(requests==4);
    remove();simulatedUid="09 FE 0C B4";lockOpen=true;awaitingUmbrella=true;rfid.present=true;poll(1);
    assert(requests==5 && waitingForRemoval);poll(10);assert(requests==5);
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            cpp = pathlib.Path(tmp) / "reader_recovery.cpp"
            binary = pathlib.Path(tmp) / "reader_recovery"
            cpp.write_text(harness)
            subprocess.run(["g++", "-std=c++11", str(cpp), "-o", str(binary)], check=True)
            subprocess.run([str(binary)], check=True)

    def test_wrover_gpio_map_avoids_psram_flash_and_boot_strapping_pins(self):
        source = self.sketch.read_text()
        names = ["RFID_SCK", "RFID_MISO", "RFID_MOSI", "RFID_SS", "RFID_RST", "LOCK_PIN", "MP3_RX", "MP3_TX"]
        pins = {name: int(re.search(r"constexpr uint8_t " + name + r" = (\d+);", source).group(1)) for name in names}
        self.assertEqual(pins["MP3_RX"], 32)
        self.assertEqual(pins["MP3_TX"], 33)
        self.assertEqual(len(set(pins.values())), len(pins))
        self.assertTrue(set(pins.values()).isdisjoint({0, 2, 5, 6, 7, 8, 9, 10, 11, 12, 15, 16, 17, 34, 35, 36, 39}))
        self.assertIn("mp3Serial.begin(9600, SERIAL_8N1, MP3_RX, MP3_TX)", source)
        self.assertIn("SPI.begin(RFID_SCK, RFID_MISO, RFID_MOSI, RFID_SS)", source)


@unittest.skipUnless(shutil.which("g++"), "g++ required")
class DevKitSoundTests(unittest.TestCase):
    def test_sound_commands_and_device_events(self):
        source = SKETCH.read_text()
        harness = r'''
#include <cassert>
#include <string>
#include <cstdint>
#include <cstdio>
#include <cstdarg>
const bool ENABLE_MP3=true;
const uint8_t DGPLAYER_VOL=30;
bool mp3Ready=false;
int lastSoundRequested=0,lastSoundSent=0;
const char* lastSoundEvent="none";
unsigned long millis(){return 100;}
std::string logs;
struct Logger {
    void printf(const char* format,...) {char b[1024];va_list a;va_start(a,format);vsnprintf(b,sizeof(b),format,a);va_end(a);logs+=b;}
    void println(const char* s){logs+=s;logs+='\n';}
} Serial;
enum {TimeOut,WrongStack,DFPlayerCardInserted,DFPlayerCardRemoved,DFPlayerCardOnline,DFPlayerPlayFinished,DFPlayerError};
enum {Busy=1,Sleeping,SerialWrongStack,CheckSumNotMatch,FileIndexOut,FileMismatch,Advertise};
struct Player {
    int calls=0,last=0,value=0;uint8_t type=0;bool event=false;
    void playMp3Folder(int track){++calls;last=track;}
    bool available(){return event;}
    uint8_t readType(){return type;}
    int read(){event=false;return value;}
} player;
'''
        harness += "\n".join(extract(source, t, n) for t, n in [
            ("const char*", "soundLabel"), ("void", "playTrack"),
            ("const char*", "playerErrorLabel"), ("void", "handlePlayerEvents"),
        ])
        harness += r'''
int main(){
    playTrack(1);assert(player.calls==0 && lastSoundSent==0);
    assert(logs.find("SOUND SKIPPED")!=std::string::npos);
    mp3Ready=true;logs.clear();playTrack(2);
    assert(player.calls==1 && player.last==2 && lastSoundSent==2);
    assert(logs.find("/MP3/0002.mp3")!=std::string::npos);
    assert(logs.find("Put umbrella into box")!=std::string::npos);
    assert(logs.find("volume=30")!=std::string::npos);
    playTrack(0);playTrack(-1);playTrack(6);assert(player.calls==1);
    player.event=true;player.type=DFPlayerPlayFinished;player.value=99;
    logs.clear();handlePlayerEvents();
    assert(logs.find("device_track=99")!=std::string::npos);
    assert(logs.find("last_sent=/MP3/0002.mp3")!=std::string::npos);
    assert(lastSoundSent==2 && player.calls==1);
    player.event=true;player.type=DFPlayerError;player.value=FileMismatch;
    logs.clear();handlePlayerEvents();assert(logs.find("File missing")!=std::string::npos);
    player.event=true;player.type=TimeOut;
    logs.clear();handlePlayerEvents();assert(logs.find("UART timeout")!=std::string::npos);
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            cpp = pathlib.Path(tmp) / "sound.cpp"
            binary = pathlib.Path(tmp) / "sound"
            cpp.write_text(harness)
            subprocess.run(["g++", "-std=c++11", str(cpp), "-o", str(binary)], check=True)
            subprocess.run([str(binary)], check=True)


if __name__ == "__main__":
    unittest.main()
