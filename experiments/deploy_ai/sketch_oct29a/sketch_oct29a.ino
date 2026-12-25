
#include <Arduino.h>

// Linear Regression v1
const float W1 = 0.1181870552f;
const float W2 = 0.5001258455f;
const float B  = 27.9688256396f;

// Predict next BPM
float predictBPM(float bpmPrev, float bpmCurrent) {
  return W1 * bpmPrev + W2 * bpmCurrent + B;
}

void setup() {
  Serial.begin(115200);
  delay(1500);

  // Test inputs
  float bpmPrev = 70.0f;
  float bpmCurrent = 80.0f;

  float predicted = predictBPM(bpmPrev, bpmCurrent);

  Serial.println("=== ESP32-C3 LINEAR REGRESSION V1 ===");

  Serial.print("Previous BPM: ");
  Serial.println(bpmPrev, 2);

  Serial.print("Current BPM: ");
  Serial.println(bpmCurrent, 2);

  Serial.print("Predicted BPM: ");
  Serial.println(predicted, 2);
}

void loop() {
  // Inference test only
}
