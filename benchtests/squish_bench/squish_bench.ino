#include <Adafruit_ADS1X15.h>
#include <algorithm>
#include <Arduino.h>
#include <ArduinoJson.h>
#include <cmath>
#include <etl/array.h>
#include <etl/vector.h>
#include <ok_little_layout.h>
#include <ok_logging.h>
#include <ok_micro_dock.h>
#include <U8g2lib.h>

#include <blub_clock_util.h>
#include <blub_warnings.h>

using namespace etl::chrono;
using namespace etl::chrono_literals;

static OkLoggingContext const OK_CONTEXT("squish_bench");

static float constexpr SMOOTH_MIX = 0.01f;  // updated 10ms
static float constexpr BASE_MIX = 0.005f;   // updated 10ms
static float constexpr MOVE_G = 0.5f;
static float constexpr STEP_ON_G = 3.0f;
static float constexpr STEP_OFF_G = 2.0f;
static float constexpr STEP_OFF_FRAC = 0.5f;
static auto constexpr STEP_RESET_TIME = 10_s;

struct Squish {
  int reader;
  int channel;
  float V = -1.0f;
  float G = -1.0f;
  float smooth_G = -1.0f;
  float base_G = -1.0f;
};

struct Reader {
  int address;
  etl::array<int, 4> channels = {-1, -1, -1, -1};
  Adafruit_ADS1115 adc;
  int active_channel = -1;
};

static etl::array readers{ Reader{0x48}, Reader{0x49} };

static etl::array squishes{
  Squish{0, 0}, Squish{0, 1}, Squish{0, 2},
  Squish{1, 0}, Squish{1, 1}, Squish{1, 2},
};

int v_cpu_reader = 0, v_cpu_channel = 3;
int v_adc_reader = 1, v_adc_channel = 3;

static steady_clock::time_point last_loop_time = {};
static steady_clock::time_point next_sensor_time = {};
static steady_clock::time_point next_print_time = {};

static steady_clock::time_point last_move_time = {};
static float total_G = 0.0f;
static float total_smooth_G = 0.0f;
static float total_trigger_G = 0.0f;
static bool step_active = false;

void loop() {
  auto const loop_time = steady_clock::now();
  if (last_loop_time > steady_clock::time_point{}) {
    auto const delay = loop_time - last_loop_time;
    if (delay > 8_ms) OK_ERROR("loop time %lld ms", raw_count<millis64>(delay));
  }
  last_loop_time = loop_time;

  for (auto& r : readers) {
    if (r.active_channel >= 0) {
      if (!r.adc.conversionComplete()) continue;
      r.channels[r.active_channel] = r.adc.getLastConversionResults();
    }
    r.active_channel = (r.active_channel + 1) % r.channels.size();
    r.adc.startADCReading(MUX_BY_CHANNEL[r.active_channel], false);
  }

  if (loop_time > next_sensor_time) {
    next_sensor_time = std::max(loop_time + 5_ms, next_sensor_time + 10_ms);

    total_G = total_smooth_G = 0.0f;
    for (auto& sq : squishes) {
      auto const counts = readers[sq.reader].channels[sq.channel];
      if (counts < 0) continue;
      sq.V = counts * 187.5e-6f;
      sq.G = std::abs(sq.V - 1.65f) * (1.0f / 4.0e-3f);
      if (sq.smooth_G < 0.0f || sq.base_G < 0.0f) {
        OK_NOTE("ADC%d.%d init %.1fG", sq.reader, sq.channel, sq.G);
        sq.smooth_G = sq.base_G = sq.G;
        last_move_time = loop_time;
      } else {
        sq.smooth_G = (1.0f - SMOOTH_MIX) * sq.smooth_G + SMOOTH_MIX * sq.G;
        if (std::abs(sq.G - sq.smooth_G) > MOVE_G) {
          last_move_time = loop_time;
        }
      }

      total_G += std::max(0.0f, sq.G - sq.base_G);
      total_smooth_G += std::max(0.0f, sq.smooth_G - sq.base_G);
    }

    if (step_active) {
      total_trigger_G = std::max(STEP_OFF_G, STEP_OFF_FRAC * total_smooth_G);
    } else {
      total_trigger_G = STEP_ON_G;
    }
    step_active = (total_G >= total_trigger_G);

    if (step_active && loop_time > last_move_time + STEP_RESET_TIME) {
      OK_ERROR("step timeout");
      for (auto& sq : squishes) sq.base_G = sq.smooth_G;
      step_active = false;
    }

    if (!step_active) {
      for (auto& sq : squishes)  {
        sq.base_G = (1.0f - BASE_MIX) * sq.base_G + BASE_MIX * sq.G;
      }
    }
  }

  if (loop_time > next_print_time) {
    next_print_time = loop_time + 100_ms;

    JsonDocument doc;
    doc["t"] = raw_count<secf>(loop_time);
    doc["mf"] = (last_move_time >= loop_time - 100_ms);
    doc["sf"] = step_active;
    doc["tG"] = total_G;
    doc["tsG"] = total_smooth_G;
    doc["ttG"] = total_trigger_G;
    doc["vcc_adc"] = readers[v_adc_reader].channels[v_adc_channel] * 187.5e-6f;
    doc["vcc_cpu"] = readers[v_cpu_reader].channels[v_cpu_channel] * 187.5e-6f;
    auto sq_outs = doc["sq"].to<JsonArray>();
    for (auto& sq : squishes) {
      auto sq_out = sq_outs.add<JsonObject>();
      if (sq.G >= 0.0f) {
        sq_out["V"] = sq.V;
        sq_out["G"] = sq.G;
        sq_out["sG"] = sq.smooth_G;
        sq_out["bG"] = sq.base_G;
      }
    }

    Serial.print("$/squish_bench|");
    serializeJson(doc, Serial);
    Serial.println();
  }
}

void setup() {
  ok_serial_begin();
  OK_NOTE("BLUB Squish Bench Test");
  ok_dock_init_feather_v8();
  ok_dock_layout->line_printf(0, "\v\f7\1Squish Bench");

  for (auto& r : readers) {
    OK_NOTE("ADS1115[0x%02x] starting", r.address);
    while (!r.adc.begin(r.address)) {
      OK_ERROR("ADS1115[0x%02x] initialization failed...", r.address);
      delay(500);
    }
    r.adc.setDataRate(RATE_ADS1115_475SPS);
  }
}
