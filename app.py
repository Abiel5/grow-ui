import json
import queue
import threading
from collections import deque
from datetime import datetime
from uuid import uuid4

import paho.mqtt.client as mqtt
import functools
import secrets

from flask import Flask, Response, jsonify, make_response, redirect, render_template, request, url_for

import camera_live
import devices
import fan
import grow_records
import humidifier
import nutrients
from history import log_dosing_event, parse_dose_ml, query_history

from config import (
    CALMAG_ML_PER_GAL,
    CAMERA_STATUS_TOPIC,
    DEFAULT_STRENGTH,
    DELAY_BLOOM_SEC,
    DELAY_CALMAG_SEC,
    DELAY_GRO_SEC,
    DELAY_MICRO_SEC,
    FAN_MAX_SPEED,
    FAN_RESP_TOPIC,
    FAN_STATUS_TOPIC,
    HUMIDIFIER_RESP_TOPIC,
    HUMIDIFIER_STATUS_TOPIC,
    MQTT_CMD_TOPIC,
    MQTT_HOST,
    MQTT_PASS,
    MQTT_PORT,
    MQTT_RESP_TOPIC,
    MQTT_STATUS_TOPIC,
    MQTT_USER,
    MYCODO_DASHBOARD_PATH,
    NUTRIENT_LOW_FRACTION,
    SENSOR_CMD_TOPIC,
    SENSOR_RESP_TOPIC,
    SENSOR_STATUS_TOPIC,
    STAGE_LABELS,
    STAGE_RECIPES,
    SYSTEMS,
    UI_PASS,
    UI_USER,
)

app = Flask(__name__)

# Valid login tokens — cleared on restart (users re-login after service restart)
_authed_tokens: set[str] = set()

_COOKIE = "grow_session"
_COOKIE_MAX_AGE = 30 * 24 * 3600  # 30 days


def login_required(f):
    @functools.wraps(f)
    def wrapper(*args, **kwargs):
        if request.cookies.get(_COOKIE) not in _authed_tokens:
            return redirect(url_for("login", next=request.path))
        return f(*args, **kwargs)
    return wrapper

# ── SSE broadcast ─────────────────────────────────────────────────────────────
# Each connected browser gets its own queue; broadcast pushes to all of them.
# _event_buffer holds the last 100 events so new connections can replay them.
_sse_clients: list[queue.Queue] = []
_sse_lock = threading.Lock()
_mqtt_connected = False
_event_buffer: deque = deque(maxlen=100)


def broadcast(data: dict, replay: bool = True) -> None:
    msg = "data: {}\n\n".format(json.dumps(data))
    with _sse_lock:
        if replay:
            _event_buffer.append(msg)
        dead = []
        for q in _sse_clients:
            try:
                q.put_nowait(msg)
            except queue.Full:
                dead.append(q)
        for q in dead:
            _sse_clients.remove(q)


# ── MQTT client ───────────────────────────────────────────────────────────────
_mqtt = mqtt.Client(
    callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
    client_id="grow-ui",
)


def _ts() -> str:
    return datetime.now().strftime("%H:%M:%S")


def _on_connect(client, userdata, connect_flags, reason_code, properties):
    global _mqtt_connected
    if reason_code.is_failure:
        _mqtt_connected = False
        broadcast({"type": "ui_event", "state": "mqtt_error", "rc": str(reason_code), "ts": _ts()})
    else:
        _mqtt_connected = True
        client.subscribe(MQTT_RESP_TOPIC)
        client.subscribe(MQTT_STATUS_TOPIC)
        client.subscribe(SENSOR_RESP_TOPIC)
        client.subscribe(SENSOR_STATUS_TOPIC)
        client.subscribe(FAN_STATUS_TOPIC)
        client.subscribe(FAN_RESP_TOPIC)
        client.subscribe(HUMIDIFIER_STATUS_TOPIC)
        client.subscribe(HUMIDIFIER_RESP_TOPIC)
        client.subscribe(CAMERA_STATUS_TOPIC)
        broadcast({"type": "ui_event", "state": "mqtt_connected", "ts": _ts()})


def _on_disconnect(client, userdata, disconnect_flags, reason_code, properties):
    global _mqtt_connected
    _mqtt_connected = False
    broadcast({"type": "ui_event", "state": "mqtt_disconnected", "ts": _ts()})


def _on_message(client, userdata, msg):
    # Decode defensively: one malformed message must not raise inside the MQTT callback.
    text = msg.payload.decode("utf-8", errors="replace")
    try:
        payload = json.loads(text)
    except Exception:
        payload = {"raw": text}
    if not isinstance(payload, dict):
        payload = {"raw": text}
    payload["_topic"] = msg.topic
    payload["_ts"] = _ts()
    try:
        devices.record(msg.topic, payload, retained=bool(msg.retain))
    except Exception:
        pass  # device tracking must never block the live event stream
    if msg.topic in (FAN_STATUS_TOPIC, FAN_RESP_TOPIC):
        # The fan card polls /devices and /fan returns the command result, so nothing needs
        # these live. Broadcasting them would put them in the pump log and, every 30 s,
        # push batch events out of the replay buffer. The state is recorded above, before
        # the waiting command is woken, so a refetch after its reply sees the new state.
        if msg.topic == FAN_RESP_TOPIC:
            fan.on_response(payload)
        return
    if msg.topic == CAMERA_STATUS_TOPIC:
        # The camera card polls /devices. A heartbeat every minute would only fill the pump log.
        return
    if msg.topic in (HUMIDIFIER_STATUS_TOPIC, HUMIDIFIER_RESP_TOPIC):
        # The same for the humidifier, which publishes every few seconds as humidity moves.
        if msg.topic == HUMIDIFIER_RESP_TOPIC:
            humidifier.on_response(payload)
        return
    if msg.topic == MQTT_RESP_TOPIC:
        # Counted before the broadcast so a browser that refetches on this event sees it.
        nutrients.record_pump_event(payload)
    # Heartbeats are kept out of the replay buffer: the pump and sensor controllers each
    # send one every 30 s, which would push batch events out of the last 100 within half
    # an hour.
    broadcast(payload, replay=payload.get("type") != "controller_status")


def start_mqtt() -> None:
    if MQTT_USER:
        _mqtt.username_pw_set(MQTT_USER, MQTT_PASS)
    _mqtt.on_connect = _on_connect
    _mqtt.on_disconnect = _on_disconnect
    _mqtt.on_message = _on_message
    _mqtt.connect_async(MQTT_HOST, MQTT_PORT, keepalive=30)
    _mqtt.loop_start()


# ── Nutrient math ─────────────────────────────────────────────────────────────
def compute_doses(gallons: float, stage: str, strength: float) -> dict:
    recipe = STAGE_RECIPES[stage]
    return {
        "calmag": round(gallons * CALMAG_ML_PER_GAL, 2),
        "micro":  round(gallons * recipe["micro"] * strength, 2),
        "gro":    round(gallons * recipe["gro"]   * strength, 2),
        "bloom":  round(gallons * recipe["bloom"] * strength, 2),
    }


def build_batch(doses: dict, system_id: str, delays: dict) -> dict:
    system = next(s for s in SYSTEMS if s["id"] == system_id)
    pumps = system["pumps"]
    return {
        "v": 1,
        "type": "batch",
        "request_id": "nutrient-{}".format(uuid4().hex[:8]),
        "options": {"stop_on_error": True},
        "commands": [
            {
                "item_id": "step-1",
                "pump_id": pumps["calmag"],
                "cmd": "D,{:.2f}".format(doses["calmag"]),
                "post_delay_ms": delays["calmag"] * 1000,
            },
            {
                "item_id": "step-2",
                "pump_id": pumps["micro"],
                "cmd": "D,{:.2f}".format(doses["micro"]),
                "post_delay_ms": delays["micro"] * 1000,
            },
            {
                "item_id": "step-3",
                "pump_id": pumps["gro"],
                "cmd": "D,{:.2f}".format(doses["gro"]),
                "post_delay_ms": delays["gro"] * 1000,
            },
            {
                "item_id": "step-4",
                "pump_id": pumps["bloom"],
                "cmd": "D,{:.2f}".format(doses["bloom"]),
                "post_delay_ms": delays["bloom"] * 1000,
            },
        ],
    }


def _parse_form(data: dict) -> tuple:
    """Return (gallons, stage, strength, system_id, delays) or raise ValueError."""
    gallons   = float(data["gallons"])
    stage     = data["stage"]
    strength  = float(data.get("strength", DEFAULT_STRENGTH))
    system_id = data.get("system_id", SYSTEMS[0]["id"])

    if gallons <= 0:
        raise ValueError("gallons must be > 0")
    if stage not in STAGE_RECIPES:
        raise ValueError("unknown stage: {}".format(stage))
    if not (0 < strength <= 1.0):
        raise ValueError("strength must be between 0 and 1")
    if not any(s["id"] == system_id for s in SYSTEMS):
        raise ValueError("unknown system_id: {}".format(system_id))

    d = data.get("delays", {})
    delays = {
        "calmag": max(0, int(d.get("calmag", DELAY_CALMAG_SEC))),
        "micro":  max(0, int(d.get("micro",  DELAY_MICRO_SEC))),
        "gro":    max(0, int(d.get("gro",    DELAY_GRO_SEC))),
        "bloom":  max(0, int(d.get("bloom",  DELAY_BLOOM_SEC))),
    }

    return gallons, stage, strength, system_id, delays


# ── Routes ────────────────────────────────────────────────────────────────────
PUMP_LABELS = {
    "calmag": "Cal-Mag",
    "micro":  "Micro",
    "gro":    "Gro",
    "bloom":  "Bloom",
    "phup":   "pH Up",
    "phdown": "pH Down",
}

PUMP_ORDER = ["calmag", "micro", "gro", "bloom", "phup", "phdown"]


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        if request.form.get("username") == UI_USER and request.form.get("password") == UI_PASS:
            token = secrets.token_hex(32)
            _authed_tokens.add(token)
            resp = make_response(redirect(request.args.get("next") or url_for("index")))
            resp.set_cookie(_COOKIE, token, max_age=_COOKIE_MAX_AGE, samesite="Lax", httponly=True, secure=False)
            return resp
        error = "Invalid username or password."
    return render_template("login.html", error=error)


@app.route("/logout", methods=["POST"])
def logout():
    token = request.cookies.get(_COOKIE)
    _authed_tokens.discard(token)
    resp = make_response(redirect(url_for("login")))
    resp.delete_cookie(_COOKIE)
    return resp


@app.route("/")
@login_required
def index():
    system = SYSTEMS[0]
    pumps = [{"id": pid, "label": PUMP_LABELS.get(pid, pid)} for pid in PUMP_ORDER if pid in system["pumps"].values()]
    return render_template(
        "index.html",
        systems=SYSTEMS,
        stages=STAGE_LABELS,
        default_strength=DEFAULT_STRENGTH,
        pumps=pumps,
        fan_max_speed=FAN_MAX_SPEED,
        mycodo_path=MYCODO_DASHBOARD_PATH,
        delays={
            "calmag": DELAY_CALMAG_SEC,
            "micro":  DELAY_MICRO_SEC,
            "gro":    DELAY_GRO_SEC,
            "bloom":  DELAY_BLOOM_SEC,
        },
    )


@app.route("/preview", methods=["POST"])
@login_required
def preview():
    try:
        gallons, stage, strength, _, delays = _parse_form(request.json)
    except (KeyError, ValueError) as e:
        return jsonify({"error": str(e)}), 400

    doses = compute_doses(gallons, stage, strength)
    return jsonify({
        "doses": doses,
        "total_ml": round(sum(doses.values()), 2),
        "delays": delays,
    })


@app.route("/dose", methods=["POST"])
@login_required
def dose():
    try:
        gallons, stage, strength, system_id, delays = _parse_form(request.json)
    except (KeyError, ValueError) as e:
        return jsonify({"error": str(e)}), 400

    doses = compute_doses(gallons, stage, strength)
    payload = build_batch(doses, system_id, delays)
    _mqtt.publish(MQTT_CMD_TOPIC, json.dumps(payload))
    broadcast({"type": "ui_event", "state": "batch_sent", "request_id": payload["request_id"], "ts": _ts()})
    system = next(s for s in SYSTEMS if s["id"] == system_id)
    pumps = system["pumps"]
    for key, pump_id in pumps.items():
        if key in doses:
            log_dosing_event(
                trigger='grow_ui', pump_id=pump_id, volume_ml=doses[key],
                grow_stage=stage, strength_factor=strength,
                batch_id=payload["request_id"],
            )
    return jsonify({"ok": True, "request_id": payload["request_id"], "doses": doses, "delays": delays})


@app.route("/history")
@login_required
def history():
    return jsonify(query_history())


def _pump_ids() -> list:
    """Every configured pump, in display order."""
    known = {pid for s in SYSTEMS for pid in s["pumps"].values()}
    return [pid for pid in PUMP_ORDER if pid in known] + sorted(known - set(PUMP_ORDER))


@app.route("/nutrients")
@login_required
def nutrients_status():
    try:
        rows = nutrients.snapshot(_pump_ids())
    except Exception as e:
        return jsonify({"error": "could not read container levels: {}".format(e)}), 500
    for row in rows:
        row["label"] = PUMP_LABELS.get(row["pump_id"], row["pump_id"])
    return jsonify({
        "containers": rows,
        "low_fraction": NUTRIENT_LOW_FRACTION,
        "colors": nutrients.palette(),
    })


@app.route("/nutrients/<pump_id>", methods=["POST"])
@login_required
def nutrients_set(pump_id):
    if pump_id not in _pump_ids():
        return jsonify({"error": "unknown pump_id: {}".format(pump_id)}), 400
    data = request.get_json(silent=True) or {}
    try:
        nutrients.set_container(
            pump_id,
            capacity_ml=data.get("capacity_ml"),
            level_ml=data.get("level_ml"),
            color=data.get("color"),
        )
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": "could not save: {}".format(e)}), 500
    return jsonify({"ok": True})


# ── Grow records ──────────────────────────────────────────────────────────────
# Grows, plant batches, tent placements, the event log and light times. Pure database
# work: nothing here publishes to MQTT or can move a pump.
def _records_call(fn, *args, **kwargs):
    """Run a grow_records function; bad input is a 400, a database failure a 500."""
    try:
        result = fn(*args, **kwargs)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": "could not save: {}".format(e)}), 500
    return jsonify({"ok": True, "id": result})


def _json_body() -> dict:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


@app.route("/records")
@login_required
def records():
    try:
        return jsonify(grow_records.snapshot())
    except Exception as e:
        return jsonify({"error": "could not read grow records: {}".format(e)}), 500


@app.route("/grows", methods=["POST"])
@login_required
def grows_create():
    d = _json_body()
    return _records_call(grow_records.create_grow, d.get("name"), d.get("start_ts"), d.get("notes"))


@app.route("/grows/<int:grow_id>/finish", methods=["POST"])
@login_required
def grows_finish(grow_id):
    return _records_call(grow_records.finish_grow, grow_id, _json_body().get("end_ts"))


@app.route("/batches", methods=["POST"])
@login_required
def batches_create():
    d = _json_body()
    return _records_call(
        grow_records.create_batch, d.get("grow_id"), d.get("strain"), d.get("source"),
        d.get("plant_count"), tent_id=d.get("tent_id") or grow_records.DEFAULT_TENT,
        start_ts=d.get("start_ts"), notes=d.get("notes"))


@app.route("/batches/<int:batch_id>", methods=["POST"])
@login_required
def batches_update(batch_id):
    return _records_call(grow_records.update_batch, batch_id, _json_body())


@app.route("/transfer", methods=["POST"])
@login_required
def transfer():
    d = _json_body()
    return _records_call(grow_records.transfer, d.get("batch_id"), d.get("to_tent"),
                         ts=d.get("ts"), note=d.get("note"))


@app.route("/flip", methods=["POST"])
@login_required
def flip():
    d = _json_body()
    return _records_call(grow_records.flip, d.get("on_time"), d.get("off_time"), ts=d.get("ts"),
                         photoperiod=d.get("photoperiod"), tent_id=d.get("tent_id") or grow_records.DEFAULT_TENT,
                         note=d.get("note"))


@app.route("/events", methods=["POST"])
@login_required
def events_create():
    d = _json_body()
    return _records_call(grow_records.add_event, d.get("type"), ts=d.get("ts"), tent_id=d.get("tent_id"),
                         grow_id=d.get("grow_id"), batch_id=d.get("batch_id"), data=d.get("data"),
                         note=d.get("note"))


@app.route("/events/<int:event_id>/delete", methods=["POST"])
@login_required
def events_delete(event_id):
    return _records_call(grow_records.delete_event, event_id)


@app.route("/light_schedule", methods=["POST"])
@login_required
def light_schedule_set():
    d = _json_body()
    return _records_call(grow_records.set_light_schedule, d.get("tent_id") or grow_records.DEFAULT_TENT,
                         d.get("on_time"), d.get("off_time"), effective_from=d.get("effective_from"),
                         note=d.get("note"))


@app.route("/equipment", methods=["POST"])
@login_required
def equipment_save():
    return _records_call(grow_records.save_equipment, _json_body())


@app.route("/devices")
@login_required
def devices_status():
    return jsonify(devices.snapshot(_mqtt_connected))


@app.route("/camera/live")
@login_required
def camera_live_status():
    return jsonify(camera_live.status())


@app.route("/camera/live/stream")
@login_required
def camera_live_stream():
    code, result = camera_live.open_stream(request.args.get("id", "")[:32])
    if code != 200:
        return jsonify(result), code
    response = Response(
        camera_live.relay(result),
        content_type=result.headers.get("Content-Type"),
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )
    response.call_on_close(result.close)
    return response


@app.route("/camera/live/stop", methods=["POST"])
@login_required
def camera_live_stop():
    return jsonify({"ok": camera_live.stop()})


def _publish_unretained(topic: str, payload: str) -> bool:
    # Never retained: a retained command would replay on every reconnect, overriding the
    # state a controller restored or switching the humidifier on.
    return _mqtt.publish(topic, payload, qos=0, retain=False).rc == mqtt.MQTT_ERR_SUCCESS


@app.route("/fan", methods=["POST"])
@login_required
def fan_command():
    try:
        power, speed = fan.parse(request.get_json(silent=True))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    if not _mqtt_connected:
        return jsonify({"error": "grow-ui is not connected to the broker"}), 503
    # Waits for the controller's reply (about 5 s at most per step), so the browser gets the result.
    return jsonify(fan.send(_publish_unretained, power, speed))


@app.route("/humidifier", methods=["POST"])
@login_required
def humidifier_command():
    try:
        command = humidifier.parse(request.get_json(silent=True))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    if not _mqtt_connected:
        return jsonify({"error": "grow-ui is not connected to the broker"}), 503
    return jsonify(humidifier.send(_publish_unretained, command))


@app.route("/abort", methods=["POST"])
@login_required
def abort():
    _mqtt.publish(MQTT_CMD_TOPIC, json.dumps({"v": 1, "type": "batch_abort"}))
    return jsonify({"ok": True})


VALID_SENSOR_IDS = {"ph", "ec", "water_temp", "air"}


@app.route("/sensor_read", methods=["POST"])
@login_required
def sensor_read():
    data = request.json or {}
    sensor_ids = [s for s in data.get("sensor_ids", []) if s in VALID_SENSOR_IDS]

    if sensor_ids:
        for sid in sensor_ids:
            payload = {"v": 1, "type": "read", "sensor_id": sid, "request_id": "ui-{}".format(uuid4().hex[:8])}
            _mqtt.publish(SENSOR_CMD_TOPIC, json.dumps(payload))
        broadcast({"type": "ui_event", "state": "sensor_read_sent", "sensors": sensor_ids, "ts": _ts()})
    else:
        payload = {"v": 1, "type": "read_all", "request_id": "ui-{}".format(uuid4().hex[:8])}
        _mqtt.publish(SENSOR_CMD_TOPIC, json.dumps(payload))
        broadcast({"type": "ui_event", "state": "sensor_read_sent", "sensors": ["all"], "ts": _ts()})

    return jsonify({"ok": True})


@app.route("/sensor_cmd", methods=["POST"])
@login_required
def sensor_cmd():
    data = request.json or {}
    sensor_id = data.get("sensor_id", "").strip()
    cmd       = data.get("cmd", "").strip()
    wait_ms   = int(data.get("wait_ms", 900))

    if sensor_id not in {"ph", "ec"}:
        return jsonify({"error": "sensor_id must be ph or ec"}), 400
    if not cmd:
        return jsonify({"error": "cmd is required"}), 400

    payload = {
        "v": 1,
        "type": "raw",
        "sensor_id": sensor_id,
        "cmd": cmd,
        "wait_ms": wait_ms,
        "request_id": "ui-{}".format(uuid4().hex[:8]),
    }
    _mqtt.publish(SENSOR_CMD_TOPIC, json.dumps(payload))
    return jsonify({"ok": True})


@app.route("/command", methods=["POST"])
@login_required
def command():
    data = request.json
    pump_ids = data.get("pump_ids", [])
    cmd = data.get("cmd", "").strip()

    if not pump_ids:
        return jsonify({"error": "no pumps selected"}), 400
    if not cmd:
        return jsonify({"error": "no command specified"}), 400

    valid_pumps = {pid for s in SYSTEMS for pid in s["pumps"].values()}
    invalid = [p for p in pump_ids if p not in valid_pumps]
    if invalid:
        return jsonify({"error": "unknown pump_ids: {}".format(invalid)}), 400

    c = cmd.upper()
    is_motor_dose = c.startswith("D,") or c.startswith("DS,") or c.startswith("DC,") or c == "R"

    if len(pump_ids) > 1 and is_motor_dose:
        # Batch sequential execution for multi-pump motor commands
        batch_id = "manual-{}".format(uuid4().hex[:8])
        payload = {
            "v": 1,
            "type": "batch",
            "request_id": batch_id,
            "options": {"stop_on_error": False},
            "commands": [
                {"item_id": "step-{}".format(i + 1), "pump_id": pid, "cmd": cmd}
                for i, pid in enumerate(pump_ids)
            ],
        }
        _mqtt.publish(MQTT_CMD_TOPIC, json.dumps(payload))
        broadcast({"type": "ui_event", "state": "batch_sent", "request_id": payload["request_id"], "ts": _ts()})
        ml = parse_dose_ml(cmd)
        if ml is not None:
            for pid in pump_ids:
                log_dosing_event(trigger='grow_ui_manual', pump_id=pid, volume_ml=ml, batch_id=batch_id)
    else:
        # Individual commands — queue if motor is busy
        for pid in pump_ids:
            payload = {
                "v": 1,
                "type": "raw",
                "pump_id": pid,
                "cmd": cmd,
                "request_id": "manual-{}".format(uuid4().hex[:6]),
                "options": {"queue_if_busy": True},
            }
            _mqtt.publish(MQTT_CMD_TOPIC, json.dumps(payload))
        ml = parse_dose_ml(cmd)
        if ml is not None:
            for pid in pump_ids:
                log_dosing_event(trigger='grow_ui_manual', pump_id=pid, volume_ml=ml)

    return jsonify({"ok": True, "pump_ids": pump_ids, "cmd": cmd})


@app.route("/stream")
@login_required
def stream():
    """SSE endpoint — each browser connection gets its own message queue."""
    client_q: queue.Queue = queue.Queue(maxsize=200)
    with _sse_lock:
        _sse_clients.append(client_q)

    def generate():
        try:
            yield "data: {}\n\n".format(
                json.dumps({"type": "ui_event", "state": "stream_connected", "ts": _ts()})
            )
            # Immediately reflect current MQTT state so badge is correct on page load
            mqtt_state = "mqtt_connected" if _mqtt_connected else "mqtt_disconnected"
            yield "data: {}\n\n".format(
                json.dumps({"type": "ui_event", "state": mqtt_state, "ts": _ts()})
            )
            # Replay recent events so the browser catches up after a refresh
            with _sse_lock:
                buffered = list(_event_buffer)
            for past_msg in buffered:
                yield past_msg
            while True:
                try:
                    yield client_q.get(timeout=25)
                except queue.Empty:
                    yield ": keepalive\n\n"
        finally:
            with _sse_lock:
                if client_q in _sse_clients:
                    _sse_clients.remove(client_q)

    return Response(
        generate(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


if __name__ == "__main__":
    start_mqtt()
    app.run(host="0.0.0.0", port=5001, debug=False, threaded=True)
