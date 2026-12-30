#include "Network.h"
#include "Power.h"
#include <Arduino.h>
#include <FspTimer.h>
#include <WiFiS3.h>

constexpr int RS = 9, RD = 8, DS = 12, DD = 11;
constexpr uint32_t LINK_TIMEOUT_MS = 2000;
constexpr long HZ = 24000, MAX_RATE = 6600, ACCEL = 1500;
constexpr uint32_t DAY_TICKS = 2067938172UL; // 86164.0905 * 24000
constexpr float LOW_V = 10.9f, VERY_LOW_V = 10.5f, HIGH_V = 13.05f;
// Battery + -> 1990 ohms -> A0 -> 970 ohms -> GND.
constexpr float ADC_REF_V = 5.0f; // nominal scale used for the calibration below
constexpr float DIVIDER_RATIO = (1990.0f + 970.0f) / 970.0f;
// One-point correction on battery power: meter / original GUI voltage.
// Keep the nominal 5 V scale above to avoid applying the same correction twice.
constexpr float CALIBRATION = 12.26f / 12.36f;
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
volatile int warning = 0; // -2 very low, -1 low, 0 normal, +1 high. Independent of motion.
int batteryStatus() {
  uint32_t sample = lastADC;
  return !sample || uint32_t(millis() - sample) > 500 ? 2 : warning;
}
char line[640];
int used = 0;
bool bad = false;

// Original audition numbers. Zero Hz is a rest, zero duration ends a tune.
struct Beat { uint16_t hz, ms; };
struct Tune { uint8_t id; Beat notes[16]; };
const Tune tunes[] = {
  {1,     {{1550,65},{0,40},{2450,105}}}, // Twin chirp
  {2,       {{1040,95},{0,28},{1560,95},{0,28},{2080,180}}}, // ESC rise
  {4,    {{2000,55},{0,65},{2000,55},{0,130},{1000,120},{1500,170}}}, // Rotor check
  {5,   {{2600,90},{1950,90},{1300,90},{650,200}}}, // Throttle cut
  {7,      {{950,180},{0,90},{1900,45},{0,55},{1900,45}}}, // Pad ready
  {9,      {{1750,70},{0,90},{1750,70},{0,90},{1750,70},{0,180},{2850,290}}}, // Stage one
  {10,  {{1200,120},{0,100},{1500,100},{0,75},{1800,80},{0,50},{2400,220}}}, // Arming ladder
  {12,     {{3100,50},{2200,60},{0,130},{3100,50},{2200,60},{0,220},{1200,230}}}, // Separation
  {14,    {{2100,55},{0,25},{1400,65}}}, // Switch down
  {16,         {{1550,120},{0,55},{2325,52},{0,55},{1550,120}}}, // Marker
  {17,      {{990,65},{0,28},{1320,65},{0,28},{1980,170},{0,75},{2640,75}}}, // Clearance
  {27,    {{1450,180},{0,110},{1100,200},{0,110},{750,350}}}, // Low reserve
  {33, {{3100,90},{0,40},{2100,90},{0,40},{1100,150},{0,120},{3100,90},{0,40},{2100,90},{0,40},{1100,150}}}, // Master warning
  {35,          {{2900,75},{0,45},{2900,75},{0,45},{2900,75},{0,95},{1450,120},{0,40},{725,360}}}, // Abort
};

// All audio runs on the main thread. The motion interrupt only posts events.
class Buzzer {
  const Tune *active = nullptr;
  uint8_t queue[8], size = 0, index = 0;
  uint32_t started = 0, duration = 0;
public:
  void cancel(uint8_t id) {
    if (active && (!id || active->id == id)) {
      noTone(2);
      active = nullptr;
    }
    uint8_t keep = 0;
    for (uint8_t i=0; i<size; ++i)
      if (id && queue[i] != id) queue[keep++] = queue[i];
    size = keep;
  }
  void play(uint8_t id, bool urgent = false) {
    if (!Power::BEEP || !id) return;
    if (urgent) cancel(0);
    if (size < sizeof(queue)) queue[size++] = id;
    service();
  }
  void service() {
    if (active && uint32_t(millis()-started) < duration) return;
    if (active && !active->notes[index].ms) {
      noTone(2);
      active = nullptr;
    }
    if (!active && size) {
      for (const Tune &t : tunes)
        if (t.id == queue[0]) active = &t;
      --size;
      memmove(queue, queue+1, size);
      index = 0;
    }
    if (!active) return;
    Beat b = active->notes[index++];
    if (b.hz) tone(2, b.hz, b.ms);
    else noTone(2);
    duration = b.ms;
    started = millis();
  }
  void waitAtBoot() {
    while (active || size) { delay(1); service(); }
  }
} buzzer;

void startupLights() {
  for (int p=3; p<=6; ++p) {
    digitalWrite(p, HIGH);
    if (p != 6) delay(140);
  }
  buzzer.play(2);
  buzzer.waitAtBoot();
  delay(Power::BEEP ? 150 : 575);
  for (int i=0; i<5; ++i) {
    for (int p=3; p<=6; ++p) digitalWrite(p, i%2 ? HIGH : LOW);
    delay(95);
  }
}

bool minuteBeep = true;
volatile uint32_t minuteMark = 0;
volatile bool trackAfterSlew = false, releaseAfterSlew = false;
volatile uint8_t arrivalCue = 0, eventCue = 0;

// Called in the timer or with interrupts masked. Keep holding torque on a
// software stop. Only a driver failure disables outputs here.
void trip(State reason) {
  if (state == TIMER || state == DRIVER)
    return;
  eventCue = reason == LINK_LOST ? (state == SLEW ? 33 : 0) :
             reason == ESTOP ? 35 : 12;
  trackAfterSlew = releaseAfterSlew = false;
  state = reason;
  homed = false;
  needHold = false;
  if (reason == DRIVER)
    Power::disable();
}
void finish(State result) {
  eventCue = result == IDLE ? arrivalCue : result == LIMIT ? 12 : 9;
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
// Lunar tracking: each segment covers one minute. Fit decoding and validation
// happen before enabling motion. The ISR uses only integer pulse accumulators.
constexpr long MINUTE_TICKS = HZ * 60L;
int16_t moonRA[720], moonDEC[720];
volatile bool lunar = false;
long moonIndex, moonTicks, moonAX, moonAY;

double lunarValue(const long *coeff, double u) {
  double v = 0;
  for (int i=9; i>=0; --i) v = (v + coeff[i]) * u;
  return v / 1000000.0;
}

bool lunarPlan(char *data, long minutes, long startX, long startY) {
  long coeff[20];
  for (int i=0; i<20; ++i) {
    char *end;
    coeff[i] = strtol(data, &end, 10);
    if (end == data || *end != (i==19 ? 0 : ',') ||
        coeff[i] < -200000000L || coeff[i] > 200000000L) return false;
    data = end + 1;
  }
  double h0=lunarValue(coeff,-1), d0=lunarValue(coeff+10,-1);
  long prevA=0, prevB=0;
  for (long i=0; i<minutes; ++i) {
    double u = 2.0*(i+1)/minutes - 1;
    double h=lunarValue(coeff,u)-h0, d=lunarValue(coeff+10,u)-d0;
    if (fabs(h)>360 || fabs(d)>30) return false;
    long a=lround(h*rx), b=lround(d*ry);
    long da=a-prevA, db=b-prevB;
    if (da<0 || da>30000 || da>rx*0.30+1 || labs(db)>ry*0.025+1 ||
        startX+a>lx || startX+a < -lx || startY+b>ly || startY+b < -ly) return false;
    moonRA[i]=da;
    moonDEC[i]=db;
    prevA=a;
    prevB=b;
  }
  moonIndex=0;
  moonTicks=0;
  return true;
}

void lunarTick() {
  long a=moonRA[moonIndex], b=moonDEC[moonIndex];
  if (!moonTicks) {
    digitalWrite(DD, b*sy > 0);
    moonAX=moonAY=MINUTE_TICKS/2;
  }
  moonAX+=a;
  moonAY+=labs(b);
  bool stepA=moonAX>=MINUTE_TICKS, stepB=moonAY>=MINUTE_TICKS;
  if (stepA || stepB) {
    if ((stepA && x>=lx) || (stepB && (b>0 ? y>=ly : y<=-ly))) {
      finish(LIMIT);
      return;
    }
    pulse(stepA,stepB);
    if (stepA) { moonAX-=MINUTE_TICKS; ++x; }
    if (stepB) { moonAY-=MINUTE_TICKS; y+=(b>0 ? 1 : -1); }
  }
  if (++moonTicks==MINUTE_TICKS) { ++moonIndex; moonTicks=0; }
  if (--trackingTicks==0) finish(DONE);
}

// Start the timer at arrival. Called from the ISR or with interrupts masked.
void startFollowing() {
  digitalWrite(RD, sx > 0);
  phase = 0;
  minuteMark = millis();
  releaseAfterSlew = trackAfterSlew && !lunar;
  trackAfterSlew = false;
  state = TRACK;
  eventCue = 16;
}

void tick(timer_callback_args_t *) {
  static unsigned watchdog = 0;
  if (++watchdog == 24) {
    watchdog = 0;
    // Only a slew needs the heartbeat. Tracking runs on the local timer.
    if (state == SLEW && uint32_t(millis() - lastPing) > LINK_TIMEOUT_MS)
      trip(LINK_LOST);
  }
  if (state == TRACK) {
    if (lunar) { lunarTick(); return; }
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
  if (++count == total) {
    if (trackAfterSlew) startFollowing();
    else finish(IDLE);
  }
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
    float reading=(sum/10.0f)*ADC_REF_V*DIVIDER_RATIO*CALIBRATION/16383.0f;
    volts = lastADC ? volts + 0.20f * (reading - volts) : reading;
    if (volts <= VERY_LOW_V || (warning == -2 && volts < VERY_LOW_V + 0.10f)) warning = -2;
    else if (volts <= LOW_V || (warning < 0 && volts < LOW_V + 0.10f)) warning = -1;
    else if (volts >= HIGH_V || (warning == 1 && volts > HIGH_V - 0.08f)) warning = 1;
    else warning = 0;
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
  snprintf(out,sizeof(out),"SKY8 %s %ld %ld %ld %d %d %d %lu %lu %d %d %s\n",
    names[s],a,b,mv,Power::actual[0],Power::actual[1],
    int(Power::released),(unsigned long)totalSeconds,(unsigned long)left,warn,int(minuteBeep),chart);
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
// G = GoTo, H = explicit return home, J = manual jog.
void slewTo(long a, long b, char op) {
    arrivalCue = op == 'H' ? 17 : op == 'J' ? 0 : 10;
    nx = labs(a - x);
    ny = labs(b - y);
    total = nx > ny ? nx : ny;
    if (!total) {
      noInterrupts();
      if (homed) { arrivalCue = 0; finish(IDLE); }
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
    if (homed) {
      trackAfterSlew = op == 'C';
      state = SLEW;
    }
    interrupts();
    buzzer.play(7);
 }
void command() {
  if (!strcmp(line, "P")) {
    lastPing = millis();
    if (!gotPing) buzzer.play(5);
    gotPing=true;
    return;
  }
  if (!strcmp(line, "ESTOP")) {
    alarm(ESTOP);
    return;
  }
  if (!strcmp(line, "STOP")) {
    noInterrupts();
    if (state == TRACK && homed) {
      trackingTicks = 0;
      finish(STOPPED); // retain coordinates until an explicit move
    }
    interrupts();
    return;
  }
  if (gotPing && (!strcmp(line,"BEEP 0") || !strcmp(line,"BEEP 1"))) {
    minuteBeep = line[5] == '1';
    if (!minuteBeep) buzzer.cancel(1);
    return;
  }
  if (!strcmp(line, "RESET")) {
    if (state < ESTOP)
      return;

    if (state != DRIVER && state != TIMER) {
      homed = false;
      state = HOME_REQUIRED;
      buzzer.play(14);
    }
    return;
  }
  if (!gotPing || needHold || state >= ESTOP || state == TRACK || state == SLEW ||
      millis() - lastPing > 1000) return;
  // HOME and manual moves carry an opaque chart suffix. SYNC changes
  // only this metadata. Never replay a move to recover a connection.
  char *context = strchr(line, '|');
  if (context) {
    *context++ = 0;
    if (!*context || strlen(context) >= sizeof(chart) || strchr(context, ' ')) return;
  }
  long a, b, c, d, e, f;
  char extra;
  if (sscanf(line, "HOME %ld %ld %ld %ld %ld %ld %c", &a, &b, &c, &d, &e, &f,
             &extra) == 6 &&
      a >= 100 && a <= 100000 && b >= 100 && b <= 100000 &&
      (c == 1 || c == -1) && (d == 1 || d == -1) && e >= 1 && e <= 180 &&
      f >= 1 && f <= 180) {
    if (!powerMode(Power::HOLD))
      return;
    noInterrupts();
    if (state < ESTOP) {
      totalSeconds=0;
      strcpy(chart, context ? context : "-");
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
    if (homed) buzzer.play(4);
    return;
  }
  if (!homed)
    return;
  if (context && !strcmp(line,"SYNC")) {
    strcpy(chart, context);
    return;
  }
  if (!strcmp(line,"H")) {
    if (context) strcpy(chart, context);
    slewTo(0,0,'H');
    return;
  }
  if ((line[0]=='G' || line[0]=='J') && line[1]==' ' &&
      sscanf(line+2, "%ld %ld %c", &a, &b, &extra) == 2 && a >= -lx &&
      a <= lx && b >= -ly && b <= ly && labs(a - x) <= 180 * rx &&
      labs(b - y) <= 180 * ry) {
    if (context) strcpy(chart, context);
    slewTo(a,b,line[0]);
    return;
  }
  // C <absolute RA steps> <absolute DEC steps> <T or L command>.
  // Check the entire session before allowing any correction to begin.
  char *request = line;
  long startX=x, startY=y;
  if (!strncmp(line,"C ",2)) {
    char *tail;
    startX=strtol(line+2,&tail,10);
    if (tail==line+2 || *tail!=' ') return;
    char *second=tail+1;
    startY=strtol(second,&tail,10);
    if (tail==second || *tail!=' ') return;
    request=tail+1;
    if (startX < -lx || startX > lx || startY < -ly || startY > ly ||
        labs(startX-x)>4L*rx || labs(startY-y)>4L*ry) return;
  }
  if (!strncmp(request,"T ",2) || !strncmp(request,"L ",2)) {
    bool moonCommand = request[0]=='L';
    char *tail;
    a=strtol(request+2,&tail,10);
    if(a<1 || a>720 || *tail!=' ' || startX>=lx) return;
    ++tail;
    if (moonCommand) {
      char *data = strchr(tail,' ');
      if (!data) return;
      *data++=0;
      if (!lunarPlan(data,a,startX,startY)) return;
    }
    size_t len=strlen(tail);
    if(!len || len>=sizeof(chart) || strchr(tail,' ')) return;
    if(!moonCommand && (double)(lx-startX) < (double)a*60*360*rx/86164.0905) return;
    strcpy(chart,tail);
    totalSeconds=a*60UL;
    lunar = moonCommand;
    trackingTicks = a * 60UL * HZ;
    if (startX!=x || startY!=y) {
      slewTo(startX,startY,'C');
      return;
    }
    if (!powerMode(moonCommand ? Power::MOVE : Power::FOLLOW)) return;
    noInterrupts();
    if (homed) startFollowing();
    interrupts();
    return;
  }
  alarm(ESTOP);
}
void signals() {
  noInterrupts();
  State s = state;
  uint8_t cue = eventCue;
  eventCue = 0;
  interrupts();
  uint32_t now = millis(), t = now % 6000;
  if (cue) {
    buzzer.cancel(1);
    buzzer.play(cue, s >= ESTOP || s == LIMIT);
  }
  if (s == TRACK && uint32_t(now-minuteMark) >= 60000UL) {
    minuteMark += 60000UL;
    if (minuteBeep) buzzer.play(1);
  }
  static int prior = 0;
  static uint32_t lastLow = 0;
  int level = batteryStatus();
  if (level < 0) {
    if (level < prior || uint32_t(now-lastLow) >= (level == -2 ? 20000UL : 30000UL)) {
      lastLow = now;
      buzzer.play(27);
    }
  } else if (prior < 0) buzzer.cancel(27);
  prior = level;
  buzzer.service();
  // Break before make. Blue is the only light used during tracking.
  static int lit = 0;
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
  startupLights();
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
    buzzer.play(12, true);
    buzzer.waitAtBoot();
    while (true) delay(1000);
  }
  delay(1500);
  server.begin();
}
void loop() {
  // Keep UART/power configuration outside the motion interrupt.
  if (releaseAfterSlew) {
    releaseAfterSlew = false;
    if (state == TRACK && !lunar) powerMode(Power::FOLLOW);
  }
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
    if (uint32_t(millis()-(gotPing?lastPing:clientSince))>LINK_TIMEOUT_MS || !client.connected()) {
      // Keep alignment. The ISR enforces the slew deadline even without a socket.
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
