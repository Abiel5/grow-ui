import os
from dotenv import load_dotenv

load_dotenv()

UI_USER      = os.environ.get("UI_USER", "admin")
UI_PASS      = os.environ.get("UI_PASS", "")

# The header link to Mycodo opens this page on the same host as grow-ui. The ID is the
# "Grow" dashboard; set it to /dashboard to open Mycodo's default dashboard instead.
MYCODO_DASHBOARD_PATH = os.environ.get(
    "MYCODO_DASHBOARD_PATH", "/dashboard/43445657-f0e4-4740-97ad-cff4011f5fbc")

MQTT_HOST         = os.environ.get("MQTT_HOST", "10.0.0.232")
MQTT_PORT         = int(os.environ.get("MQTT_PORT", "1883"))
MQTT_USER         = os.environ.get("MQTT_USER", "")
MQTT_PASS         = os.environ.get("MQTT_PASS", "")
MQTT_CMD_TOPIC    = os.environ.get("MQTT_CMD_TOPIC", "esp32/pump/cmd")
MQTT_RESP_TOPIC   = os.environ.get("MQTT_RESP_TOPIC", "esp32/pump/resp")
MQTT_STATUS_TOPIC = os.environ.get("MQTT_STATUS_TOPIC", "esp32/pump/status")

SENSOR_CMD_TOPIC    = os.environ.get("SENSOR_CMD_TOPIC",    "esp32/sensors/cmd")
SENSOR_RESP_TOPIC   = os.environ.get("SENSOR_RESP_TOPIC",   "esp32/sensors/resp")
SENSOR_STATUS_TOPIC = os.environ.get("SENSOR_STATUS_TOPIC", "esp32/sensors/status")

FAN_CMD_TOPIC    = os.environ.get("FAN_CMD_TOPIC",    "esp32/fan/cmd")
FAN_RESP_TOPIC   = os.environ.get("FAN_RESP_TOPIC",   "esp32/fan/resp")
FAN_STATUS_TOPIC = os.environ.get("FAN_STATUS_TOPIC", "esp32/fan/status")

HUMIDIFIER_CMD_TOPIC    = os.environ.get("HUMIDIFIER_CMD_TOPIC",    "esp32/humidifier/cmd")
HUMIDIFIER_RESP_TOPIC   = os.environ.get("HUMIDIFIER_RESP_TOPIC",   "esp32/humidifier/resp")
HUMIDIFIER_STATUS_TOPIC = os.environ.get("HUMIDIFIER_STATUS_TOPIC", "esp32/humidifier/status")

# The grow camera (a Raspberry Pi, not an ESP32) publishes its heartbeat and capture events here.
CAMERA_STATUS_TOPIC = os.environ.get("CAMERA_STATUS_TOPIC", "growcam/status")
# The live view server on the camera Pi. grow-ui relays it to the browser.
CAMERA_LIVE_URL = os.environ.get("CAMERA_LIVE_URL", "http://growcam.local:8000").rstrip("/")

# Highest speed (%) the Climate tab will send. The firmware accepts 100; 80 is the
# project's working ceiling (about 2,300 RPM), enforced here and not by the firmware.
FAN_MAX_SPEED = max(1, min(100, int(os.environ.get("FAN_MAX_SPEED", "80"))))

# Devices tab: how long without a message before a controller is flagged.
# Heartbeats arrive every 30 s and sensor readings every 60 s. Fan and humidifier readings
# arrive at least every 30 s, so they are judged by the heartbeat thresholds.
DEVICE_HEARTBEAT_WARN_SEC = int(os.environ.get("DEVICE_HEARTBEAT_WARN_SEC", "45"))
DEVICE_HEARTBEAT_DOWN_SEC = int(os.environ.get("DEVICE_HEARTBEAT_DOWN_SEC", "90"))
DEVICE_READING_WARN_SEC   = int(os.environ.get("DEVICE_READING_WARN_SEC",   "90"))
DEVICE_READING_DOWN_SEC   = int(os.environ.get("DEVICE_READING_DOWN_SEC",   "180"))

# Grow camera. It sends a heartbeat every 60 s: amber after 3 minutes, red after 10. It is also
# amber when a scheduled photo is more than 15 minutes late, the disk is under 2 GB, or two
# photos in a row came out dark.
CAMERA_HEARTBEAT_WARN_SEC = int(os.environ.get("CAMERA_HEARTBEAT_WARN_SEC", "180"))
CAMERA_HEARTBEAT_DOWN_SEC = int(os.environ.get("CAMERA_HEARTBEAT_DOWN_SEC", "600"))
CAMERA_CAPTURE_LATE_SEC   = int(os.environ.get("CAMERA_CAPTURE_LATE_SEC",   "900"))
CAMERA_MIN_FREE_MB        = int(os.environ.get("CAMERA_MIN_FREE_MB",        "2048"))
CAMERA_DARK_STREAK_WARN   = int(os.environ.get("CAMERA_DARK_STREAK_WARN",   "2"))

# Dosing defaults — can move these to .env later if needed
CALMAG_ML_PER_GAL  = float(os.environ.get("CALMAG_ML_PER_GAL", "3.8"))
DEFAULT_STRENGTH   = float(os.environ.get("DEFAULT_STRENGTH", "0.33"))
DELAY_CALMAG_SEC   = int(os.environ.get("DELAY_CALMAG_SEC", "600"))
DELAY_MICRO_SEC    = int(os.environ.get("DELAY_MICRO_SEC", "150"))
DELAY_GRO_SEC      = int(os.environ.get("DELAY_GRO_SEC", "90"))
DELAY_BLOOM_SEC    = int(os.environ.get("DELAY_BLOOM_SEC", "90"))

# Nutrient containers: bottle size until one is set in the UI (16 US fl oz), and the
# fraction of a container at or below which it is flagged low.
NUTRIENT_DEFAULT_CAPACITY_ML = float(os.environ.get("NUTRIENT_DEFAULT_CAPACITY_ML", "473.18"))
NUTRIENT_LOW_FRACTION        = float(os.environ.get("NUTRIENT_LOW_FRACTION", "0.20"))

# System definitions — add entries here to support multiple tents/dosers.
# pumps maps logical nutrient roles to ESP32 pump_id strings.
SYSTEMS = [
    {
        "id":   "tent1",
        "name": "Tent 1",
        "pumps": {
            "calmag": "calmag",
            "micro":  "micro",
            "gro":    "gro",
            "bloom":  "bloom",
            "phup":   "phup",
            "phdown": "phdown",
        },
    },
]

# GH Flora Basic Applications — full-strength ml/gal.
# Cal-Mag is not stage-dependent and lives in CALMAG_ML_PER_GAL above.
STAGE_RECIPES = {
    "seedling":       {"micro": 1.25, "gro": 1.25, "bloom": 1.25},
    "early_veg":      {"micro": 5.0,  "gro": 5.0,  "bloom": 5.0 },
    "late_veg":       {"micro": 10.0, "gro": 15.0, "bloom": 10.0},
    "early_bloom":    {"micro": 10.0, "gro": 10.0, "bloom": 10.0},
    "mid_late_bloom": {"micro": 10.0, "gro": 5.0,  "bloom": 15.0},
}

STAGE_LABELS = {
    "seedling":       "Seedling",
    "early_veg":      "Early Veg",
    "late_veg":       "Late Veg",
    "early_bloom":    "Early Bloom",
    "mid_late_bloom": "Mid / Late Bloom",
}
