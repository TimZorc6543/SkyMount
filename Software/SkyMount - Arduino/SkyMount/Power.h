#pragma once
#include <Arduino.h>
// Optional TMC2209 UART. All values are explicit opt-ins. See POWER.md.
// Addresses and resistors below are examples, not measurements.
namespace Power {
constexpr bool PROBE_ONLY = false; // read-only address scan over Serial1, output via USB
constexpr bool UART_ENABLED = false;
constexpr bool RELEASE_DEC_WHILE_TRACKING = true;
constexpr bool DIM_LEDS = true;
constexpr bool BEEP = true;
constexpr uint8_t address[2] = {0, 1};
constexpr int senseMilliOhm[2] = {110, 110};
constexpr int maxRmsMA[2] = {
    900, 900}; // conservative software ceilings, verify on the actual hardware
constexpr int slewMA[2] = {800, 800};
constexpr int trackMA[2] = {550, 400};
constexpr int idleMA[2] = {450, 450};
constexpr int en[2] = {10, 13};
enum Mode { HOLD, MOVE, FOLLOW };
int actual[2] = {0, 0};
bool configured = false;
volatile bool released = false;

uint8_t crc(const uint8_t *p, int n) {
  uint8_t c = 0;
  while (n--) {
    uint8_t b = *p++;
    for (int i = 0; i < 8; i++) {
      bool bit = ((c >> 7) ^ (b & 1));
      c <<= 1;
      if (bit)
        c ^= 7;
      b >>= 1;
    }
  }
  return c;
}
void transmit(uint8_t *buf, int n) {
  for (int discard = 0; discard < 128 && Serial1.available(); discard++)
    Serial1.read();
  buf[n - 1] = crc(buf, n - 1);
  Serial1.write(buf, n);
  Serial1.flush();
}
bool readAt(uint8_t addr, uint8_t reg, uint32_t &v) {
  uint8_t q[4] = {5, addr, reg, 0};
  transmit(q, 4);
  uint8_t buf[8] = {};
  uint32_t t = micros();
  while (uint32_t(micros() - t) < 8000) {
    if (!Serial1.available())
      continue;
    memmove(buf, buf + 1, 7);
    buf[7] = Serial1.read();
    if (buf[0] == 5 && buf[1] == 255 && buf[2] == reg &&
        crc(buf, 7) == buf[7]) {
      v = 0;
      for (int j = 3; j < 7; j++)
        v = (v << 8) | buf[j];
      return true;
    }
  }
  return false;
}
bool readReg(int i, uint8_t reg, uint32_t &v) {
  return readAt(address[i], reg, v);
}
void probe() {
  Serial1.begin(115200);
  for (;;) {
    Serial.println("Read-only TMC2209 scan. Drivers disabled.");
    for (int addr = 0; addr < 4; addr++) {
      uint32_t io;
      Serial.print("Address ");
      Serial.print(addr);
      if (readAt(addr, 6, io) && (io >> 24) == 0x21)
        Serial.println("  TMC2209 replied");
      else
        Serial.println("  no valid reply");
    }
    delay(2500);
  }
}
bool writeReg(int i, uint8_t reg, uint32_t v) {
  uint32_t before, after;
  if (!readReg(i, 2, before))
    return false;
  uint8_t q[8] = {5,
                  address[i],
                  uint8_t(reg | 128),
                  uint8_t(v >> 24),
                  uint8_t(v >> 16),
                  uint8_t(v >> 8),
                  uint8_t(v),
                  0};
  transmit(q, 8);
  delayMicroseconds(120);
  return readReg(i, 2, after) && uint8_t(after - before) == 1;
}
// External sense resistors, internal reference, VSENSE=0. Round down.
int code(int i, int ma) {
  if (ma <= 0 || ma > maxRmsMA[i] || maxRmsMA[i] > 2000 ||
      senseMilliOhm[i] < 20 || senseMilliOhm[i] > 500)
    return -1;
  int cs =
      int(ma * 32.0 * 1.41421356237 * (senseMilliOhm[i] + 20) / 325000.0) - 1;
  return cs >= 0 && cs <= 31 ? cs : -1;
}
bool current(int i, int ma) {
  int cs = code(i, ma);
  if (cs < 0 || !writeReg(i, 0x10, (4UL << 16) | (cs << 8) | cs))
    return false;
  actual[i] = int((cs + 1) * 325000.0 /
                      (32.0 * 1.41421356237 * (senseMilliOhm[i] + 20)) +
                  .5);
  return true;
}
bool begin() {
  if (!UART_ENABLED)
    return true;
  if (address[0] == address[1] || address[0] > 3 || address[1] > 3)
    return false;
  Serial1.begin(115200);
  uint32_t conf[2], chop[2], io;
  for (int i = 0; i < 2; i++) {
    if (code(i, idleMA[i]) < 0 || code(i, slewMA[i]) < 0 ||
        code(i, trackMA[i]) < 0)
      return false;
    if (!readReg(i, 6, io) || (io >> 24) != 0x21 || !readReg(i, 0, conf[i]) ||
        !readReg(i, 0x6C, chop[i]) || (conf[i] & 2))
      return false;
  }
  for (int i = 0; i < 2; i++) {
    // Pin selection for UART addresses can change hardware microstepping.
    // Force MRES=5 (1/8), GCONF.mstep_reg_select=1 for the original gearing.
    if (!current(i, idleMA[i]) ||
        !writeReg(i, 0x6C,
                  (chop[i] & ~((1UL << 17) | (15UL << 24))) | (5UL << 24)) ||
        !writeReg(i, 0, (conf[i] | 192UL) & ~1UL))
      return false;
  }
  configured = true;
  return true;
}
bool apply(Mode m) {
  if (UART_ENABLED) {
    const int *p = m == MOVE ? slewMA : (m == FOLLOW ? trackMA : idleMA);
    for (int i = 0; i < 2; i++)
      if (!configured || !current(i, p[i]))
        return false;
  }
  released = (m == FOLLOW && RELEASE_DEC_WHILE_TRACKING);

  if (m == HOLD) {
    // Both motors disabled
    digitalWrite(en[0], HIGH);
    digitalWrite(en[1], HIGH);
  }
  else if (m == MOVE) {
    // Both motors enabled
    digitalWrite(en[0], LOW);
    digitalWrite(en[1], LOW);
  }
  else if (m == FOLLOW) {
    // RA enabled, DEC optionally disabled
    digitalWrite(en[0], LOW);
    digitalWrite(en[1], released ? HIGH : LOW);
  }

  return true;
}
void disable() {
  digitalWrite(en[0], HIGH);
  digitalWrite(en[1], HIGH);
  released = false;
}
} // namespace Power
