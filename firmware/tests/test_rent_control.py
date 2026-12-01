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
bool waitingForRemoval=false,lockOpen=false,needsReconciliation=false,rfidReady=true;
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


if __name__ == "__main__":
    unittest.main()
