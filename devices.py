"""Live health of the four ESP32 controllers (pump, sensor, fan, humidifier) and the grow camera, kept in memory.

Fed from the MQTT callback, read by the /devices route. Nothing is stored: after a
restart the state refills from the next heartbeat (at most 30 s).
"""
import threading
import time

from config import (
    CAMERA_CAPTURE_LATE_SEC,
    CAMERA_DARK_STREAK_WARN,
    CAMERA_HEARTBEAT_DOWN_SEC,
    CAMERA_HEARTBEAT_WARN_SEC,
    CAMERA_MIN_FREE_MB,
    CAMERA_STATUS_TOPIC,
    DEVICE_HEARTBEAT_DOWN_SEC,
    DEVICE_HEARTBEAT_WARN_SEC,
    DEVICE_READING_DOWN_SEC,
    DEVICE_READING_WARN_SEC,
    FAN_RESP_TOPIC,
    FAN_STATUS_TOPIC,
    HUMIDIFIER_RESP_TOPIC,
    HUMIDIFIER_STATUS_TOPIC,
    MQTT_RESP_TOPIC,
    MQTT_STATUS_TOPIC,
    SENSOR_STATUS_TOPIC,
)

SENSOR_IDS = ("ph", "ec", "water_temp", "air")
FAN_TACH_STATES = ("ok", "idle", "stalled", "no_signal")
# The controller cannot tell a stopped motor from a loose tach wire, so the text names both.
FAN_TACH_REASONS = {
    "stalled": "Tach pulses stopped while the fan is driven (check fan and tach wire)",
    "no_signal": "No tach pulses since boot while the fan is driven (check fan and tach wire)",
}

HUMIDIFIER_MODES = ("auto", "manual", "sleep", "unknown")
HUMIDIFIER_MCU_STATES = ("waiting", "ok", "lost")
HUMIDIFIER_FLAGS = ("power", "mist_active", "target_stop_active", "water_empty",
                    "tank_removed", "link_shutoff")
HUMIDIFIER_NUMBERS = ("mist_level", "output_level", "humidity", "temp", "target_humidity",
                      "error_code", "state_age_sec")

CAMERA_FLAGS = ("clock_synced", "throttled", "timer_enabled")
CAMERA_NUMBERS = ("disk_free_mb", "outbox_count", "last_capture_ts", "next_capture_ts", "dark_streak")

_lock = threading.Lock()
_started_at = time.time()

_state = {
    "pump": {
        "controller_id": None, "ip": None, "state": None,
        "seen_at": None, "heartbeat": {}, "last_batch": None,
    },
    "sensor": {
        "controller_id": None, "ip": None, "state": None,
        "seen_at": None, "heartbeat": {}, "reading_at": None,
        "sensors": {sid: {"ok": None, "last_ok_at": None} for sid in SENSOR_IDS},
    },
    "fan": {
        "controller_id": None, "ip": None, "state": None,
        "seen_at": None, "heartbeat": {}, "fw": None,
        "reading_at": None, "reading": {},
    },
    "humidifier": {
        "controller_id": None, "ip": None, "state": None,
        "seen_at": None, "heartbeat": {}, "fw": None,
        "reading_at": None, "reading": {},
    },
    "camera": {
        "controller_id": None, "ip": None, "state": None,
        "seen_at": None, "heartbeat": {}, "status": {}, "last_event": None,
    },
}

_NAMES = {"pump": "Pump controller", "sensor": "Sensor controller", "fan": "Fan controller",
          "humidifier": "Humidifier controller", "camera": "Grow camera"}
_LEVEL = {"ok": 0, "unknown": 1, "warn": 2, "down": 3}


def _record_heartbeat(dev: dict, msg: dict, now: float, retained: bool) -> None:
    state = msg.get("state")
    if msg.get("controller_id"):
        dev["controller_id"] = msg["controller_id"]
    if msg.get("ip"):
        dev["ip"] = msg["ip"]
    if retained:
        # A retained message says what the broker last heard, not that the device is
        # alive now, so it must not refresh the liveness clock. A retained "offline"
        # is still worth showing until a live message replaces it.
        if state == "offline":
            dev["state"] = state
        return
    # Only the alive heartbeat carries the firmware version, so it is kept apart from the
    # per-heartbeat fields that online/ready/offline would reset.
    if isinstance(msg.get("fw"), str) and msg["fw"]:
        dev["fw"] = msg["fw"]
    dev["state"] = state
    dev["seen_at"] = now
    dev["heartbeat"] = {
        **{k: msg[k] for k in ("uptime_sec", "free_heap", "heap_total", "heap_min_free",
                               "chip_temp", "wifi_rssi")
           if isinstance(msg.get(k), (int, float)) and not isinstance(msg.get(k), bool)},
        **{k: msg[k] for k in ("active_batch", "motor_busy") if isinstance(msg.get(k), bool)},
    }


def _record_sensor_reading(dev: dict, msg: dict, now: float) -> None:
    dev["reading_at"] = now
    # The firmware publishes -1 for a field whose read failed. Only the pass/fail is
    # kept here; this page does not display sensor values.
    fields = {
        "ph": (msg.get("ph"),),
        "ec": (msg.get("ec"),),
        "water_temp": (msg.get("water_temp"),),
        "air": (msg.get("air_temp"), msg.get("air_hum")),
    }
    for sid, values in fields.items():
        if any(not isinstance(v, (int, float)) for v in values):
            continue
        ok = all(v >= 0 for v in values)
        entry = dev["sensors"][sid]
        entry["ok"] = ok
        if ok:
            entry["last_ok_at"] = now


def _record_fan_reading(dev: dict, msg: dict, now: float) -> None:
    def number(key):
        v = msg.get(key)
        return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    reading = {}
    if isinstance(msg.get("power"), bool):
        reading["power"] = msg["power"]
    for key in ("target_speed", "duty_pct", "rpm", "runtime_sec"):
        if number(key) is not None:
            reading[key] = number(key)
    if msg.get("tach") in FAN_TACH_STATES:
        reading["tach"] = msg["tach"]
    dev["reading_at"] = now
    dev["reading"] = reading


def _record_humidifier_reading(dev: dict, msg: dict, now: float) -> None:
    # Replaced as a whole: while the appliance has not been heard from, a reading carries
    # only mcu_link and link_shutoff, and older values must not linger beside them.
    reading = {}
    for key in HUMIDIFIER_FLAGS:
        if isinstance(msg.get(key), bool):
            reading[key] = msg[key]
    for key in HUMIDIFIER_NUMBERS:
        if isinstance(msg.get(key), (int, float)) and not isinstance(msg.get(key), bool):
            reading[key] = msg[key]
    if msg.get("mode") in HUMIDIFIER_MODES:
        reading["mode"] = msg["mode"]
    if msg.get("mcu_link") in HUMIDIFIER_MCU_STATES:
        reading["mcu_link"] = msg["mcu_link"]
    dev["reading_at"] = now
    dev["reading"] = reading


def _record_camera_heartbeat(dev: dict, msg: dict, now: float, retained: bool) -> None:
    _record_heartbeat(dev, msg, now, retained)
    if retained:
        return
    status = {}
    for key in CAMERA_FLAGS:
        if isinstance(msg.get(key), bool):
            status[key] = msg[key]
    for key in CAMERA_NUMBERS:
        if isinstance(msg.get(key), (int, float)) and not isinstance(msg.get(key), bool):
            status[key] = msg[key]
    if msg.get("last_capture_status") in ("ok", "failed"):
        status["last_capture_status"] = msg["last_capture_status"]
    dev["status"] = status


def _record_capture_event(dev: dict, msg: dict, now: float, retained: bool) -> None:
    if retained:
        return
    dev["last_event"] = {
        "photo_id": msg.get("photo_id") if isinstance(msg.get("photo_id"), str) else None,
        "ts": msg.get("ts") if isinstance(msg.get("ts"), (int, float)) else now,
        "status": msg.get("status") if msg.get("status") in ("ok", "failed") else None,
        "light_seen": msg.get("light_seen") if msg.get("light_seen") in (0, 1) else None,
        "error": msg.get("error") if isinstance(msg.get("error"), str) else None,
        "at": now,
    }


def record(topic: str, msg: dict, retained: bool = False, now: float | None = None) -> None:
    """Update device state from one decoded MQTT message."""
    now = time.time() if now is None else now
    mtype = msg.get("type")
    with _lock:
        if topic == MQTT_STATUS_TOPIC and mtype == "controller_status":
            _record_heartbeat(_state["pump"], msg, now, retained)
        elif topic == SENSOR_STATUS_TOPIC and mtype == "controller_status":
            _record_heartbeat(_state["sensor"], msg, now, retained)
        elif topic == SENSOR_STATUS_TOPIC and mtype == "sensor_reading":
            _record_sensor_reading(_state["sensor"], msg, now)
        elif topic == FAN_STATUS_TOPIC and mtype == "controller_status":
            _record_heartbeat(_state["fan"], msg, now, retained)
        elif topic == FAN_STATUS_TOPIC and mtype == "fan_reading":
            # A retained reading would only be the broker's memory, not proof of life.
            if not retained:
                _record_fan_reading(_state["fan"], msg, now)
        elif topic == FAN_RESP_TOPIC and mtype == "fan_response":
            # A successful set_speed, set_power or get_status carries the fan state, which is
            # as current as a reading. An error reply, or a set_config reply, carries none.
            result = msg.get("result")
            if msg.get("ok") is True and isinstance(result, dict) and "power" in result and not retained:
                _record_fan_reading(_state["fan"], result, now)
        elif topic == HUMIDIFIER_STATUS_TOPIC and mtype == "controller_status":
            _record_heartbeat(_state["humidifier"], msg, now, retained)
        elif topic == HUMIDIFIER_STATUS_TOPIC and mtype == "humidifier_reading":
            if not retained:
                _record_humidifier_reading(_state["humidifier"], msg, now)
        elif topic == HUMIDIFIER_RESP_TOPIC and mtype == "humidifier_response":
            # A successful reply carries the state the appliance reported. Errors carry none.
            result = msg.get("result")
            if msg.get("ok") is True and isinstance(result, dict) and "mcu_link" in result and not retained:
                _record_humidifier_reading(_state["humidifier"], result, now)
        elif topic == CAMERA_STATUS_TOPIC and mtype == "controller_status":
            _record_camera_heartbeat(_state["camera"], msg, now, retained)
        elif topic == CAMERA_STATUS_TOPIC and mtype == "capture_event":
            _record_capture_event(_state["camera"], msg, now, retained)
        elif topic == MQTT_RESP_TOPIC and mtype == "batch_event":
            pump = _state["pump"]
            pump["last_batch"] = {
                "request_id": msg.get("request_id"),
                "state": msg.get("state"),
                "reason": msg.get("reason"),
                "at": now,
            }
            # Reflect batch start/finish at once instead of waiting for the next heartbeat.
            if msg.get("state") == "accepted":
                pump["heartbeat"]["active_batch"] = True
            elif msg.get("state") in ("completed", "aborted"):
                pump["heartbeat"]["active_batch"] = False


def _fmt_age(sec: float) -> str:
    sec = int(sec)
    if sec < 60:
        return "{}s".format(sec)
    if sec < 3600:
        return "{}m {}s".format(sec // 60, sec % 60)
    return "{}h {}m".format(sec // 3600, (sec % 3600) // 60)


def _clock(seen_at, now: float, warn: int, down: int, what: str) -> tuple:
    """Level and reason for a message stream, judged by the age of its last message."""
    ref = _started_at if seen_at is None else seen_at
    age = now - ref
    if age > down:
        if seen_at is None:
            return "down", "No {} since grow-ui started".format(what)
        return "down", "No {} for {}".format(what, _fmt_age(age))
    if age > warn:
        if seen_at is None:
            return "warn", "No {} since grow-ui started".format(what)
        return "warn", "No {} for {}".format(what, _fmt_age(age))
    if seen_at is None:
        return "unknown", "Waiting for first {}".format(what)
    return "ok", ""


def _humidifier_view(view: dict, checks: list, dev: dict, mqtt_connected: bool, now: float) -> None:
    """Add the humidifier's fields to its view, and its warnings to checks."""
    # Readings arrive at least every 30 s, so the heartbeat thresholds apply.
    checks.append(_clock(dev["reading_at"], now, DEVICE_HEARTBEAT_WARN_SEC,
                         DEVICE_HEARTBEAT_DOWN_SEC, "humidifier reading"))
    # Once the controller is gone, its last values say nothing about the appliance now (it
    # may have switched itself off), so they are blanked and not shown as current.
    reachable = (mqtt_connected and dev["reading_at"] is not None
                 and not any(level == "down" for level, _ in checks))
    reading = dev["reading"] if reachable else {}

    view["fw"] = dev["fw"]
    view["reachable"] = reachable
    view["reading_age_sec"] = None if dev["reading_at"] is None else now - dev["reading_at"]
    for key in HUMIDIFIER_FLAGS + HUMIDIFIER_NUMBERS + ("mode", "mcu_link"):
        view[key] = reading.get(key)
    # How old the appliance's own report is, which matters once it stops answering the module.
    if view["state_age_sec"] is not None:
        view["state_age_sec"] += view["reading_age_sec"]

    if view["link_shutoff"]:
        checks.append(("warn", "Switched itself off because it lost the broker"))
    if view["water_empty"]:
        checks.append(("warn", "Water empty"))
    if view["tank_removed"]:
        checks.append(("warn", "Tank removed"))
    if view["error_code"]:
        checks.append(("warn", "Appliance error code {}".format(view["error_code"])))
    if view["mcu_link"] == "waiting":
        checks.append(("warn", "The module has not heard from the appliance yet"))
    elif view["mcu_link"] == "lost":
        checks.append(("warn", "The appliance has stopped answering the module"))


def _camera_view(view: dict, checks: list, dev: dict, now: float) -> None:
    """Add the camera's fields to its view, and its warnings to checks."""
    st = dev["status"]
    offline = dev["state"] == "offline"
    # A camera that is gone says nothing about its disk or its photos now, so its last
    # report is blanked and not shown as current. The heartbeat age is judged separately.
    st = {} if offline else st
    last_ts = st.get("last_capture_ts")
    event = dev["last_event"]

    view["disk_free_mb"] = st.get("disk_free_mb")
    view["outbox_count"] = st.get("outbox_count")
    view["dark_streak"] = st.get("dark_streak")
    view["clock_synced"] = st.get("clock_synced")
    view["throttled"] = st.get("throttled")
    view["timer_enabled"] = st.get("timer_enabled")
    view["last_capture_status"] = st.get("last_capture_status")
    view["last_capture_age_sec"] = None if last_ts is None else max(0.0, now - last_ts)
    view["next_capture_ts"] = None if offline else st.get("next_capture_ts")
    view["last_event"] = None if event is None else {
        "photo_id": event["photo_id"], "status": event["status"], "light_seen": event["light_seen"],
        "error": event["error"], "age_sec": max(0.0, now - event["ts"])}

    # The heartbeat is sent every 60 s. Down is judged after 10 minutes without one.
    if not offline:
        level, reason = _clock(dev["seen_at"], now, CAMERA_HEARTBEAT_WARN_SEC,
                               CAMERA_HEARTBEAT_DOWN_SEC, "heartbeat")
        # _device_view already added a heartbeat check with the ESP32 thresholds; replace it.
        checks[:] = [c for c in checks if "heartbeat" not in c[1]]
        checks.append((level, reason))

    if offline or dev["seen_at"] is None:
        return
    if st.get("last_capture_status") == "failed":
        checks.append(("warn", "Last photo failed" + (": " + event["error"] if event and event["error"] else "")))
    nxt = st.get("next_capture_ts")
    # Only while the timer is enabled: before that, photos are taken by hand and the schedule is idle.
    if (st.get("timer_enabled") is True and nxt is not None and now > nxt + CAMERA_CAPTURE_LATE_SEC
            and (last_ts is None or last_ts < nxt - 60)):
        checks.append(("warn", "No photo for the {} scheduled photo".format(
            time.strftime("%H:%M", time.localtime(nxt)))))
    if st.get("disk_free_mb") is not None and st["disk_free_mb"] < CAMERA_MIN_FREE_MB:
        checks.append(("warn", "Disk low: {:.1f} GB free".format(st["disk_free_mb"] / 1024)))
    if st.get("clock_synced") is False:
        checks.append(("warn", "Clock is not synced, so no photos are taken"))
    if st.get("throttled") is True:
        checks.append(("warn", "Throttled or under-voltage (check the power supply)"))
    if (st.get("dark_streak") or 0) >= CAMERA_DARK_STREAK_WARN:
        checks.append(("warn", "{} dark photos in a row: lights off, or the camera's light times are wrong".format(
            int(st["dark_streak"]))))


def _device_view(kind: str, dev: dict, mqtt_connected: bool, now: float) -> dict:
    checks = []
    if dev["state"] == "offline":
        checks.append(("down", "Controller reported offline"))
    else:
        checks.append(_clock(dev["seen_at"], now, DEVICE_HEARTBEAT_WARN_SEC,
                             DEVICE_HEARTBEAT_DOWN_SEC, "heartbeat"))

    view = {
        "id": kind,
        "name": _NAMES[kind],
        "controller_id": dev["controller_id"],
        "ip": dev["ip"],
        "state": dev["state"],
        "heartbeat_age_sec": None if dev["seen_at"] is None else now - dev["seen_at"],
    }
    hb = dev["heartbeat"]
    view["wifi_rssi"] = hb.get("wifi_rssi")
    view["free_heap"] = hb.get("free_heap")
    view["heap_total"] = hb.get("heap_total")
    view["heap_min_free"] = hb.get("heap_min_free")
    view["chip_temp"] = hb.get("chip_temp")
    uptime = hb.get("uptime_sec")
    view["uptime_sec"] = uptime
    view["booted_at"] = None if uptime is None or dev["seen_at"] is None else dev["seen_at"] - uptime

    if kind == "pump":
        view["active_batch"] = hb.get("active_batch")
        view["motor_busy"] = hb.get("motor_busy")
        batch = dev["last_batch"]
        view["last_batch"] = None if batch is None else dict(batch, age_sec=now - batch["at"])
    elif kind == "fan":
        offline = dev["state"] == "offline"
        reading = dev["reading"]
        view["fw"] = dev["fw"]
        view["reading_age_sec"] = None if dev["reading_at"] is None else now - dev["reading_at"]
        view["runtime_sec"] = reading.get("runtime_sec")
        # Speed and tach describe what the fan was doing, so they are blanked once the
        # controller says it is gone rather than shown as if current.
        view["power"] = None if offline else reading.get("power")
        view["target_speed"] = None if offline else reading.get("target_speed")
        view["duty_pct"] = None if offline else reading.get("duty_pct")
        rpm = reading.get("rpm")
        # The firmware sends -1 when there is no tach signal; it never leaves this module.
        view["rpm"] = None if offline or rpm is None or rpm < 0 else rpm
        view["tach"] = None if offline else reading.get("tach")
        # Readings arrive every 30 s, like heartbeats, so the heartbeat thresholds apply.
        checks.append(_clock(dev["reading_at"], now, DEVICE_HEARTBEAT_WARN_SEC,
                             DEVICE_HEARTBEAT_DOWN_SEC, "fan reading"))
        if not offline and view["tach"] in FAN_TACH_REASONS:
            checks.append(("warn", FAN_TACH_REASONS[view["tach"]]))
    elif kind == "humidifier":
        _humidifier_view(view, checks, dev, mqtt_connected, now)
    elif kind == "camera":
        _camera_view(view, checks, dev, now)
    elif kind == "sensor":
        view["reading_age_sec"] = None if dev["reading_at"] is None else now - dev["reading_at"]
        checks.append(_clock(dev["reading_at"], now, DEVICE_READING_WARN_SEC,
                             DEVICE_READING_DOWN_SEC, "sensor reading"))
        sensors = []
        failing = []
        for sid in SENSOR_IDS:
            entry = dev["sensors"][sid]
            sensors.append({
                "id": sid, "ok": entry["ok"],
                "last_ok_age_sec": None if entry["last_ok_at"] is None else now - entry["last_ok_at"],
            })
            if entry["ok"] is False:
                failing.append(sid)
        view["sensors"] = sensors
        if failing:
            checks.append(("warn", "Sensor read failing: {}".format(", ".join(failing))))

    if not mqtt_connected:
        view["status"] = "unknown"
        view["reasons"] = ["grow-ui is not connected to the broker"]
        return view

    worst = max((lvl for lvl, _ in checks), key=lambda lvl: _LEVEL[lvl])
    view["status"] = worst
    view["reasons"] = [reason for lvl, reason in checks if lvl != "ok" and reason]
    return view


def snapshot(mqtt_connected: bool, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    with _lock:
        devices = [_device_view(kind, _state[kind], mqtt_connected, now) for kind in ("pump", "sensor", "fan", "humidifier", "camera")]
    return {"now": now, "mqtt_connected": mqtt_connected, "devices": devices}
