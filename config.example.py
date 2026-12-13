# ============================================================
#  config.py - Pothos Smart greenhouse (MicroPython port)
#  Same values as Pothos_Smart_v4.ino
# ============================================================

# --- WiFi access point (phone connects to this) ---
AP_SSID = "Pothos_Smart"
AP_PASSWORD = "12345678"
AP_IP = "192.168.4.1"

# --- Pins ---
# ESP32-C3 Super Mini: sensor on GPIO4 is OK.
# Classic ESP32 (WROOM-32): move sensor AOUT wire to GPIO33
# and set SENSOR_PIN = 33 (GPIO4 is ADC2, unusable with WiFi).
SENSOR_PIN = 4     # soil moisture sensor AOUT
PUMP_PIN = 5       # pump relay / LED
LED_PIN = None     # None = auto (C3 Super Mini: GPIO8, else GPIO2)

# --- Safety: manual pump auto-off limit (5 minutes) ---
MANUAL_MAX_MS = 300000
