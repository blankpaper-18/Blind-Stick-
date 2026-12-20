from datetime import datetime, timedelta, timezone
import os
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import warnings

from gpiozero import Button, Buzzer, DigitalInputDevice, DistanceSensor, LED, PWMOutputDevice
from gpiozero.exc import DeviceClosed, GPIODeviceClosed, PWMSoftwareFallback
from picamera2 import Picamera2
import pynmea2
from rich.console import Console
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
import serial
from ultralytics import YOLO

warnings.filterwarnings("ignore", category=PWMSoftwareFallback)

# BCM pins
ultrasonic = DistanceSensor(echo=24, trigger=23, max_distance=4.0)
danger_led = LED(22)
safe_led = LED(6)
night_led = LED(26)
buzzer = Buzzer(17)
vibration = PWMOutputDevice(27)
sos_button = Button(5, pull_up=True, hold_time=2.5, hold_repeat=False, bounce_time=0.1)

ldr_sensor = DigitalInputDevice(13)
ir_sensor = DigitalInputDevice(19)  # active low

GPS_PORT = "/dev/ttyAMA0"
try:
    gps_serial = serial.Serial(GPS_PORT, baudrate=9600, timeout=0.5)
except Exception as err:
    gps_serial = None
    print(f"GPS init failed: {err}")

BOT_TOKEN = os.getenv("BLIND_SOS_BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("BLIND_SOS_CHAT_ID", "").strip()
MODEL_PATH = os.getenv("YOLO_MODEL_PATH", "yolo26n.pt").strip()
CONF_THRESH = float(os.getenv("YOLO_CONF", "0.45"))
CAM_DELAY = float(os.getenv("YOLO_INTERVAL_SEC", "0.6"))

DANGER_LABELS = {"person", "bicycle", "car", "motorcycle", "bus", "truck", "dog"}
IST = timezone(timedelta(hours=5, minutes=30))

console = Console()
stop_flag = threading.Event()
lock = threading.Lock()
sos_running = False
last_speech = 0.0
speech_proc = None

state = {
    "gps_status": "[yellow]Waiting for fix...[/yellow]",
    "lat": "0.000000",
    "lat_dir": "N",
    "lon": "0.000000",
    "lon_dir": "E",
    "alt": "0.0 m",
    "sats": "0",
    "hdop": "N/A",
    "speed": "0.0 km/h",
    "time_ist": "N/A",
    "maps_url": "https://maps.google.com/?q=0.000000,0.000000",
    "has_fix": False,
    "distance": "Scanning...",
    "ir": "[green]Clear[/green]",
    "light": "[yellow]Checking...[/yellow]",
    "night_led": "[dim]OFF[/dim]",
    "vision": "[dim]Starting...[/dim]",
    "zone": "[green]SAFE ZONE[/green]",
    "sos": "[dim]Hold 2.5s for SOS[/dim]",
}


def say(msg, gap=0.0):
    global speech_proc, last_speech
    now = time.monotonic()
    if gap > 0 and now - last_speech < gap:
        return
    if speech_proc is not None and speech_proc.poll() is None:
        return

    cmd = None
    if shutil.which("espeak"):
        cmd = ["espeak", msg]
    elif shutil.which("spd-say"):
        cmd = ["spd-say", msg]
    if cmd:
        last_speech = now
        speech_proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def send_telegram(text):
    if not BOT_TOKEN or not CHAT_ID:
        return "local only"
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    data = urllib.parse.urlencode({"chat_id": CHAT_ID, "text": text}).encode("utf-8")
    try:
        req = urllib.request.Request(url, data=data, method="POST")
        with urllib.request.urlopen(req, timeout=5) as r:
            return "sent" if r.status == 200 else f"http {r.status}"
    except Exception as exc:
        return f"failed: {exc}"


def gps_worker():
    if not gps_serial:
        with lock:
            state["gps_status"] = "[red]No serial port[/red]"
        return

    while not stop_flag.is_set():
        try:
            raw = gps_serial.readline().decode("ascii", errors="replace").strip()
            if not raw.startswith("$"):
                continue

            if raw.startswith(("$GPGGA", "$GNGGA")):
                msg = pynmea2.parse(raw)
                with lock:
                    state["sats"] = str(msg.num_sats or 0)
                    state["hdop"] = str(msg.horizontal_dil or "N/A")
                    if msg.altitude is not None:
                        state["alt"] = f"{msg.altitude} {msg.altitude_units or 'M'}"

                    if int(msg.gps_qual or 0) > 0 and msg.latitude != 0.0 and msg.longitude != 0.0:
                        lat = round(abs(msg.latitude), 6)
                        lon = round(abs(msg.longitude), 6)
                        lat_dir = msg.lat_dir or ("N" if msg.latitude >= 0 else "S")
                        lon_dir = msg.lon_dir or ("E" if msg.longitude >= 0 else "W")
                        signed_lat = -lat if lat_dir == "S" else lat
                        signed_lon = -lon if lon_dir == "W" else lon

                        state["has_fix"] = True
                        state["gps_status"] = "[bold green]3D GPS FIX LOCKED[/bold green]"
                        state["lat"] = f"{lat:.6f}"
                        state["lat_dir"] = lat_dir
                        state["lon"] = f"{lon:.6f}"
                        state["lon_dir"] = lon_dir
                        state["maps_url"] = f"https://maps.google.com/?q={signed_lat:.6f},{signed_lon:.6f}"
                    else:
                        state["has_fix"] = False
                        state["gps_status"] = "[yellow]Searching satellites...[/yellow]"

            elif raw.startswith(("$GPRMC", "$GNRMC")):
                msg = pynmea2.parse(raw)
                with lock:
                    if msg.spd_over_grnd is not None:
                        state["speed"] = f"{float(msg.spd_over_grnd) * 1.852:.1f} km/h"
                    if msg.timestamp:
                        d = getattr(msg, "datestamp", None) or datetime.now(timezone.utc).date()
                        ist = datetime.combine(d, msg.timestamp, tzinfo=timezone.utc).astimezone(IST)
                        state["time_ist"] = ist.strftime("%I:%M:%S %p IST")
        except Exception:
            continue


def cam_worker():
    model = YOLO(MODEL_PATH)
    cam = Picamera2()
    cfg = cam.create_preview_configuration(main={"size": (640, 480), "format": "RGB888"})
    cam.configure(cfg)
    cam.start()

    try:
        while not stop_flag.is_set():
            frame = cam.capture_array()
            res = model.predict(frame, imgsz=416, conf=CONF_THRESH, verbose=False)[0]
            names = res.names or {}
            boxes = res.boxes

            seen = []
            hits = []
            if boxes is not None:
                for cid in boxes.cls.tolist():
                    label = names.get(int(cid), str(int(cid)))
                    seen.append(label)
                    if label in DANGER_LABELS:
                        hits.append(label)

            with lock:
                if hits:
                    state["vision"] = f"[bold red]{', '.join(sorted(set(hits))[:3])}[/bold red]"
                    active_sos = sos_running
                elif seen:
                    state["vision"] = f"[cyan]{', '.join(sorted(set(seen))[:3])}[/cyan]"
                    active_sos = True
                else:
                    state["vision"] = "[green]Clear[/green]"
                    active_sos = True

            if hits and not active_sos:
                say(f"{hits[0]} ahead", gap=3.0)

            stop_flag.wait(CAM_DELAY)
    finally:
        try:
            cam.stop()
            cam.close()
        except Exception:
            pass


def sos_worker():
    global sos_running
    try:
        if stop_flag.is_set():
            return
        with lock:
            snap = dict(state)
            stamp = datetime.now(IST).strftime("%I:%M:%S %p IST")
            state["sos"] = f"[bold red]SOS ACTIVE ({stamp})[/bold red]"

        say("SOS alert triggered")
        try:
            safe_led.off()
            for _ in range(3):
                if stop_flag.is_set():
                    break
                danger_led.on()
                buzzer.on()
                vibration.value = 0.75
                if stop_flag.wait(0.18):
                    break
                danger_led.off()
                buzzer.off()
                vibration.off()
                if stop_flag.wait(0.12):
                    break
        except (DeviceClosed, GPIODeviceClosed):
            return

        link = snap["maps_url"] if snap["has_fix"] else "https://maps.google.com"
        body = (
            f"SOS ALERT from Smart Blind Stick at {stamp}\n"
            f"Fix: {'Yes' if snap['has_fix'] else 'No / Last known'}\n"
            f"Coords: {snap['lat']} {snap['lat_dir']}, {snap['lon']} {snap['lon_dir']}\n"
            f"Map: {link}"
        )
        status = send_telegram(body)
        if not stop_flag.is_set():
            with lock:
                state["sos"] = f"[bold red]SOS ({status})[/bold red]"
    finally:
        with lock:
            sos_running = False


def on_sos_hold():
    global sos_running
    if stop_flag.is_set():
        return
    with lock:
        if sos_running:
            return
        sos_running = True
    threading.Thread(target=sos_worker, daemon=True).start()


sos_button.when_held = on_sos_hold


def light_worker():
    while not stop_flag.is_set():
        try:
            dark = ldr_sensor.is_active
            if stop_flag.is_set():
                break
            if dark:
                night_led.on()
                with lock:
                    state["light"] = "[cyan]Dark[/cyan]"
                    state["night_led"] = "[bold white]ON[/bold white]"
            else:
                night_led.off()
                with lock:
                    state["light"] = "[yellow]Bright[/yellow]"
                    state["night_led"] = "[dim]OFF[/dim]"
        except (DeviceClosed, GPIODeviceClosed):
            break
        stop_flag.wait(0.2)


def range_worker():
    while not stop_flag.is_set():
        try:
            raw = ultrasonic.distance
            ir_hit = not ir_sensor.value
        except (DeviceClosed, GPIODeviceClosed):
            break

        if stop_flag.is_set():
            break

        if raw is None:
            dist_txt = "No echo"
            dist_cm = 999.0
        else:
            dist_cm = round(raw * 100, 1)
            dist_txt = f"{dist_cm} cm"

        ir_txt = "[bold red]OBSTACLE[/bold red]" if ir_hit else "[green]Clear[/green]"

        with lock:
            state["distance"] = dist_txt
            state["ir"] = ir_txt
            paused = sos_running

        if paused:
            stop_flag.wait(0.1)
            continue

        try:
            if dist_cm <= 40 or ir_hit:
                reason = "IR" if ir_hit and dist_cm > 40 else "<40cm"
                with lock:
                    state["zone"] = f"[bold red]DANGER ({reason})[/bold red]"
                safe_led.off()
                danger_led.on()
                buzzer.on()
                vibration.value = 0.6
                stop_flag.wait(0.1)
            elif dist_cm <= 100:
                with lock:
                    state["zone"] = "[bold yellow]CAUTION[/bold yellow]"
                safe_led.off()
                danger_led.on()
                buzzer.on()
                vibration.value = 0.5
                if stop_flag.wait(0.15):
                    break
                danger_led.off()
                buzzer.off()
                vibration.off()
                stop_flag.wait(0.15)
            else:
                with lock:
                    state["zone"] = "[bold green]SAFE[/bold green]"
                danger_led.off()
                safe_led.on()
                buzzer.off()
                vibration.off()
                stop_flag.wait(0.1)
        except (DeviceClosed, GPIODeviceClosed):
            break


def render_ui():
    with lock:
        s = dict(state)

    tbl = Table(show_header=False, box=None, padding=(0, 2))
    tbl.add_column("Metric", style="bold cyan", width=18)
    tbl.add_column("Value", style="bold white")

    tbl.add_row("Ultrasonic", s["distance"])
    tbl.add_row("IR Sensor", s["ir"])
    tbl.add_row("Light", s["light"])
    tbl.add_row("Night LED", s["night_led"])
    tbl.add_row("YOLO", s["vision"])
    tbl.add_row("Zone", s["zone"])
    tbl.add_row("SOS", s["sos"])
    tbl.add_row("", "")
    tbl.add_row("GPS", s["gps_status"])
    tbl.add_row("Time (IST)", s["time_ist"])
    tbl.add_row("Lat", f"[green]{s['lat']}° {s['lat_dir']}[/green]")
    tbl.add_row("Lon", f"[green]{s['lon']}° {s['lon_dir']}[/green]")
    tbl.add_row("Alt", s["alt"])
    tbl.add_row("Speed", s["speed"])
    tbl.add_row("Sats", f"[magenta]{s['sats']}[/magenta]")
    tbl.add_row("HDOP", s["hdop"])
    tbl.add_row("Maps", f"[underline blue]{s['maps_url']}[/]")

    return Panel(tbl, title="Smart Cane", subtitle="Hold SOS 2.5s | Ctrl+C to quit", border_style="cyan")


if __name__ == "__main__":
    workers = [
        threading.Thread(target=gps_worker, daemon=True),
        threading.Thread(target=light_worker, daemon=True),
        threading.Thread(target=range_worker, daemon=True),
        threading.Thread(target=cam_worker, daemon=True),
    ]
    for w in workers:
        w.start()

    try:
        with Live(render_ui(), console=console, refresh_per_second=4) as live:
            while not stop_flag.wait(0.25):
                live.update(render_ui())
    except KeyboardInterrupt:
        pass
    finally:
        stop_flag.set()
        for w in workers:
            w.join(timeout=1.5)
        if speech_proc is not None and speech_proc.poll() is None:
            speech_proc.terminate()
        for dev in (safe_led, danger_led, night_led, buzzer, vibration, sos_button, ldr_sensor, ir_sensor, ultrasonic):
            try:
                dev.close()
            except Exception:
                pass
        if gps_serial:
            try:
                gps_serial.close()
            except Exception:
                pass
