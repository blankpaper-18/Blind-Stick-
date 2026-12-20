# Smart Blind Stick

A Raspberry Pi-based assistive stick that pairs real-time sensor feedback with lightweight edge vision. The idea was to keep safety-critical obstacle detection fast and deterministic on hardware (ultrasonic + IR), while running a YOLO model on a background thread for semantic context like spotting a person, car, or dog ahead.

## Why It's Built This Way

Running everything sequentially on a Pi blocks your distance alerts whenever the camera runs inference. To keep latency low, `cane_monitor.py` splits the workload across four daemon threads sharing a lock-protected state dictionary:

- **Range thread (`HC-SR04` + `HW-201 IR`):** Fast loop driving the LEDs, active buzzer, and coin vibration motor.
  - `<= 40 cm` or IR hit: continuous danger alert
  - `40–100 cm`: pulsed caution alert
  - `> 100 cm`: safe zone (green LED)
- **Vision thread (`Picamera2` + `YOLO`):** Captures `640x480` RGB frames, runs inference at `imgsz=416`, and calls out priority classes (`person`, `bicycle`, `car`, `motorcycle`, `bus`, `truck`, `dog`) over connected earbuds with a 3-second speech cooldown so it doesn't spam the user.
- **GPS thread (`NEO-6M` over UART):** Parses `GGA`/`RMC` NMEA sentences for live coordinates, altitude, speed, HDOP, satellite count, IST time, and a direct Google Maps link.
- **Light thread (`LDR`):** Flips a clear visibility LED on when it gets dark.

Holding the **SOS button for 2.5 seconds** triggers a distinct 3-pulse confirmation, speaks a prompt, and sends the latest GPS coordinates and map link to Telegram (if configured via environment variables).

## Hardware & Wiring (BCM Pinout)

| Component | Pin (BCM) | Notes |
| --- | --- | --- |
| HC-SR04 Ultrasonic | `ECHO: 24`, `TRIG: 23` | Max distance set to `4.0 m` |
| HW-201 IR Sensor | `19` | Active-LOW obstacle detection |
| LDR Module (DO) | `13` | Auto night visibility LED |
| Danger LED (Red) | `22` | Caution / Danger indicator |
| Safe LED (Green) | `6` | Clear path indicator |
| Night LED (Clear 5mm) | `26` | Turns on in low light |
| Active Buzzer | `17` | Audio zone & SOS alerts |
| Coin Vibration Motor | `27` | Driven via BC547B NPN transistor (PWM) |
| SOS Push Button | `5` | Pull-up, 2.5s hold to prevent false triggers |
| NEO-6M GPS | `/dev/ttyAMA0` | `9600` baud serial |
| Camera | CSI Port | `Picamera2` (`RGB888`) |

## Setup on Raspberry Pi

Because `picamera2` relies on system-level packages, create the virtual environment with `--system-site-packages`:
