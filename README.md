# Smart Blind Stick

A Raspberry Pi-based assistive stick that pairs real-time sensor feedback with lightweight edge vision. The goal is to keep safety-critical obstacle detection fast and deterministic on hardware (ultrasonic + IR), while running a YOLO model on a background thread for semantic context like spotting a person, car, or dog ahead.

## Files in This Repo

- cane_monitor.py: Full build with sensors, GPS, Telegram SOS, and Picamera2 + YOLO object detection.
- stick_monitor.py: Lightweight sensor-only build without camera or YOLO overhead (useful for testing wiring or saving battery).
- requirements.txt: Python dependencies.
- .env.example: Environment variable template for Telegram SOS and YOLO settings.

## Why It's Built This Way

Running everything sequentially on a Pi blocks distance alerts whenever the camera runs inference. To keep latency low, the script splits the workload across four daemon threads sharing a lock-protected state dictionary:

- Range thread (HC-SR04 + HW-201 IR): Fast loop driving the LEDs, active buzzer, and coin vibration motor.
  - <= 40 cm or IR hit: continuous danger alert
  - 40-100 cm: pulsed caution alert
  - > 100 cm: safe zone (green LED)
- Vision thread (Picamera2 + YOLO): Captures 640x480 RGB frames, runs inference at imgsz=416, and calls out priority classes over connected earbuds with a 3-second speech cooldown so it doesn't spam the user.
- GPS thread (NEO-6M over UART): Parses GGA/RMC NMEA sentences for live coordinates, altitude, speed, HDOP, satellite count, IST time, and a direct Google Maps link.
- Light thread (LDR): Flips a clear visibility LED on when it gets dark.

Holding the SOS button for 2.5 seconds triggers a distinct 3-pulse confirmation, speaks a prompt, and sends the latest GPS coordinates and map link to Telegram (if configured via environment variables).

## Vision Pipeline (Picamera2 + YOLO)

Ultrasonic and IR sensors are great for telling you something is 50 cm away, but they can't tell a wall apart from a parked bike or a person walking toward you. That's why I layered a lightweight YOLO detector on top using picamera2 and ultralytics.

### Why It Runs Separately from the Sensors

Running object detection on a Raspberry Pi CPU is slow compared to reading a GPIO pin. If inference ran inside the main loop, a single forward pass would stall the buzzer and vibration motor. Keeping cam_worker() on its own daemon thread means:

- Range alerts (HC-SR04 + HW-201 IR) stay responsive even when the CPU is busy.
- The vision thread only updates a lock-protected state dictionary and triggers speech cues (espeak / spd-say) through a 3-second cooldown.

### Model and Inference Trade-offs

- Input resolution (imgsz=416): picamera2 captures 640x480 RGB888 frames, and Ultralytics resizes down to 416 for inference. Dropping from 640 to 416 gave noticeably lower latency on CPU while still picking up large navigation hazards reliably.
- Confidence threshold (YOLO_CONF=0.45): Tuned to cut down on false positives in indoor lighting without missing obvious obstacles. Lowering it below about 0.35 triggered too many noisy labels on cluttered backgrounds.
- Throttling (YOLO_INTERVAL_SEC=0.6): Instead of maxing out the Pi CPU back-to-back, the loop sleeps 0.6s between frames. That keeps thermals and battery draw manageable for a portable build.
- Priority class filtering: Running COCO gives 80 classes, most of which aren't urgent while walking. Alerts are filtered down to a small set: person, bicycle, car, motorcycle, bus, truck, dog. Other detected objects still show up on the terminal dashboard in cyan, while priority hazards trigger red status text and a spoken warning.

### Known Limitations

- Low light and motion blur: The CSI camera struggles in dim corridors or while the stick is swinging quickly. The LDR-controlled clear LED helps slightly at close range, though it's mainly for visibility.
- Monocular depth: YOLO gives 2D bounding boxes, not distance. Proximity is inferred from the ultrasonic and IR sensors rather than fused with box area or a depth model.

## Hardware and Wiring (BCM Pinout)

| Component | Pin (BCM) | Notes |
| --- | --- | --- |
| HC-SR04 Ultrasonic | ECHO: 24, TRIG: 23 | Max distance set to 4.0 m |
| HW-201 IR Sensor | 19 | Active-LOW obstacle detection |
| LDR Module (DO) | 13 | Auto night visibility LED |
| Danger LED (Red) | 22 | Caution / Danger indicator |
| Safe LED (Green) | 6 | Clear path indicator |
| Night LED (Clear 5mm) | 26 | Turns on in low light |
| Active Buzzer | 17 | Audio zone and SOS alerts |
| Coin Vibration Motor | 27 | Driven via BC547B NPN transistor (PWM) |
| SOS Push Button | 5 | Pull-up, 2.5s hold to prevent false triggers |
| NEO-6M GPS | /dev/ttyAMA0 | 9600 baud serial |
| Camera | CSI Port | Picamera2 (RGB888) |

## Setup on Raspberry Pi

Because picamera2 relies on system-level packages, create the virtual environment with --system-site-packages:

python3 -m venv --system-site-packages .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env

For spoken alerts, install espeak:

sudo apt install -y espeak

## Configuration

Set options in .env (or export them in your shell):

BLIND_SOS_BOT_TOKEN=your_telegram_bot_token
BLIND_SOS_CHAT_ID=your_chat_id
YOLO_MODEL_PATH=yolo26n.pt
YOLO_CONF=0.45
YOLO_INTERVAL_SEC=0.6

Leaving the Telegram variables blank keeps SOS working locally (LED, buzzer, vibration, and voice prompt). On a Raspberry Pi CPU, tweaking YOLO_INTERVAL_SEC and imgsz lets you balance detection freshness against CPU heat and battery drain.

## Running It

Full build with Picamera2 and YOLO:

python stick_monitor.py

Sensor-only build without camera/YOLO:

python stick_monitor1.0.py

The terminal renders a live rich dashboard with sensor states, YOLO detections (in cane_monitor.py), GPS lock info, and a clickable Maps link. Press Ctrl+C to shut down cleanly and release all GPIO pins and the camera.

## What's Next

- Exporting the YOLO weights to NCNN or INT8 to cut inference latency further on Pi CPU
- Adding a systemd service so it starts automatically on boot
- Logging GPS tracks locally for offline debugging when cellular or Wi-Fi drops
