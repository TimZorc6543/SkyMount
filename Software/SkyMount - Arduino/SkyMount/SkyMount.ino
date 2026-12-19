#include "Network.h"
#include "Power.h"
#include <Arduino.h>
#include <FspTimer.h>
#include <WiFiS3.h>

constexpr int RS = 9, RD = 8, DS = 12, DD = 11;
constexpr long HZ = 24000, MAX_RATE = 6600, ACCEL = 1500;
constexpr uint32_t DAY_TICKS = 2067938172UL; // 86164.0905 * 24000
constexpr float LOW_V = 10.5f, HIGH_V = 13.05f, LOW_CLEAR_V = 10.9f;
WiFiServer server(5000);
WiFiClient client;
FspTimer timer, batteryTimer;
enum State {
  HOME_REQUIRED,
  IDLE,
  SLEW,
  TRACK,
  STOPPED,
  DONE,
  LIMIT,
  ESTOP,
  LINK_LOST,
  DRIVER,
  TIMER
};
const char *names[] = {"HOME_REQUIRED", "IDLE",    "SLEW",   "TRACK",
                       "STOPPED",       "DONE",    "LIMIT",  "ESTOP",
                       "LINK_LOST", "DRIVER", "TIMER"};
volatile State state = HOME_REQUIRED;
volatile long x = 0, y = 0;
volatile bool homed = false, needHold = false;
volatile uint32_t lastPing = 0, lastADC = 0;
long rx, ry, sx, sy, lx, ly, dx, dy, nx, ny, total, ax, ay, count;
uint32_t phase;
volatile uint32_t trackingTicks = 0;
uint32_t totalSeconds = 0;
// Opaque, bounded chart context. Never interpreted as a motion command.
char chart[385] = "-";
uint32_t clientSince = 0;
bool gotPing = false;
long speed2, divider;
bool braking, session = false;
volatile float volts = 0;
volatile int warning = 0; // -1 low, 0 normal, +1 high. Independent of motion.
int batteryStatus() {
  uint32_t sample = lastADC;
  return !sample || uint32_t(millis() - sample) > 500 ? 2 : warning;
}
char line[400];
int used = 0;
bool bad = false;

// Called in the timer or with interrupts masked. Keep holding torque on a
// software stop. Only a driver failure disables outputs here.
void trip(State reason) {
  if (state == TIMER || state == DRIVER)
    return;
  state = reason;
  homed = false;
  needHold = false;
  if (reason == DRIVER)
    Power::disable();
}
void finish(State result) {
  state = result;
  needHold = true;
  // EXOS holds mechanically with DEC off. Retain the pulse coordinates.
  // Any slip or manual movement still requires physical re-registration.
}
void pulse(bool ra, bool dec) {
  if (ra)
    digitalWrite(RS, HIGH);
  if (dec)
    digitalWrite(DS, HIGH);
  delayMicroseconds(5);
  if (ra)
    digitalWrite(RS, LOW);
  if (dec)
    digitalWrite(DS, LOW);
}
void tick(timer_callback_args_t *) {
  static unsigned watchdog = 0;
  if (++watchdog == 24) {
    watchdog = 0;
    if (state == SLEW && uint32_t(millis() - lastPing) > 1200)
      trip(LINK_LOST);
  }
  if (state == TRACK) {
    phase += 360UL * rx;
    if (phase >= DAY_TICKS) {
      phase -= DAY_TICKS;
      if (x >= lx) {
        finish(LIMIT);
        return;
      }
      pulse(true, false);
      x++;
      if (x >= lx) {
        finish(LIMIT);
        return;
      }
    }
    if (--trackingTicks == 0)
      finish(DONE);
    return;
  }
  if (state != SLEW)
    return;
  // One velocity for both axes. Units of 0.5 pulse/s, updated every ms.
  if (++divider == 24) {
    divider = 0;
    if (total - count < 30000 &&
        speed2 * speed2 >= 8L * ACCEL * (total - count))
      braking = true;
    speed2 += braking ? -3 : 3;
    if (speed2 > MAX_RATE * 2)
      speed2 = MAX_RATE * 2;
    if (speed2 < 80)
      speed2 = 80;
  }
  phase += speed2;
  if (phase < 2 * HZ)
    return;
  phase -= 2 * HZ;
  ax += nx;
  ay += ny;
  bool a = ax >= total, b = ay >= total;
  pulse(a, b);
  if (a) {
    ax -= total;
    x += dx;
  }
  if (b) {
    ay -= total;
    y += dy;
  }
  if (++count == total)
    finish(IDLE);
}
void alarm(State why) {
  noInterrupts();
  trip(why);
  interrupts();
}
// A slow WiFiS3 call must not starve voltage sampling. Motion IRQ has
// higher priority. Only the motion IRQ and main loop change the drive state.
void battery(timer_callback_args_t *) {
  static uint32_t sum=0;
  static int n=0;
  sum+=analogRead(A0);
  if(++n==10){
    float reading=(sum/10.0f)*5.0f*3.115f/16383.0f;
    volts = lastADC ? volts + 0.20f * (reading - volts) : reading;
    if (volts <= LOW_V) warning = -1;
    else if (volts >= HIGH_V) warning = 1;
    else if ((warning < 0) ||
             (warning > 0 && volts <= HIGH_V - 0.08f)) warning = 0;
    lastADC=millis();
    sum=0; n=0;
  }
}
void report() {
  char out[530];
  noInterrupts();
  State s=state;
  int warn=batteryStatus();
  long mv=long(volts*1000);
  long a=x,b=y;
  uint32_t left=s==TRACK?(trackingTicks+HZ-1)/HZ:0;
  interrupts();
  snprintf(out,sizeof(out),"SKY4 %s %ld %ld %ld %d %d %d %lu %lu %d %s\n",
    names[s],a,b,mv,Power::actual[0],Power::actual[1],
    int(Power::released),(unsigned long)totalSeconds,(unsigned long)left,warn,chart);
  client.print(out);
}
bool powerMode(Power::Mode mode) {
  if (!Power::apply(mode)) {
    alarm(DRIVER);
    return false;
  }
  if (state == DRIVER || state == TIMER) {
    Power::disable();
    return false;
  }
  return true;
}
// Shared by GoTo, Return home and the normal end of manual tracking.
void slewTo(long a, long b) {
    nx = labs(a - x);
    ny = labs(b - y);
    total = nx > ny ? nx : ny;
    if (!total) {
      noInterrupts();
      if (homed) finish(IDLE);
      interrupts();
      return;
    }
    if (!powerMode(Power::MOVE))
      return;
    dx = a >= x ? 1 : -1;
    dy = b >= y ? 1 : -1;
    digitalWrite(RD, dx * sx > 0);
    digitalWrite(DD, dy * sy > 0);
    phase = 0;
    ax = ay = count = divider = 0;
    speed2 = 80;
    braking = false;
    noInterrupts();
    if (homed)
      state = SLEW;
    interrupts();
 }
void command() {
  if (!strcmp(line, "P")) {
    lastPing = millis();
    gotPing=true;
    return;
  }
  if (!strcmp(line, "ESTOP")) {
    alarm(ESTOP);
    return;
  }
  if (!strcmp(line, "STOP")) {
    noInterrupts();
    bool stopping = state == TRACK && homed;
    if (stopping) {
      state = STOPPED;
      trackingTicks = 0;
    }
    interrupts();
    if (stopping) {
      if (!gotPing || uint32_t(millis()-lastPing)>1000)
        alarm(LINK_LOST);
      else
        slewTo(0,0);
    }
    return;
  }
  if (!strcmp(line, "RESET")) {
    if (state < ESTOP)
      return;

    if (state != DRIVER && state != TIMER) {
      homed = false;
      state = HOME_REQUIRED;
    }
    return;
  }
  if (!gotPing || needHold || state >= ESTOP || state == TRACK || state == SLEW ||
      millis() - lastPing > 1000) return;
  long a, b, c, d, e, f;
  char extra;
  if (sscanf(line, "HOME %ld %ld %ld %ld %ld %ld %c", &a, &b, &c, &d, &e, &f,
             &extra) == 6 &&
      a >= 100 && a <= 100000 && b >= 100 && b <= 100000 &&
      (c == 1 || c == -1) && (d == 1 || d == -1) && e >= 1 && e <= 90 &&
      f >= 1 && f <= 100) {
    if (!powerMode(Power::HOLD))
      return;
    noInterrupts();
    if (state < ESTOP) {
      totalSeconds=0;
      strcpy(chart,"-");
      rx = a;
      ry = b;
      sx = c;
      sy = d;
      lx = a * e;
      ly = b * f;
      x = y = 0;
      homed = true;
      state = IDLE;
    }
    interrupts();
    return;
  }
  if (!homed)
    return;
  if (sscanf(line, "G %ld %ld %c", &a, &b, &extra) == 2 && a >= -lx &&
      a <= lx && b >= -ly && b <= ly && labs(a - x) <= 90 * rx &&
      labs(b - y) <= 100 * ry) {
    slewTo(a,b);
    return;
  }
  if (!strncmp(line,"T ",2)) {
    char *tail;
    a=strtol(line+2,&tail,10);
    if(a<1 || a>720 || *tail!=' ' || x>=lx) return;
    ++tail;
    size_t len=strlen(tail);
    if(!len || len>=sizeof(chart) || strchr(tail,' ')) return;
    if((double)(lx-x) < (double)a*60*360*rx/86164.0905) return;
    strcpy(chart,tail);
    totalSeconds=a*60UL;
    if (!powerMode(Power::FOLLOW))
      return;
    digitalWrite(RD, sx > 0);
    phase = 0;
    trackingTicks = a * 60UL * HZ;
    noInterrupts();
    if (homed)
      state = TRACK;
    interrupts();
    return;
  }
  alarm(ESTOP);
}
void signals() {
  static State old = HOME_REQUIRED;
  static bool sounded = false;
  State s = state;
  if (s != old) {
    if (Power::BEEP && s >= ESTOP)
      tone(2, 900, 450);
    else if (Power::BEEP && !sounded && (s == SLEW || s == TRACK)) {
      tone(2, 2500, 150);
      sounded = true;
    }
    old = s;
  }
  // Break before make. Blue is the only light used during tracking.
  static int lit = 0;
  uint32_t now = millis(), t = now % 6000;
  int next = 0;
  bool warn = batteryStatus() != 0;
  if (s >= ESTOP) next = 3;
  else if (s == TRACK) {
    if (t < 80 || (warn && t >= 320 && t < 400)) next = 6;
  } else if (warn) next = now % 1000 < 300 ? 3 : 0;
  else if (s == SLEW) next = 4;
  else if (!homed) next = now % 1500 < 200 ? 4 : 0;
  else if (session || now % 3000 < 100) next = 5;
  if (next != lit) {
    if (lit) digitalWrite(lit, LOW);
    if (next) digitalWrite(next, HIGH);
    lit = next;
  }
}
void setup() {
  for (int p : Power::en) {
    pinMode(p, OUTPUT);
    digitalWrite(p, HIGH);
  }
  for (int p = 2; p <= 12; p++)
    if (p != 7 && p != 10) {
      pinMode(p, OUTPUT);
      digitalWrite(p, LOW);
    }
  analogReadResolution(14);
  Serial.begin(115200);
  if (Power::PROBE_ONLY)
    Power::probe();
  if (!Power::begin())
    trip(DRIVER);
  uint8_t type = GPT_TIMER;
  int8_t c = FspTimer::get_available_timer(type);
  if (c < 0 || !timer.begin(TIMER_MODE_PERIODIC, type, c, HZ, 0.0f, tick) ||
      !timer.setup_overflow_irq() || !timer.open() || !timer.start())
    trip(TIMER);
  // Initialize the ADC on the main thread before enabling periodic reads.
  analogRead(A0);
  type=GPT_TIMER;
  c=FspTimer::get_available_timer(type);
  if(c<0 || !batteryTimer.begin(TIMER_MODE_PERIODIC,type,c,100.0f,0.0f,battery) ||
     !batteryTimer.setup_overflow_irq(14) || !batteryTimer.open() || !batteryTimer.start())
    alarm(TIMER);
  WiFi.config(IPAddress(192, 168, 4, 1));
  if (WiFi.beginAP(SKY_SSID, SKY_PASSWORD) != WL_AP_LISTENING) {
    digitalWrite(3, HIGH);
    while (true)
      delay(1000);
  }
  delay(1500);
  server.begin();
}
void loop() {
  if (needHold) {
    needHold = false;
    if (state < ESTOP)
      powerMode(Power::HOLD);
  }
  if (!session) {
    client = server.available();
    if (client) {
      session = true;
      clientSince=millis();
      gotPing=false;
      used = 0;
      bad = false;
    }
  }
  if (session) {
    // Retire half-open sockets even if the laptop vanished without a FIN.
    if (uint32_t(millis()-(gotPing?lastPing:clientSince))>1200 || !client.connected()) {
      noInterrupts();
      if (state==SLEW || (homed && state==IDLE)) trip(LINK_LOST);
      interrupts();
      client.stop();
      session = false;
    } else {
      int budget = 128;
      while (budget-- && client.available()) {
        int ch = client.read();
        if (ch < 0)
          break;
        if (ch == '\n') {
          line[used] = 0;
          if (bad)
            alarm(ESTOP);
          else
            command();
          used = 0;
          bad = false;
          report();
          break;
        }
        if (ch != '\r') {
          if (used < int(sizeof(line)-1) && ch >= 32 && ch < 127)
            line[used++] = ch;
          else
            bad = true;
        }
      }
    }
  }
  signals();
}
