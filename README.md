# Pothos Smart Greenhouse

[توضیحات کامل فارسی](README-fa.md)

A smart mini greenhouse on the ESP32-C3 Super Mini, written in
MicroPython. It reads soil moisture and waters the plant
automatically, with a Persian web page served by the board itself.

## Features

- Automatic watering with dry/wet thresholds, watering time and
  pause between cycles; the first dry reading waters immediately
- Safety: daily watering cap and fault lockout after 4 waterings
  with no moisture rise (sensor, pump or tank problem)
- Persian web UI at `http://192.168.4.1` over the board's own
  WiFi access point (`Pothos_Smart`) with captive portal
- 7 plant presets, fully editable settings, sensor calibration
- 24-hour moisture chart, watering history, next-watering countdown
- Settings persist in flash across power loss

## Hardware

- ESP32-C3 Super Mini (classic ESP32 also supported)
- Soil moisture sensor analog output on GPIO4
  (GPIO33 on classic ESP32)
- Pump / pump relay on GPIO5
- Status LED on GPIO8

## Install

1. Flash MicroPython for ESP32-C3 (tested with v1.29.0).
2. Copy `config.example.py` to `config.py` and set your own
   WiFi name and password.
3. Save `main.py`, `config.py` and `page.html` to the board
   (for example with Thonny), then reset the board.
4. Connect to the `Pothos_Smart` WiFi and open
   `http://192.168.4.1`.

## Author

Javad Hamidi-Rad — ElectrooVibe
