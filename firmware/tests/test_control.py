"""Run the sketch's actual control functions on a host with stubbed GPIO."""
import pathlib
import shutil
import subprocess
import tempfile
import unittest

SKETCH = pathlib.Path(__file__).resolve().parents[1] / "umbria_dryer_esp8266" / "umbria_dryer_esp8266.ino"


def extract_function(source, name):
    start = source.index("void " + name + "(")
    end = source.index("{", start) + 1
    depth = 1
    while depth:
        if source[end] == "{":
            depth += 1
        elif source[end] == "}":
            depth -= 1
        end += 1
    return source[start:end]


@unittest.skipUnless(shutil.which("g++"), "g++ is required for host firmware tests")
class DryerControlTests(unittest.TestCase):
    def test_automatic_start_thresholds_and_stop_latch(self):
        source = SKETCH.read_text()
        constants = source[source.index("constexpr uint8_t HEATER_PIN"):source.index("enum class Mode")]
        harness = r'''
#include <cassert>
#include <cstdint>
#include <string>
const int LOW=0, HIGH=1;
enum class Mode { Idle, Drying };
Mode mode=Mode::Idle;
bool stopLatched=false, sensorValid=true, heaterOn=false, fanOn=false, telemetryDirty=false;
float temperature=25, humidity=60;
unsigned long now=0, cycleStarted=0;
unsigned long millis() { return now; }
int pins[17]={};
void digitalWrite(int pin,int value) { pins[pin]=value; }
struct Logger {
    template<typename... T> void printf(T...) {}
    template<typename... T> void println(T...) {}
} Serial;
const char* eventName="status";
void printStatus() {}
'''
        harness += constants + "\n" + "\n".join(
            extract_function(source, name)
            for name in ["relays", "stopCycle", "controlDryer"]
        )
        # There is deliberately no RFID, UID, Wi-Fi or server in this harness.
        harness += r'''
void prepare(float h,float t) {
    mode=Mode::Idle;stopLatched=false;sensorValid=true;
    humidity=h;temperature=t;now=0;relays(false);
}
int main() {
    prepare(45,25);controlDryer();assert(mode==Mode::Idle && !heaterOn && !fanOn);
    prepare(44.9,25);controlDryer();assert(mode==Mode::Idle);
    prepare(45.1,45);controlDryer();assert(mode==Mode::Drying && heaterOn && fanOn);
    assert(pins[HEATER_PIN]==LOW && pins[FAN_PIN]==LOW);
    temperature=45.1;controlDryer();assert(mode==Mode::Idle && stopLatched);
    assert(pins[HEATER_PIN]==HIGH && pins[FAN_PIN]==HIGH);
    temperature=25;controlDryer();assert(mode==Mode::Idle);
    stopLatched=false;controlDryer();assert(mode==Mode::Drying);
    prepare(60,46);controlDryer();assert(mode==Mode::Idle);
    prepare(60,25);sensorValid=false;controlDryer();assert(mode==Mode::Idle);
    prepare(60,25);controlDryer();sensorValid=false;controlDryer();assert(mode==Mode::Idle && !heaterOn && !fanOn);
    prepare(60,25);controlDryer();now=MAX_DRYING_MS;controlDryer();assert(mode==Mode::Idle && stopLatched);
    prepare(60,25);controlDryer();stopCycle(false,"operator stop");controlDryer();assert(mode==Mode::Idle && !heaterOn && !fanOn);
    prepare(60,25);controlDryer();humidity=45;controlDryer();assert(mode==Mode::Idle && !heaterOn && !fanOn && !stopLatched);
    assert(pins[HEATER_PIN]==HIGH && pins[FAN_PIN]==HIGH);
    assert(std::string(eventName)=="finished");
    humidity=46;controlDryer();assert(mode==Mode::Drying);
    // Every combination and successive control update keeps both relays together.
    for (float h : {40.0f,45.0f,46.0f,80.0f}) {
        for (float t : {25.0f,45.0f,46.0f}) {
            prepare(h,t);
            for (int i=0;i<4;++i) {
                controlDryer();
                assert(heaterOn==fanOn);
                assert(pins[HEATER_PIN]==pins[FAN_PIN]);
                now+=2000;
            }
        }
    }
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            cpp = pathlib.Path(tmp) / "control.cpp"
            binary = pathlib.Path(tmp) / "control"
            cpp.write_text(harness)
            subprocess.run(["g++", "-std=c++11", str(cpp), "-o", str(binary)], check=True)
            subprocess.run([str(binary)], check=True)


if __name__ == "__main__":
    unittest.main()
