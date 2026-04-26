/*
 * ============================================================
 * GUS v2.4 — "Dasai Mochi" Edition
 * Features:
 * - Dual-Core FreeRTOS Audio Engine (No network drops)
 * - Dasai Mochi Aesthetic (Solid shifting pill eyes, thick lines)
 * - Serial Test Mode (Type "TEST:all" in Serial Monitor)
 * ============================================================
 */

#include <WiFi.h>
#include <WebSocketsClient.h>
#include <ArduinoJson.h>
#include <Wire.h>
#include <Adafruit_GFX.h>
#include <Adafruit_SSD1306.h>
#include <Adafruit_AHTX0.h>
#include <driver/i2s.h>
#include <freertos/FreeRTOS.h>
#include <freertos/task.h>
#include <freertos/semphr.h>

// ── Credentials ───────────────────────────────────────────────
const char* WIFI_SSID  = "OnePlus Nord CE4";
const char* WIFI_PASS  = "Rohan123";
const char* WS_HOST    = "10.165.117.38";// Update this if IP changes
const uint16_t WS_PORT = 8000;
const char* WS_PATH    = "/ws/audio";

// ── EMOTIONS ──────────────────────────────────────────────────
enum GusEmotion {
  EMO_IDLE, EMO_LISTENING, EMO_THINKING, EMO_SPEAKING,
  EMO_HAPPY, EMO_EXCITED, EMO_SLEEPY, EMO_CONFUSED,
  EMO_SAD, EMO_STUDY, EMO_CHILD, EMO_ALARM, EMO_ALERT, EMO_PRIVACY
};

GusEmotion    currentEmotion   = EMO_IDLE;
GusEmotion    restingEmotion   = EMO_IDLE;
bool          isAnimating      = false;
bool          wsConnected      = false;

unsigned long lastSensorUpdate  = 0;
unsigned long lastBlinkTime     = 0;
unsigned long nextBlinkInterval = 5000;
unsigned long animFrameTimer    = 0;
int           animFrame         = 0;

// ── Hardware pins ─────────────────────────────────────────────
#define MIC_WS    25
#define MIC_SCK   26
#define MIC_SD    35
#define MIC_PORT  I2S_NUM_0

// ── Hardware pins (Updated to match the successful Hello test) ──
#define SPK_BCLK  27
#define SPK_LRC   32  // Was 14
#define SPK_DIN   33  // Was 12
#define SPK_PORT  I2S_NUM_1
#define SPK_RATE  22050

#define LED_R  4
#define LED_G  16
#define LED_B  17

#define SCREEN_WIDTH  128
#define SCREEN_HEIGHT 64

// ═══════════════════════════════════════════════════════════════
//  RING BUFFER (Dual-Core Bridge)
// ═══════════════════════════════════════════════════════════════
#define RING_SIZE  (32 * 1024)   
#define RING_MASK  (RING_SIZE - 1)
#define PREBUFFER_BYTES 6400   // 200ms at 16kHz 16-bit mono
volatile bool prebufferReady = false;

static uint8_t        ring_buf[RING_SIZE];
static volatile int   ring_head = 0;   
static volatile int   ring_tail = 0;   
static SemaphoreHandle_t ring_mutex;

inline int ringAvailable() { return (ring_head - ring_tail + RING_SIZE) & RING_MASK; }
inline int ringFree() { return RING_SIZE - 1 - ringAvailable(); }

int ringWrite(const uint8_t* src, int len) {
  if (xSemaphoreTake(ring_mutex, pdMS_TO_TICKS(2)) != pdTRUE) return 0;
  int space = ringFree();
  int toWrite = min(len, space);
  for (int i = 0; i < toWrite; i++) {
    ring_buf[ring_head] = src[i];
    ring_head = (ring_head + 1) & RING_MASK;
  }
  xSemaphoreGive(ring_mutex);
  return toWrite;
}

int ringRead(uint8_t* dst, int maxLen) {
  if (xSemaphoreTake(ring_mutex, pdMS_TO_TICKS(2)) != pdTRUE) return 0;
  int avail = ringAvailable();
  int toRead = min(maxLen, avail);
  for (int i = 0; i < toRead; i++) {
    dst[i] = ring_buf[ring_tail];
    ring_tail = (ring_tail + 1) & RING_MASK;
  }
  xSemaphoreGive(ring_mutex);
  return toRead;
}

// ═══════════════════════════════════════════════════════════════
//  AUDIO PLAYBACK TASK (Core 0)
// ═══════════════════════════════════════════════════════════════
#define PLAY_CHUNK 512
static uint8_t  play_chunk[PLAY_CHUNK];
static int16_t  silence_chunk[PLAY_CHUNK / 2] = {0};

volatile bool audioPlaying = false;
volatile unsigned long audioLastByteTime = 0;

void audioTask(void* param) {
  for (;;) {
    int avail = ringAvailable();

    // Wait for prebuffer cushion before starting playback
    if (!prebufferReady) {
      if (avail >= PREBUFFER_BYTES) {
        prebufferReady = true;
        Serial.println("[Audio] Prebuffer full — starting playback");
      } else {
        vTaskDelay(pdMS_TO_TICKS(2));
        continue;  // Don't play anything yet
      }
    }

    if (avail >= PLAY_CHUNK) {
      int got = ringRead(play_chunk, PLAY_CHUNK);
      if (got > 0) {
        size_t written = 0;
        i2s_write(SPK_PORT, play_chunk, got, &written, portMAX_DELAY);
        audioPlaying = true;
        audioLastByteTime = millis();
      }
    } else if (avail > 0 && millis() - audioLastByteTime > 80) {
      // Drain tail end of the audio
      int got = ringRead(play_chunk, avail);
      size_t written = 0;
      i2s_write(SPK_PORT, play_chunk, got, &written, portMAX_DELAY);
      audioLastByteTime = millis();
    } else if (audioPlaying && millis() - audioLastByteTime > 400) {
      // End of speech
      audioPlaying = false;
      prebufferReady = false;  // Reset cushion for next sentence
      size_t w = 0;
      i2s_write(SPK_PORT, silence_chunk, sizeof(silence_chunk), &w, pdMS_TO_TICKS(10));
      Serial.println("[Audio] Playback ended");
    } else {
      vTaskDelay(pdMS_TO_TICKS(1));
    }
  }
}
// ═══════════════════════════════════════════════════════════════
//  STATE OBJECTS & RGB LED
// ═══════════════════════════════════════════════════════════════
Adafruit_SSD1306 display(SCREEN_WIDTH, SCREEN_HEIGHT, &Wire, -1);
Adafruit_AHTX0   aht;
WebSocketsClient webSocket;

#define MIC_BUF_SIZE 1024
uint8_t mic_buf[MIC_BUF_SIZE];

void setRGB(bool r, bool g, bool b) { digitalWrite(LED_R, r); digitalWrite(LED_G, g); digitalWrite(LED_B, b); }
void ledOff()     { setRGB(0,0,0); }
void ledGreen()   { setRGB(0,1,0); }
void ledBlue()    { setRGB(0,0,1); }
void ledRed()     { setRGB(1,0,0); }
void ledWhite()   { setRGB(1,1,1); }
void ledYellow()  { setRGB(1,1,0); }
void ledCyan()    { setRGB(0,1,1); }
void ledMagenta() { setRGB(1,0,1); }

void updateLED() {
  unsigned long now = millis();
  switch (currentEmotion) {
    case EMO_IDLE:                                          ledGreen();   break;
    case EMO_LISTENING: (now%600)<300 ? ledCyan()    : ledOff(); break;
    case EMO_THINKING:                                      ledBlue();    break;
    case EMO_SPEAKING:  (now%200)<100 ? ledWhite()   : ledOff(); break;
    case EMO_HAPPY: case EMO_EXCITED: case EMO_CHILD:       ledGreen();   break;
    case EMO_STUDY:                                         ledBlue();    break;
    case EMO_ALARM:     (now%250)<125 ? ledRed()     : ledOff(); break;
    case EMO_ALERT:                                         ledRed();     break;
    case EMO_SLEEPY:                                        ledYellow();  break;
    case EMO_SAD:                                           ledMagenta(); break;
    case EMO_PRIVACY:                                       ledOff();     break;
    default:                                                ledGreen();   break;
  }
}

// ═══════════════════════════════════════════════════════════════
//  OLED V2.4 "DASAI MOCHI" FACE PRIMITIVES 
// ═══════════════════════════════════════════════════════════════
#define EL_X   42     
#define ER_X   86     
#define EYE_CY 30     
#define EYE_W  22     
#define EYE_H  34     
#define EYE_R  8      
#define BROW_OFFSET 8
#define MOUTH_Y 46    
#define MOUTH_CX 64   

static void _eye(int cx, int cy, uint8_t shape, int shiftX, int shiftY) {
  cx += shiftX; cy += shiftY; // Mochi shifts the whole solid block!
  switch (shape) {
    case 0: display.fillRoundRect(cx - EYE_W/2, cy - EYE_H/2, EYE_W, EYE_H, EYE_R, WHITE); break;
    case 1: display.fillRoundRect(cx - EYE_W/2 - 2, cy - EYE_H/2 + 2, EYE_W + 4, EYE_H - 4, EYE_R, WHITE); break;
    case 2: display.fillRoundRect(cx - EYE_W/2, cy + 4, EYE_W, 10, 4, WHITE); break; 
    case 3: display.fillRect(cx - EYE_W/2, cy - EYE_H/2, EYE_W, EYE_H, WHITE); break;
    case 4: display.fillRect(cx - EYE_W/2 + 2, cy - 2, EYE_W - 4, 4, WHITE); return;  
  }
}

static void _brow(int cx, int cy, int tiltInner, int tiltOuter) {
  int by = cy - EYE_H/2 - BROW_OFFSET;
  display.drawLine(cx - EYE_W/2, by + tiltInner, cx + EYE_W/2, by + tiltOuter, WHITE);
  display.drawLine(cx - EYE_W/2, by + tiltInner - 1, cx + EYE_W/2, by + tiltOuter - 1, WHITE);
}

static void _smile(int openness = 4) {
  for (int x = -7; x <= 7; x++) {
    int y = (x * x) / 10;
    display.drawPixel(MOUTH_CX + x, MOUTH_Y + y, WHITE);
    display.drawPixel(MOUTH_CX + x, MOUTH_Y + y + 1, WHITE);
    display.drawPixel(MOUTH_CX + x, MOUTH_Y + y + 2, WHITE); 
  }
}

static void _frown() {
  for (int x = -7; x <= 7; x++) {
    int y = -(x * x) / 10;
    display.drawPixel(MOUTH_CX + x, MOUTH_Y + 6 + y, WHITE);
    display.drawPixel(MOUTH_CX + x, MOUTH_Y + 7 + y, WHITE);
    display.drawPixel(MOUTH_CX + x, MOUTH_Y + 8 + y, WHITE);
  }
}

static void _neutral() { display.fillRect(MOUTH_CX - 8, MOUTH_Y + 3, 16, 3, WHITE); }

static void _wavy() {
  int pts[][2] = {{MOUTH_CX-12, MOUTH_Y+2}, {MOUTH_CX-6, MOUTH_Y-1}, {MOUTH_CX, MOUTH_Y+2}, {MOUTH_CX+6, MOUTH_Y-1}, {MOUTH_CX+12, MOUTH_Y+2}};
  for (int i = 0; i < 4; i++) {
    display.drawLine(pts[i][0], pts[i][1], pts[i+1][0], pts[i+1][1], WHITE);
    display.drawLine(pts[i][0], pts[i][1]+1, pts[i+1][0], pts[i+1][1]+1, WHITE); 
  }
}

static void _speakMouth(int frame) {
  int heights[] = {9, 5, 2, 5};
  int h = heights[frame % 4];
  display.fillRoundRect(MOUTH_CX - 8, MOUTH_Y - h/2, 16, h + 2, 2, WHITE); 
}

static void _dots(int frame) {
  for (int i = 0; i < 3; i++) {
    if (i < (frame % 4)) display.fillCircle(MOUTH_CX - 10 + i * 10, MOUTH_Y + 3, 2, WHITE);
    else display.drawCircle(MOUTH_CX - 10 + i * 10, MOUTH_Y + 3, 2, WHITE);
  }
}

static void _zzz() {
  display.setTextSize(1); display.setTextColor(WHITE);
  display.setCursor(108, 10); display.print("z");
  display.setCursor(114,  5); display.print("z");
  display.setCursor(120,  0); display.print("Z");
}

static void _alarmBorder() {
  display.drawRect(0, 0, 128, 64, WHITE); display.drawRect(2, 2, 124, 60, WHITE);
}

static void _sparkles() {
  uint8_t pts[][2] = {{8,6},{11,3},{14,6}, {114,6},{117,3},{120,6}};
  for (auto& p : pts) {
    display.drawPixel(p[0], p[1], WHITE); display.drawPixel(p[0]+1, p[1], WHITE);
    display.drawPixel(p[0], p[1]+1, WHITE); display.drawPixel(p[0]+1, p[1]+1, WHITE);
  }
}

// ═══════════════════════════════════════════════════════════════
//  EMOTION RENDERER
// ═══════════════════════════════════════════════════════════════
void drawEmotion(GusEmotion emotion, int frame) {
  display.clearDisplay();
  int wanderX = (frame > 0) ? ((int[]){0, 2, 0, -2})[frame % 4] : 0;

  switch (emotion) {
    case EMO_IDLE:
      _eye(EL_X, EYE_CY, 0, wanderX, 0); _eye(ER_X, EYE_CY, 0, wanderX, 0);
      _brow(EL_X, EYE_CY, 0, 0); _brow(ER_X, EYE_CY, 0, 0); _smile(4); break;
    case EMO_HAPPY:
      _eye(EL_X, EYE_CY, 1, 0, 0); _eye(ER_X, EYE_CY, 1, 0, 0);
      _brow(EL_X, EYE_CY, -3, -3); _brow(ER_X, EYE_CY, -3, -3); _smile(6); break;
    case EMO_EXCITED:
      _eye(EL_X, EYE_CY, 1, 0, -2); _eye(ER_X, EYE_CY, 1, 0, -2);
      _brow(EL_X, EYE_CY, -5, -5); _brow(ER_X, EYE_CY, -5, -5); _smile(8); _sparkles(); break;
    case EMO_LISTENING: {
      int trackX = (frame % 2 == 0) ? 2 : -2;
      _eye(EL_X, EYE_CY, 0, trackX, -1); _eye(ER_X, EYE_CY, 0, trackX, -1);
      _brow(EL_X, EYE_CY, -1, -1); _brow(ER_X, EYE_CY, -1, -1); _dots(frame); break; }
    case EMO_THINKING:
      _eye(EL_X, EYE_CY, 0, -3, 1); _eye(ER_X, EYE_CY, 0, -3, 1);
      _brow(EL_X, EYE_CY, -3, 2); _brow(ER_X, EYE_CY, -3, 2); _dots(frame); break;
    case EMO_SPEAKING: {
      int spkX = (frame % 2 == 0) ? 1 : -1;
      _eye(EL_X, EYE_CY, 0, spkX, -1); _eye(ER_X, EYE_CY, 0, -spkX, -1);
      _brow(EL_X, EYE_CY, -1, -1); _brow(ER_X, EYE_CY, -1, -1); _speakMouth(frame); break; }
    case EMO_SLEEPY:
      _eye(EL_X, EYE_CY, 2, 0, 0); _eye(ER_X, EYE_CY, 2, 0, 0);
      _brow(EL_X, EYE_CY, 2, 2); _brow(ER_X, EYE_CY, 2, 2); _neutral(); _zzz(); break;
    case EMO_CONFUSED:
      _eye(EL_X, EYE_CY, 0, 2, 2); _eye(ER_X, EYE_CY, 0, 2, 2);
      _brow(EL_X, EYE_CY, -4, 1); _brow(ER_X, EYE_CY, -4, 1); _wavy(); break;
    case EMO_SAD:
      _eye(EL_X, EYE_CY, 0, 0, 3); _eye(ER_X, EYE_CY, 0, 0, 3);
      _brow(EL_X, EYE_CY, 4, -1); _brow(ER_X, EYE_CY, 4, -1); _frown(); break;
    case EMO_STUDY:
      _eye(EL_X, EYE_CY, 3, 0, 0); _eye(ER_X, EYE_CY, 3, 0, 0);
      _brow(EL_X, EYE_CY, -1, -1); _brow(ER_X, EYE_CY, -1, -1); _neutral(); break;
    case EMO_CHILD:
      _eye(EL_X, EYE_CY, 1, 0, -3); _eye(ER_X, EYE_CY, 1, 0, -3);
      _brow(EL_X, EYE_CY, -6, -6); _brow(ER_X, EYE_CY, -6, -6); _smile(10); _sparkles(); break;
    case EMO_ALARM:
      _eye(EL_X, EYE_CY, 0, 0, 0); _eye(ER_X, EYE_CY, 0, 0, 0);
      _brow(EL_X, EYE_CY, -7, 3); _brow(ER_X, EYE_CY, -7, 3); _neutral();
      if ((millis() / 300) % 2 == 0) _alarmBorder(); break;
    case EMO_ALERT:
      _eye(EL_X, EYE_CY, 1, 0, -2); _eye(ER_X, EYE_CY, 1, 0, -2);
      _brow(EL_X, EYE_CY, -5, -5); _brow(ER_X, EYE_CY, -5, -5); _neutral(); break;
    case EMO_PRIVACY:
      _eye(EL_X, EYE_CY, 4, 0, 0); _eye(ER_X, EYE_CY, 4, 0, 0); break;
  }
  display.display();
}

void drawEmotionWithBlink(GusEmotion e, int frame) {
  unsigned long now = millis();
  if (now - lastBlinkTime > nextBlinkInterval) {
    display.clearDisplay();
    _eye(EL_X, EYE_CY, 4, 0, 0); _eye(ER_X, EYE_CY, 4, 0, 0);
    display.display(); delay(110);
    lastBlinkTime = millis(); nextBlinkInterval = random(4000, 9000);
  } else {
    drawEmotion(e, frame);
  }
}

// ═══════════════════════════════════════════════════════════════
//  SERIAL TEST MODE
// ═══════════════════════════════════════════════════════════════
struct FaceEntry { const char* name; GusEmotion emo; bool anim; };
static const FaceEntry ALL_FACES[] = {
  {"idle", EMO_IDLE, false}, {"happy", EMO_HAPPY, false}, {"excited", EMO_EXCITED, false},
  {"listening", EMO_LISTENING, true}, {"thinking", EMO_THINKING, true}, {"speaking", EMO_SPEAKING, true},
  {"sleepy", EMO_SLEEPY, false}, {"confused", EMO_CONFUSED, false}, {"sad", EMO_SAD, false},
  {"study", EMO_STUDY, false}, {"child", EMO_CHILD, false}, {"alarm", EMO_ALARM, true},
  {"alert", EMO_ALERT, false}, {"privacy", EMO_PRIVACY, false}
};
static const int FACE_COUNT = sizeof(ALL_FACES) / sizeof(ALL_FACES[0]);

static bool testCycleRunning = false;
static int testCycleIndex = 0;
static unsigned long testCycleTimer = 0;

void handleSerialTest() {
  if (testCycleRunning && millis() - testCycleTimer > 2500) {
    testCycleTimer = millis();
    currentEmotion = ALL_FACES[testCycleIndex].emo;
    isAnimating = ALL_FACES[testCycleIndex].anim;
    restingEmotion = currentEmotion;
    Serial.printf("[TEST] Cycle %d/%d → %s\n", testCycleIndex+1, FACE_COUNT, ALL_FACES[testCycleIndex].name);
    testCycleIndex = (testCycleIndex + 1) % FACE_COUNT;
  }

  if (!Serial.available()) return;
  String line = Serial.readStringUntil('\n'); line.trim();
  if (line.length() == 0) return;

  if (line.startsWith("{")) {
    StaticJsonDocument<256> doc;
    if (!deserializeJson(doc, line) && !strcmp(doc["type"] | "", "set_emotion")) {
      GusEmotion e = EMO_IDLE;
      const char* s = doc["emotion"] | "EMO_IDLE";
      for (int i=0; i<FACE_COUNT; i++) {
        String emoStr = "EMO_"; String faceName = ALL_FACES[i].name; faceName.toUpperCase(); emoStr += faceName;
        if (emoStr == s) { e = ALL_FACES[i].emo; break; }
      }
      currentEmotion = e; isAnimating = doc["animate"] | false; restingEmotion = e; testCycleRunning = false;
    }
    return;
  }

  if (!line.startsWith("TEST:")) return;
  String cmd = line.substring(5); cmd.toLowerCase();

  if (cmd == "all") { testCycleRunning = true; testCycleIndex = 0; testCycleTimer = millis() - 2500; return; }
  if (cmd == "stop") { testCycleRunning = false; return; }

  testCycleRunning = false; bool found = false;
  for (int i = 0; i < FACE_COUNT; i++) {
    if (cmd == ALL_FACES[i].name) {
      currentEmotion = ALL_FACES[i].emo; isAnimating = ALL_FACES[i].anim; restingEmotion = currentEmotion;
      Serial.printf("[TEST] ✅ Face → %s\n", ALL_FACES[i].name); found = true; break;
    }
  }
  if (!found) Serial.println("[TEST] Unknown command. Try TEST:all or TEST:happy");
}

// ═══════════════════════════════════════════════════════════════
//  I2S SETUP
// ═══════════════════════════════════════════════════════════════
void setupMicI2S() {
  i2s_config_t cfg = {
    .mode=(i2s_mode_t)(I2S_MODE_MASTER|I2S_MODE_RX), .sample_rate=16000, .bits_per_sample=I2S_BITS_PER_SAMPLE_16BIT,
    .channel_format=I2S_CHANNEL_FMT_ONLY_LEFT, .communication_format=I2S_COMM_FORMAT_STAND_I2S,
    .intr_alloc_flags=ESP_INTR_FLAG_LEVEL1, .dma_buf_count=8, .dma_buf_len=64, .use_apll=false, .tx_desc_auto_clear=false, .fixed_mclk=0
  };
  i2s_pin_config_t pins={.bck_io_num=MIC_SCK,.ws_io_num=MIC_WS, .data_out_num=I2S_PIN_NO_CHANGE,.data_in_num=MIC_SD};
  i2s_driver_install(MIC_PORT,&cfg,0,NULL); i2s_set_pin(MIC_PORT,&pins);
}

void setupSpeakerI2S() {
  i2s_config_t cfg = {
    .mode                 = (i2s_mode_t)(I2S_MODE_MASTER | I2S_MODE_TX),
    .sample_rate          = 16000,
    .bits_per_sample      = I2S_BITS_PER_SAMPLE_16BIT,
    .channel_format       = I2S_CHANNEL_FMT_ONLY_RIGHT,
    .communication_format = I2S_COMM_FORMAT_STAND_I2S,
    .intr_alloc_flags     = ESP_INTR_FLAG_LEVEL1,
    .dma_buf_count        = 8,
    .dma_buf_len          = 512,
    .use_apll             = false,
    .tx_desc_auto_clear   = true,
    .fixed_mclk           = 0
  };
  
  i2s_pin_config_t pins = {
    .mck_io_num   = I2S_PIN_NO_CHANGE,
    .bck_io_num   = SPK_BCLK,
    .ws_io_num    = SPK_LRC,
    .data_out_num = SPK_DIN,
    .data_in_num  = I2S_PIN_NO_CHANGE
  };
  
  i2s_driver_install(SPK_PORT, &cfg, 0, NULL);
  i2s_set_pin(SPK_PORT, &pins);
}

// ═══════════════════════════════════════════════════════════════
//  WEBSOCKET EVENT HANDLER  (Core 1)
// ═══════════════════════════════════════════════════════════════
void webSocketEvent(WStype_t type, uint8_t* payload, size_t length){
  switch(type){
    case WStype_CONNECTED:
      wsConnected=true; Serial.printf( "✅ WS CONNECTED\n");
      currentEmotion=EMO_IDLE; restingEmotion=EMO_IDLE; ledGreen(); break;
    case WStype_DISCONNECTED:
      wsConnected=false; Serial.println("❌ WS DISCONNECTED");
      currentEmotion=EMO_CONFUSED; ledRed(); break;
    case WStype_TEXT: {
      StaticJsonDocument<512> doc;
      if(deserializeJson(doc,payload)) break;
      const char* t=doc["type"]|"";
      if(!strcmp(t,"set_emotion")){
        GusEmotion e = EMO_IDLE; const char* s = doc["emotion"] | "EMO_IDLE";
        for (int i=0; i<FACE_COUNT; i++) {
          String emoStr = "EMO_"; String faceName = ALL_FACES[i].name; faceName.toUpperCase(); emoStr += faceName;
          if (emoStr == s) { e = ALL_FACES[i].emo; break; }
        }
        bool anim=doc["animate"]|false; currentEmotion=e; isAnimating=anim;
        if(anim) restingEmotion=e;
      }
      break;
    }
    case WStype_BIN:
      if (length > 0) {
        // New stream starting — reset prebuffer
        static unsigned long lastBinTime = 0;
        if (millis() - lastBinTime > 500) {
          prebufferReady = false;
        }
        lastBinTime = millis();
        
        ringWrite(payload, (int)length);
        audioLastByteTime = millis();
      }
      break;
  }
}

// ═══════════════════════════════════════════════════════════════
//  SETUP & LOOP
// ═══════════════════════════════════════════════════════════════
void setup(){
  Serial.begin(115200); delay(500);
  Serial.println("\n[GUS] v2.4 Booting...");

  pinMode(LED_R,OUTPUT); pinMode(LED_G,OUTPUT); pinMode(LED_B,OUTPUT); ledRed();
  ring_mutex = xSemaphoreCreateMutex();

  Wire.begin(21,22);
  if(!display.begin(SSD1306_SWITCHCAPVCC,0x3C)) Serial.println("[OLED] ❌ Failed");
  else { display.clearDisplay(); display.display(); }

  aht.begin();
  WiFi.begin(WIFI_SSID,WIFI_PASS);
  while(WiFi.status()!=WL_CONNECTED) { delay(500); Serial.print("."); }
  Serial.printf("\n[WiFi] ✅ %s\n", WiFi.localIP().toString().c_str());
  ledGreen();

  setupMicI2S(); setupSpeakerI2S();
  xTaskCreatePinnedToCore(audioTask, "AudioPlayback", 4096, NULL, 22, NULL, 0);

  webSocket.begin(WS_HOST,WS_PORT,WS_PATH);
  webSocket.onEvent(webSocketEvent);
  webSocket.setReconnectInterval(3000);
  // webSocket.enableHeartbeat(15000,3000,2);
  
  Serial.println("[GUS] 🚀 Ready! Type TEST:all to see faces.");
}

void loop(){
  webSocket.loop();   
  handleSerialTest(); 
  
  unsigned long now = millis();

  // 1. Connection Guard
  if(WiFi.status() != WL_CONNECTED){ 
    ledRed(); 
    return; 
  }

  // 2. THE FIX: Smart I2S Management
  // We ONLY read the mic if the speaker is silent. 
  // We use '0' instead of 'portMAX_DELAY' so the code never freezes.
  if(wsConnected && !audioPlaying){
    size_t got = 0;
    i2s_read(MIC_PORT, &mic_buf, MIC_BUF_SIZE, &got, 0); // Timeout 0 is critical
    if(got > 0) {
      webSocket.sendBIN(mic_buf, got);
    }
  }

  // 3. Emotion Reset Logic
  static bool wasSpeaking = false;
  if(wasSpeaking && !audioPlaying && currentEmotion == EMO_SPEAKING){
    currentEmotion = restingEmotion;
  }
  wasSpeaking = audioPlaying;

  // 4. Sensor Updates (Non-blocking)
  if(now - lastSensorUpdate > 5000){
    sensors_event_t h, t; 
    aht.getEvent(&h, &t);
    StaticJsonDocument<128> doc;
    doc["type"] = "sensor_data"; 
    doc["temp"] = t.temperature; 
    doc["hum"] = h.relative_humidity;
    String out; 
    serializeJson(doc, out); 
    webSocket.sendTXT(out);
    lastSensorUpdate = now;
  }

  // 5. Animation Timing
  if(now - animFrameTimer > 350){ 
    animFrameTimer = now; 
    animFrame++; 
  }

  // 6. Face Rendering
  bool anim = (isAnimating || currentEmotion == EMO_THINKING || 
               currentEmotion == EMO_LISTENING || currentEmotion == EMO_SPEAKING || 
               currentEmotion == EMO_ALARM);
               
  if(anim) drawEmotion(currentEmotion, animFrame); 
  else drawEmotionWithBlink(currentEmotion, animFrame);

  updateLED();
}