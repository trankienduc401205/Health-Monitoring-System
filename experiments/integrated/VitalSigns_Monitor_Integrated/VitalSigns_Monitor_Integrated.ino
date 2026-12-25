#include <Wire.h>
#include "MAX30105.h"
#include "spo2_algorithm.h"

#include <Adafruit_GFX.h>
#include <Adafruit_ST7789.h>
#include <SPI.h>
#include <WiFi.h>  // Kết nối Wi-Fi ESP32
#include <time.h>  // Xử lý thời gian NTP
#include <HTTPClient.h>
#include <lvgl.h>
#include <math.h>
#include <string.h>
#include "src/ui/ui.h"
#include "local_config.h"



// MAX30102


MAX30105 particleSensor;

#define SDA_PIN 0
#define SCL_PIN 1



// TFT ST7789

#define TFT_RST   2
#define TFT_DC    3
#define TFT_SCLK  4
#define TFT_MOSI  6
#define TFT_CS    7

#define TFT_WIDTH   240
#define TFT_HEIGHT  240

SPIClass spiTFT(FSPI);

Adafruit_ST7789 tft =
  Adafruit_ST7789(
    &spiTFT,
    TFT_CS,
    TFT_DC,
    TFT_RST
  );


// TFT UPDATE


// Lam moi giao dien do moi 300 ms
const unsigned long TFT_UPDATE_INTERVAL = 300;

unsigned long lastTFTUpdate = 0;

 // Network settings are kept in local_config.h (with placeholders).

// Session ID do Flask Server cap
int currentSessionId = 0;

// ===================================
// HTTP MEASUREMENT CONFIG
// ===================================

// Gui du lieu moi 5 giay
const unsigned long HTTP_SEND_INTERVAL = 5000;

// Thoi diem gui du lieu gan nhat
unsigned long lastHttpSendTime = 0;

// Múi giờ Việt Nam UTC+7
const long GMT_OFFSET_SEC = 7 * 3600;

// Việt Nam không sử dụng giờ mùa hè
const int DAYLIGHT_OFFSET_SEC = 0;

// Chu kỳ cập nhật đồng hồ: 1 giây
const unsigned long CLOCK_INTERVAL = 1000;

// Ghi nhớ lần cập nhật đồng hồ
unsigned long lastClockUpdate = 0;

float savedBPM = 0;          // Lưu BPM gần nhất
float savedSpO2 = 0;         // Lưu SpO2 gần nhất

bool hasSavedBPM = false;    // Đã lưu BPM chưa
bool hasSavedSpO2 = false;   // Đã lưu SpO2 chưa

// DISPLAY STATE


enum DisplayState {

  STATE_BOOT,
  STATE_NO_SIGNAL,
  STATE_STABILIZING,
  STATE_RESULTS

};

DisplayState currentDisplayState =
  STATE_BOOT;



// SIGNAL / CONTACT


const long IR_MIN_SIGNAL = 50000;

const long MOTION_THRESHOLD = 18000;

const unsigned long STABLE_TIME_REQUIRED = 3000;


bool signalStable = false;

unsigned long stableStartTime = 0;

long previousIR = 0;


// DC REMOVAL + SMOOTHING


float dcIR = 0;

bool dcInitialized = false;

float acIR = 0;

float smoothAC = 0;


const float DC_ALPHA = 0.995;

const float SMOOTH_ALPHA = 0.70;


// ADAPTIVE THRESHOLD


float envelope = 0;

const float ENVELOPE_ALPHA = 0.95;

const float MIN_PEAK_THRESHOLD = 40.0;

const float THRESHOLD_FACTOR = 0.72;


float adaptiveThreshold =
  MIN_PEAK_THRESHOLD;


// PEAK DETECTION


float previousAC1 = 0;

float previousAC2 = 0;


const unsigned long REFRACTORY_PERIOD = 450;

unsigned long lastBeatTime = 0;



// BPM FILTER


const float BPM_MIN = 50.0;

const float BPM_MAX = 140.0;

const float MAX_BPM_JUMP = 40.0;


const int BPM_BUFFER_SIZE = 8;

float bpmBuffer[BPM_BUFFER_SIZE];


int bpmIndex = 0;

int bpmCount = 0;


float instantBPM = 0;

float smoothBPM = 0;


// Có BPM hợp lệ để hiển thị hay chưa
bool bpmAvailable = false;


// Lần cuối có BPM hợp lệ
unsigned long lastValidBPMTime = 0;


// Nếu quá 5 giây không có BPM hợp lệ
// thì chuyển về Measuring
const unsigned long BPM_VALID_TIMEOUT = 5000;



// SpO2 BUFFER


const int SPO2_BUFFER_SIZE = 100;


// Sau mỗi 25 mẫu mới sẽ tính lại SpO2
const int SPO2_RECALC_SAMPLES = 25;


// Ring buffer
uint32_t irSpO2Ring[SPO2_BUFFER_SIZE];

uint32_t redSpO2Ring[SPO2_BUFFER_SIZE];


// Buffer theo đúng thứ tự thời gian
uint32_t irSpO2Work[SPO2_BUFFER_SIZE];

uint32_t redSpO2Work[SPO2_BUFFER_SIZE];


int spo2RingIndex = 0;

int spo2SampleCount = 0;

int spo2SamplesSinceCalc = 0;


    
// SpO2 RESULT
    

int32_t calculatedSpO2 = 0;

int8_t validSpO2Flag = 0;


int32_t maximHeartRate = 0;

int8_t validMaximHeartRate = 0;


float currentSpO2 = 0;


// Có SpO2 hợp lệ để hiển thị hay chưa
bool spo2Available = false;
unsigned long lastValidSpO2Time = 0;
unsigned long lastSentBPMTime = 0;
unsigned long lastSentSpO2Time = 0;

    
// =============================
// LVGL DISPLAY (SquareLine V1)
// =============================
// Display direction and SPI transfer are identical to the working LCD demo.
// LVGL must be called from the main loop only.

static lv_disp_draw_buf_t lvDrawBuffer;
static lv_color_t lvPixels[TFT_WIDTH * 16]; // 240x16 pixels, RGB565 (~7.5 KB)
static uint32_t lastLVGLTick = 0;
static uint32_t lastLVGLRender = 0;
static bool heartAnimating = false;
static bool dropAnimating = false;

static void flushLCD(lv_disp_drv_t * display, const lv_area_t * area, lv_color_t * px) {
  const uint16_t w = (uint16_t)(area->x2 - area->x1 + 1);
  const uint16_t h = (uint16_t)(area->y2 - area->y1 + 1);
  tft.startWrite();
  tft.setAddrWindow(area->x1, area->y1, w, h);
  tft.writePixels((uint16_t*)px, (uint32_t)w * h, true, false);
  tft.endWrite();
  lv_disp_flush_ready(display);
}

static void zoomImage(void * obj, int32_t zoom) {
  lv_img_set_zoom((lv_obj_t*)obj, (uint16_t)zoom);
}

static void animateIcon(lv_obj_t * icon, int32_t peakZoom, uint32_t halfPeriodMs) {
  lv_anim_t anim;
  lv_anim_init(&anim);
  lv_anim_set_var(&anim, icon);
  lv_anim_set_exec_cb(&anim, zoomImage);
  lv_anim_set_values(&anim, 256, peakZoom);
  lv_anim_set_time(&anim, halfPeriodMs);
  lv_anim_set_playback_time(&anim, halfPeriodMs);
  lv_anim_set_repeat_count(&anim, LV_ANIM_REPEAT_INFINITE);
  lv_anim_start(&anim);
}

static void setIconAnimation(lv_obj_t * icon, bool & active,
                             bool shouldAnimate, int32_t peakZoom, uint32_t halfPeriodMs) {
  if (active == shouldAnimate) return;
  if (shouldAnimate) {
    animateIcon(icon, peakZoom, halfPeriodMs);
  } else {
    lv_anim_del(icon, zoomImage);
    lv_img_set_zoom(icon, 256);
  }
  active = shouldAnimate;
}

static void setHidden(lv_obj_t * obj, bool hidden) {
  if (hidden && !lv_obj_has_flag(obj, LV_OBJ_FLAG_HIDDEN))
    lv_obj_add_flag(obj, LV_OBJ_FLAG_HIDDEN);
  if (!hidden && lv_obj_has_flag(obj, LV_OBJ_FLAG_HIDDEN))
    lv_obj_clear_flag(obj, LV_OBJ_FLAG_HIDDEN);
}

static void setTextIfChanged(lv_obj_t * label, const char * value) {
  if (strcmp(lv_label_get_text(label), value) != 0)
    lv_label_set_text(label, value);
}

static void setMetric(lv_obj_t * icon, lv_obj_t * valueLabel, lv_obj_t * statusLabel,
                      bool & animating, bool hasFreshValue, int number,
                      const char * waitText, const char * resultText,
                      bool animateWaiting, int32_t peakZoom, uint32_t halfPeriodMs) {
  setHidden(valueLabel, !hasFreshValue);
  setHidden(icon, hasFreshValue);
  setIconAnimation(icon, animating, !hasFreshValue && animateWaiting,
                   peakZoom, halfPeriodMs);
  if (hasFreshValue) {
    char text[12];
    snprintf(text, sizeof(text), "%d", number);
    setTextIfChanged(valueLabel, text);
    setTextIfChanged(statusLabel, resultText);
  } else {
    setTextIfChanged(statusLabel, waitText);
  }
}

static void refreshMeasurementUI() {
  // Current-valid flags prevent showing cached values as if they were new.
  const bool validBPM = signalStable && bpmAvailable && hasSavedBPM;
  const bool validSpO2 = signalStable && spo2Available && hasSavedSpO2;
  const bool noSignal = currentDisplayState == STATE_NO_SIGNAL;
  const bool stabilizing = currentDisplayState == STATE_STABILIZING;
  const char * waiting = noSignal ? "No signal" : (stabilizing ? "Stabilizing" : "Measuring");
  const bool animateWaiting = !noSignal;
  const char * bpmStatus = savedBPM < 60 ? "BPM LOW" : (savedBPM > 100 ? "BPM HIGH" : "beats/min");
  const char * spo2Status = savedSpO2 < 90 ? "O2 CRITICAL" : (savedSpO2 < 94 ? "O2 LOW" : "%");

  setMetric(ui_ImageBPMHeart, ui_LabelBPMValue, ui_LabelBPMStatus,
            heartAnimating, validBPM, (int)roundf(savedBPM), waiting,
            bpmStatus, animateWaiting, 286, 380);
  setMetric(ui_ImageSpO2Drop, ui_LabelSpO2Value, ui_LabelSpO2Status,
            dropAnimating, validSpO2, (int)roundf(savedSpO2), waiting,
            spo2Status, animateWaiting, 272, 830);
}

static void initLCDUI() {
  spiTFT.begin(TFT_SCLK, -1, TFT_MOSI, TFT_CS);
  tft.init(TFT_WIDTH, TFT_HEIGHT);
  tft.setRotation(1); // Approved orientation: DO NOT CHANGE.
  tft.fillScreen(ST77XX_BLACK);

  lv_init();
  lv_disp_draw_buf_init(&lvDrawBuffer, lvPixels, nullptr, TFT_WIDTH * 16);
  static lv_disp_drv_t drv;
  lv_disp_drv_init(&drv);
  drv.hor_res = TFT_WIDTH;
  drv.ver_res = TFT_HEIGHT;
  drv.flush_cb = flushLCD;
  drv.draw_buf = &lvDrawBuffer;
  lv_disp_drv_register(&drv);

  ui_init();
  lastLVGLTick = millis();
  lastLVGLRender = 0;
  currentDisplayState = STATE_NO_SIGNAL;
  refreshMeasurementUI();
  lv_timer_handler();
}

// Render every ~10ms; tick compensation uses elapsed real time.
static void serviceLVGL() {
  const uint32_t now = millis();
  const uint32_t delta = now - lastLVGLTick;
  if (delta) {
    lv_tick_inc(delta);
    lastLVGLTick = now;
  }
  if (now - lastLVGLRender >= 10) {
    lv_timer_handler();
    lastLVGLRender = now;
  }
}

void updateClock() {
  const unsigned long now = millis();
  if (now - lastClockUpdate < CLOCK_INTERVAL) return;
  lastClockUpdate = now;

  char text[9] = "--:--:--";
  struct tm timeInfo;
  if (getLocalTime(&timeInfo, 0)) {
    snprintf(text, sizeof(text), "%02d:%02d:%02d",
             timeInfo.tm_hour, timeInfo.tm_min, timeInfo.tm_sec);
  }
  setTextIfChanged(ui_LabelClock, text);
}

void displayNoSignal() {
  if (currentDisplayState == STATE_NO_SIGNAL) return;
  currentDisplayState = STATE_NO_SIGNAL;
  lastTFTUpdate = 0;
  refreshMeasurementUI();
}

void displayStabilizing() {
  if (currentDisplayState == STATE_STABILIZING) return;
  currentDisplayState = STATE_STABILIZING;
  lastTFTUpdate = 0;
  refreshMeasurementUI();
}

void displayResults() {
  currentDisplayState = STATE_RESULTS;
  refreshMeasurementUI();
}

void updateTFTResults() {
  if (!signalStable) return;
  const unsigned long now = millis();
  if (lastTFTUpdate != 0 && now - lastTFTUpdate < TFT_UPDATE_INTERVAL) return;
  if (currentDisplayState != STATE_RESULTS) currentDisplayState = STATE_RESULTS;
  refreshMeasurementUI();
  lastTFTUpdate = now;
}


// =============================
// BPM MEDIAN / FILTERING (unchanged)
// =============================
// MEDIAN
    

float getMedian(
  float arr[],
  int size
) {

  float temp[
    BPM_BUFFER_SIZE
  ];


  for (
    int i = 0;
    i < size;
    i++
  ) {

    temp[i] =
      arr[i];
  }


  for (
    int i = 0;
    i < size - 1;
    i++
  ) {

    for (
      int j = i + 1;
      j < size;
      j++
    ) {

      if (
        temp[j]
        <
        temp[i]
      ) {

        float t =
          temp[i];


        temp[i] =
          temp[j];


        temp[j] =
          t;
      }
    }
  }


  if (
    size % 2 == 0
  ) {

    return (
      temp[size / 2 - 1]
      +
      temp[size / 2]
    )
    /
    2.0;

  } else {

    return
      temp[size / 2];
  }
}


    
// FILTERED BPM AVERAGE
    

float getFilteredAverage(
  float arr[],
  int size
) {

  if (
    size == 0
  )
    return 0;


  float median =
    getMedian(
      arr,
      size
    );


  float sum = 0;

  int validCount = 0;


  for (
    int i = 0;
    i < size;
    i++
  ) {

    if (
      abs(
        arr[i]
        -
        median
      )
      <=
      20.0
    ) {

      sum +=
        arr[i];


      validCount++;
    }
  }


  if (
    validCount == 0
  )
    return median;


  return
    sum
    /
    validCount;
}


    
// RESET BPM
    

void resetBPM() {

  lastBeatTime = 0;

  instantBPM = 0;

  smoothBPM = 0;


  bpmIndex = 0;

  bpmCount = 0;


  bpmAvailable = false;

  lastValidBPMTime = 0;


  for (
    int i = 0;
    i < BPM_BUFFER_SIZE;
    i++
  ) {

    bpmBuffer[i] = 0;
  }
}


    
// RESET SpO2
    

void resetSpO2() {

  spo2RingIndex = 0;

  spo2SampleCount = 0;

  spo2SamplesSinceCalc = 0;


  calculatedSpO2 = 0;

  validSpO2Flag = 0;


  maximHeartRate = 0;

  validMaximHeartRate = 0;


  currentSpO2 = 0;


  spo2Available = false;


  for (
    int i = 0;
    i < SPO2_BUFFER_SIZE;
    i++
  ) {

    irSpO2Ring[i] = 0;

    redSpO2Ring[i] = 0;
  }
}


    
// RESET SIGNAL PROCESSING
    

void resetSignalProcessing(
  long irValue
) {

  dcIR =
    irValue;


  dcInitialized =
    true;


  acIR = 0;

  smoothAC = 0;


  envelope = 0;


  adaptiveThreshold =
    MIN_PEAK_THRESHOLD;


  previousAC1 = 0;

  previousAC2 = 0;
}


    
// ADD SpO2 SAMPLE
    

void addSpO2Sample(
  uint32_t redValue,
  uint32_t irValue
) {

  irSpO2Ring[
    spo2RingIndex
  ] =
    irValue;


  redSpO2Ring[
    spo2RingIndex
  ] =
    redValue;


  spo2RingIndex++;


  if (
    spo2RingIndex
    >=
    SPO2_BUFFER_SIZE
  ) {

    spo2RingIndex = 0;
  }


  if (
    spo2SampleCount
    <
    SPO2_BUFFER_SIZE
  ) {

    spo2SampleCount++;
  }


  spo2SamplesSinceCalc++;
}


    
// CALCULATE SpO2
    

void calculateSpO2() {

  // ===================================================
  // Chưa đủ buffer
  // ===================================================

  if (
    spo2SampleCount
    <
    SPO2_BUFFER_SIZE
  ) {

    return;
  }


  // ===================================================
  // Chưa đủ sample mới
  // ===================================================

  if (
    spo2SamplesSinceCalc
    <
    SPO2_RECALC_SAMPLES
  ) {

    return;
  }


  spo2SamplesSinceCalc = 0;


  // ===================================================
  // Chuyển Ring Buffer -> Work Buffer
  // ===================================================

  for (
    int i = 0;
    i < SPO2_BUFFER_SIZE;
    i++
  ) {

    int sourceIndex =

      (
        spo2RingIndex
        +
        i
      )

      %

      SPO2_BUFFER_SIZE;


    irSpO2Work[i] =

      irSpO2Ring[
        sourceIndex
      ];


    redSpO2Work[i] =

      redSpO2Ring[
        sourceIndex
      ];
  }


  // ===================================================
  // MAXIM ALGORITHM
  // ===================================================

  maxim_heart_rate_and_oxygen_saturation(

    irSpO2Work,

    SPO2_BUFFER_SIZE,

    redSpO2Work,

    &calculatedSpO2,

    &validSpO2Flag,

    &maximHeartRate,

    &validMaximHeartRate

  );


  // ===================================================
  // SpO2 HỢP LỆ
  // ===================================================

  // if (
  //   validSpO2Flag
  //   &&
  //   calculatedSpO2 >= 90
  //   &&
  //   calculatedSpO2 <= 100
  // ) 
  if (
  validSpO2Flag &&
  calculatedSpO2 >= 90 &&
  calculatedSpO2 <= 100
)  
  {

    currentSpO2 =
      calculatedSpO2;


    spo2Available =
      true;
      savedSpO2 = currentSpO2;  // Lưu SpO2 hợp lệ mới
hasSavedSpO2 = true;      // Đánh dấu đã có SpO2
lastValidSpO2Time = millis();

    Serial.print(
      "SpO2="
    );


    Serial.print(
      currentSpO2,
      0
    );


    Serial.print(
      "%"
    );


    Serial.print(
      "  MaximHR="
    );


    if (
      validMaximHeartRate
    ) {

      Serial.print(
        maximHeartRate
      );


      Serial.println(
        " BPM"
      );

    } else {

      Serial.println(
        "INVALID"
      );
    }

  }

  // ===================================================
  // SpO2 KHÔNG HỢP LỆ
  // -> TFT hiển thị Measuring
  // ===================================================

  else {

    spo2Available =
      false;


    Serial.print(
      "SpO2 INVALID"
    );


    Serial.print(
      "  Raw="
    );


    Serial.print(
      calculatedSpO2
    );


    Serial.print(
      "  Flag="
    );


    Serial.println(
      validSpO2Flag
    );
  }
}


    
// PROCESS BPM SAMPLE
    

void processBPMSample(
  long irValue
) {

  // ===================================================
  // DC REMOVAL
  // ===================================================

  if (
    !dcInitialized
  ) {

    dcIR =
      irValue;


    dcInitialized =
      true;
  }


  dcIR =

    DC_ALPHA
    *
    dcIR

    +

    (1.0 - DC_ALPHA)
    *
    irValue;


  acIR =

    irValue
    -
    dcIR;


  // ===================================================
  // SMOOTH AC
  // ===================================================

  smoothAC =

    SMOOTH_ALPHA
    *
    smoothAC

    +

    (1.0 - SMOOTH_ALPHA)
    *
    acIR;


  // ===================================================
  // ADAPTIVE ENVELOPE
  // ===================================================

  float absAC =
    abs(
      smoothAC
    );


  envelope =

    ENVELOPE_ALPHA
    *
    envelope

    +

    (1.0 - ENVELOPE_ALPHA)
    *
    absAC;


  adaptiveThreshold =

    envelope
    *
    THRESHOLD_FACTOR;


  if (
    adaptiveThreshold
    <
    MIN_PEAK_THRESHOLD
  ) {

    adaptiveThreshold =
      MIN_PEAK_THRESHOLD;
  }


  // ===================================================
  // PEAK DETECTION
  // ===================================================

  bool isPeak =
    false;


  if (

    previousAC1
    >
    previousAC2

    &&

    previousAC1
    >
    smoothAC

    &&

    previousAC1
    >
    adaptiveThreshold

  ) {

    isPeak =
      true;
  }


  previousAC2 =
    previousAC1;


  previousAC1 =
    smoothAC;


  if (
    !isPeak
  )
    return;


  // ===================================================
  // BEAT DETECTED
  // ===================================================

  unsigned long now =
    millis();


  if (

    lastBeatTime != 0

    &&

    now
    -
    lastBeatTime
    <=
    REFRACTORY_PERIOD

  ) {

    return;
  }


  if (
    lastBeatTime > 0
  ) {

    unsigned long delta =

      now
      -
      lastBeatTime;


    instantBPM =

      60000.0
      /
      delta;


    // =================================================
    // BPM RANGE FILTER
    // =================================================

    bool validBPM =

      instantBPM
      >=
      BPM_MIN

      &&

      instantBPM
      <=
      BPM_MAX;


    // =================================================
    // BPM JUMP FILTER
    // =================================================

    if (

      validBPM

      &&

      bpmCount >= 5

    ) {

      float difference =

        abs(
          instantBPM
          -
          smoothBPM
        );


      if (
        difference
        >
        MAX_BPM_JUMP
      ) {

        validBPM =
          false;
      }
    }


    // =================================================
    // VALID BPM
    // =================================================

    if (
      validBPM
    ) {

      bpmBuffer[
        bpmIndex
      ] =
        instantBPM;


      bpmIndex++;


      if (
        bpmIndex
        >=
        BPM_BUFFER_SIZE
      ) {

        bpmIndex = 0;
      }


      if (
        bpmCount
        <
        BPM_BUFFER_SIZE
      ) {

        bpmCount++;
      }


      smoothBPM =

        getFilteredAverage(

          bpmBuffer,

          bpmCount

        );


      // ===============================================
      // Final filtered BPM hợp lệ
      // ===============================================

      if (

        smoothBPM
        >=
        BPM_MIN

        &&

        smoothBPM
        <=
        BPM_MAX

      ) {

        bpmAvailable =          true;
      savedBPM = smoothBPM;   // Lưu BPM hợp lệ mới
      hasSavedBPM = true;     // Đánh dấu đã có BPM

        lastValidBPMTime =
          millis();
      }


      // ===============================================
      // SERIAL
      // ===============================================

      Serial.print(
        "IR="
      );


      Serial.print(
        irValue
      );


      Serial.print(
        "  AC="
      );


      Serial.print(
        smoothAC,
        1
      );


      Serial.print(
        "  TH="
      );


      Serial.print(
        adaptiveThreshold,
        1
      );


      Serial.print(
        "  Instant="
      );


      Serial.print(
        instantBPM,
        1
      );


      Serial.print(
        "  BPM="
      );


      Serial.println(
        smoothBPM,
        1
      );

    }

    else {

      Serial.print(
        "Rejected BPM="
      );


      Serial.println(
        instantBPM,
        1
      );
    }
  }


  lastBeatTime =
    now;
}


    
// CHECK BPM TIMEOUT
    

void checkBPMTimeout() {

  if (
    !bpmAvailable
  )
    return;


  if (
    millis()
    -
    lastValidBPMTime
    >
    BPM_VALID_TIMEOUT
  ) {

    bpmAvailable =
      false;


    Serial.println(
      "BPM timeout -> Measuring"
    );
  }
}


void sendMeasurementToServer() {
  if (!ENABLE_NETWORK) return;

  unsigned long now = millis();

  // Gioi han chu ky gui HTTP
  if (now - lastHttpSendTime < HTTP_SEND_INTERVAL) {
    return;
  }

  // Chi gui khi dang do va co du lieu hop le
  if (!signalStable || !bpmAvailable || !spo2Available ||
      !hasSavedBPM || !hasSavedSpO2) {
    return;
  }

  // Khong gui gia tri da cu
  if (lastValidBPMTime == 0 ||
      lastValidSpO2Time == 0 ||
      now - lastValidBPMTime > BPM_VALID_TIMEOUT ||
      now - lastValidSpO2Time > 10000) {
    return;
  }

  // Can co ca BPM va SpO2 moi
  if (lastValidBPMTime <= lastSentBPMTime ||
      lastValidSpO2Time <= lastSentSpO2Time) {
    return;
  }

  if (WiFi.status() != WL_CONNECTED) {
    return;
  }

  lastHttpSendTime = now;

  // Lay lai session khi chua co
  if (currentSessionId <= 0) {
    if (!fetchMeasurementSession()) {
      return;
    }
  }

  WiFiClient client;
  HTTPClient http;

  String url = String(SERVER_URL) + "/api/measurements";

  if (!http.begin(client, url)) {
    Serial.println("[HTTP] Cannot start POST");
    return;
  }

  http.setTimeout(2500);
  http.addHeader("Content-Type", "application/json");
  http.addHeader(
    "Authorization",
    String("Bearer ") + DEVICE_API_KEY
  );

  String payload = "{";
  payload += "\"device_id\":\"" + String(DEVICE_ID) + "\",";
  payload += "\"bpm\":" + String(savedBPM, 1) + ",";
  payload += "\"spo2\":" + String(savedSpO2, 0) + ",";
  payload += "\"demo\":false,";
  payload += "\"session_id\":" + String(currentSessionId);
  payload += "}";

  int httpCode = http.POST(payload);

  if (httpCode == 200) {
    lastSentBPMTime = lastValidBPMTime;
    lastSentSpO2Time = lastValidSpO2Time;

    Serial.println("[HTTP] Measurement sent successfully");

  } else {
    Serial.print("[HTTP] POST failed: ");
    Serial.println(httpCode);

    // Session cu khong con hop le
    if (httpCode == 409) {
      currentSessionId = 0;
    }
  }

  http.end();
}

    
// SETUP

bool fetchMeasurementSession() {
  if (!ENABLE_NETWORK) return false;

  if (WiFi.status() != WL_CONNECTED) {
    Serial.println("[HTTP] WiFi not connected");
    return false;
  }

  WiFiClient client;
  HTTPClient http;

  String url = String(SERVER_URL)
    + "/api/device/measurement-session?device_id="
    + DEVICE_ID;

  if (!http.begin(client, url)) {
    Serial.println("[HTTP] Cannot start request");
    return false;
  }

  http.setTimeout(3000);

  // Xac thuc bang Device Key cu
  http.addHeader(
    "Authorization",
    String("Bearer ") + DEVICE_API_KEY
  );

  int httpCode = http.GET();

  bool success = false;

  if (httpCode == 200) {

    String response = http.getString();

    // Tim truong session_id trong JSON
    int keyPos = response.indexOf("\"session_id\"");

    if (keyPos >= 0) {

      int colonPos = response.indexOf(':', keyPos);

      if (colonPos >= 0) {

        String value = response.substring(colonPos + 1);
        value.trim();

        int sessionId = value.toInt();

        if (sessionId > 0) {
          currentSessionId = sessionId;
          success = true;

          Serial.print("[HTTP] Session ID: ");
          Serial.println(currentSessionId);
        }
      }
    }

    if (!success) {
      Serial.println("[HTTP] Invalid session response");
    }

  } else {
    Serial.print("[HTTP] GET failed, code: ");
    Serial.println(httpCode);
  }

  http.end();
  return success;
}
    

void setup() {

  Serial.begin(
    115200
  );


  delay(
    1000
  );
  
  

  // UI init: same ST7789 rotation and SPI pins as verified LCD demo.
  initLCDUI();
  serviceLVGL();

  // ===================================================
  // I2C
  // ===================================================

  Wire.begin(
    SDA_PIN,
    SCL_PIN
  );


  Serial.println(
    "Initializing MAX30102..."
  );


  // ===================================================
  // SENSOR INIT
  // ===================================================

  if (

    !particleSensor.begin(
      Wire,
      I2C_SPEED_FAST
    )

  ) {

    Serial.println(
      "MAX30102 not found!"
    );


    setTextIfChanged(ui_LabelBPMStatus, "Sensor err");
    setTextIfChanged(ui_LabelSpO2Status, "MAX30102");
    setIconAnimation(ui_ImageBPMHeart, heartAnimating, false, 286, 380);
    setIconAnimation(ui_ImageSpO2Drop, dropAnimating, false, 272, 830);
    while (true) { serviceLVGL(); delay(10); }
  }


  Serial.println(
    "MAX30102 found."
  );


  // ===================================================
  // MAX30102 CONFIG
  // ===================================================

  byte ledBrightness =
    60;


  byte sampleAverage =
    4;


  // RED + IR
  byte ledMode =
    2;


  int sampleRate =
    100;


  int pulseWidth =
    411;


  int adcRange =
    4096;


  particleSensor.setup(

    ledBrightness,

    sampleAverage,

    ledMode,

    sampleRate,

    pulseWidth,

    adcRange

  );


  particleSensor.clearFIFO();


  Serial.println();

  Serial.println(
    "BPM + SpO2 ready."
  );


  Serial.println(
    "Place finger/wrist on sensor."
  );

  
  // Stage 1: Wi-Fi/NTP/HTTP OFF until LVGL + MAX30102 are verified.
  // To enable them after testing, set ENABLE_NETWORK=true in local_config.h.
  if (ENABLE_NETWORK) {
    WiFi.mode(WIFI_STA);
    WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
    Serial.println("Connecting WiFi...");
    const unsigned long wifiStart = millis();
    while (WiFi.status() != WL_CONNECTED && millis() - wifiStart < 8000) {
      serviceLVGL();
      delay(20);
    }
    if (WiFi.status() == WL_CONNECTED) {
      configTime(GMT_OFFSET_SEC, DAYLIGHT_OFFSET_SEC,
                 "pool.ntp.org", "time.google.com");
      Serial.println("NTP time configured");
      fetchMeasurementSession();
    } else {
      Serial.println("WiFi unavailable - clock not synced");
    }
  } else {
    Serial.println("Stage 1: WiFi/HTTP disabled. MAX30102 + LCD only.");
  }

  displayNoSignal();
}


    
// LOOP
    

void loop() {
  serviceLVGL();



  // READ FIFO



  particleSensor.check();


  while (
    particleSensor.available()
  ) {


    // GET RED + IR


    uint32_t redValue =
      particleSensor.getRed();


    uint32_t irValue =
      particleSensor.getIR();


    particleSensor.nextSample();


    // A. NO CONTACT


    if (
      irValue
      <
      IR_MIN_SIGNAL
    ) {

      signalStable =
        false;


      stableStartTime =
        0;


      previousIR =
        irValue;


      dcInitialized =
        false;

      // Xoa trang thai luu khi roi tay
hasSavedBPM = false;
hasSavedSpO2 = false;
      resetBPM();

      resetSpO2();


      displayNoSignal();


      continue;
    }


    // B. MOTION DETECTION

    if (
      previousIR != 0
    ) {

      long deltaIR =

        abs(
          (long)irValue
          -
          previousIR
        );


      if (
        deltaIR
        >
        MOTION_THRESHOLD
      ) {

        Serial.print(
          "Motion detected dIR="
        );


        Serial.println(
          deltaIR
        );


        signalStable =
          false;


        stableStartTime =
          0;


        resetSignalProcessing(
          irValue
        );


        resetBPM();

        resetSpO2();


        displayStabilizing();


        previousIR =
          irValue;


        continue;
      }
    }


    previousIR =
      irValue;


    // C. STABILIZATION


    if (
      !signalStable
    ) {

      if (
        stableStartTime
        ==
        0
      ) {

        stableStartTime =
          millis();


        resetSignalProcessing(
          irValue
        );


        resetBPM();

        resetSpO2();


        Serial.println(
          "Signal detected - stabilizing..."
        );


        displayStabilizing();
      }


      if (

        millis()
        -
        stableStartTime
        >=
        STABLE_TIME_REQUIRED

      ) {

        signalStable =
          true;


        lastBeatTime =
          0;


        lastTFTUpdate =
          0;


        Serial.println(
          "Signal stable - measuring..."
        );


        // Ban đầu:
        // Heart Rate = Measuring
        // SpO2       = Measuring
        displayResults();

      }

      else {

        continue;
      }
    }



    // D. BPM PROCESSING


    processBPMSample(
      irValue
    );



    // E. SpO2 SAMPLE


    addSpO2Sample(
      redValue,
      irValue
    );



    // F. SpO2 CALCULATION


    calculateSpO2();
  }


  // BPM VALIDITY TIMEOUT
// Kiểm tra độ mới của BPM khi đang có tín hiệu
if (signalStable) {
  checkBPMTimeout();
}

// Cập nhật giá trị đã lưu và trạng thái HOLD
updateTFTResults();

// Đồng hồ vẫn chạy mỗi giây
updateClock();
sendMeasurementToServer();
serviceLVGL();
  // if (
  //   signalStable
  // ) {

  //  checkBPMTimeout();  // Kiểm tra BPM hợp lệ

  // updateTFTResults();  // Cập nhật BPM và SpO2
  // }
  // updateClock();
}