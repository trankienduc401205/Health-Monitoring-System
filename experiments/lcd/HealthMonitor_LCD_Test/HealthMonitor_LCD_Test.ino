// Standalone LCD UI preview for ESP32-C3 SuperMini + ST7789 240x240.
// No MAX30102, WiFi, HTTP, Flask, secrets, or external APIs.
// Requires LVGL 8.3.x, Adafruit GFX Library, Adafruit ST7735 and ST7789 Library.
// Configure lv_conf.h: LV_COLOR_DEPTH 16; LV_COLOR_16_SWAP 0;
// LV_FONT_MONTSERRAT_12/16/28 enabled (set to 1).

#include <Arduino.h>
#include <SPI.h>
#include <Adafruit_GFX.h>
#include <Adafruit_ST7789.h>
#include <lvgl.h>
#include "src/ui/ui.h"

static constexpr int LCD_W = 240;
static constexpr int LCD_H = 240;
static constexpr int TFT_RST = 2;
static constexpr int TFT_DC = 3;
static constexpr int TFT_SCLK = 4;
static constexpr int TFT_MOSI = 6;
static constexpr int TFT_CS = 7;

SPIClass spiTFT(FSPI);
Adafruit_ST7789 tft(&spiTFT, TFT_CS, TFT_DC, TFT_RST);

static lv_disp_draw_buf_t drawBuf;
static lv_color_t pixelBuffer[LCD_W * 16]; // ~7.5 KB for LV_COLOR_DEPTH=16
static uint32_t lastTickMs = 0;
static bool resultShown = false;

static void flushLCD(lv_disp_drv_t * display, const lv_area_t * area, lv_color_t * px) {
  const uint16_t w = (uint16_t)(area->x2 - area->x1 + 1);
  const uint16_t h = (uint16_t)(area->y2 - area->y1 + 1);
  tft.startWrite();
  tft.setAddrWindow(area->x1, area->y1, w, h);
  // LVGL's RGB565 data, non-swapped, as required by exported UI.
  tft.writePixels((uint16_t *)px, (uint32_t)w * h, true, false);
  tft.endWrite();
  lv_disp_flush_ready(display);
}

static void zoomImage(void * obj, int32_t zoom) {
  lv_img_set_zoom((lv_obj_t *)obj, (uint16_t)zoom);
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

static void showWaitingState() {
  lv_obj_add_flag(ui_LabelBPMValue, LV_OBJ_FLAG_HIDDEN);
  lv_obj_add_flag(ui_LabelSpO2Value, LV_OBJ_FLAG_HIDDEN);
  lv_obj_clear_flag(ui_ImageBPMHeart, LV_OBJ_FLAG_HIDDEN);
  lv_obj_clear_flag(ui_ImageSpO2Drop, LV_OBJ_FLAG_HIDDEN);
  lv_label_set_text(ui_LabelBPMStatus, "Measuring");
  lv_label_set_text(ui_LabelSpO2Status, "Measuring");
  lv_img_set_zoom(ui_ImageBPMHeart, 256);
  lv_img_set_zoom(ui_ImageSpO2Drop, 256);
  animateIcon(ui_ImageBPMHeart, 286, 380);
  animateIcon(ui_ImageSpO2Drop, 272, 830);
}

static void showExampleValues() {
  lv_anim_del(ui_ImageBPMHeart, zoomImage);
  lv_anim_del(ui_ImageSpO2Drop, zoomImage);
  lv_obj_add_flag(ui_ImageBPMHeart, LV_OBJ_FLAG_HIDDEN);
  lv_obj_add_flag(ui_ImageSpO2Drop, LV_OBJ_FLAG_HIDDEN);
  lv_label_set_text(ui_LabelBPMValue, "78");
  lv_label_set_text(ui_LabelSpO2Value, "98");
  lv_obj_clear_flag(ui_LabelBPMValue, LV_OBJ_FLAG_HIDDEN);
  lv_obj_clear_flag(ui_LabelSpO2Value, LV_OBJ_FLAG_HIDDEN);
  lv_label_set_text(ui_LabelBPMStatus, "beats/min");
  lv_label_set_text(ui_LabelSpO2Status, "%");
}

void setup() {
  Serial.begin(115200);
  spiTFT.begin(TFT_SCLK, -1, TFT_MOSI, TFT_CS);
  tft.init(LCD_W, LCD_H);
  tft.setRotation(1); // Preserve orientation in previous Adafruit_ST7789 firmware.
  tft.fillScreen(ST77XX_BLACK);

  lv_init();
  lv_disp_draw_buf_init(&drawBuf, pixelBuffer, nullptr, LCD_W * 16);
  static lv_disp_drv_t drv;
  lv_disp_drv_init(&drv);
  drv.hor_res = LCD_W;
  drv.ver_res = LCD_H;
  drv.flush_cb = flushLCD;
  drv.draw_buf = &drawBuf;
  lv_disp_drv_register(&drv);

  ui_init();
  showWaitingState();
  lastTickMs = millis();
  Serial.println("LCD UI test: alternating waiting / sample values; NO live health data.");
}

void loop() {
  const uint32_t now = millis();
  lv_tick_inc(now - lastTickMs);
  lastTickMs = now;

  // Simulated display states, switching every six seconds.
  const bool showResult = ((now / 6000UL) % 2UL) == 1UL;
  if (showResult != resultShown) {
    resultShown = showResult;
    if (showResult) showExampleValues();
    else showWaitingState();
  }

  // Simulated clock: elapsed time only, NOT NTP.
  static uint32_t lastClockSecond = UINT32_MAX;
  const uint32_t seconds = now / 1000UL;
  if (seconds != lastClockSecond) {
    lastClockSecond = seconds;
    char clockText[9];
    snprintf(clockText, sizeof(clockText), "%02lu:%02lu:%02lu",
             (unsigned long)((seconds / 3600UL) % 24UL),
             (unsigned long)((seconds / 60UL) % 60UL),
             (unsigned long)(seconds % 60UL));
    lv_label_set_text(ui_LabelClock, clockText);
  }

  lv_timer_handler();
  delay(5);
}
