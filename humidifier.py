"""Humidifier commands: validation, publishing, and matching replies to requests.

The humidifier controller answers every request on esp32/humidifier/resp with a
humidifier_response that echoes the request_id. send() publishes one request at a time and
waits for that reply, which is fed in from the MQTT callback through on_response().

Each call is one action the operator asked for. Nothing here switches the humidifier on by
itself, and a command is never sent a second time.
"""
import json
import threading
import time
from uuid import uuid4

from config import HUMIDIFIER_CMD_TOPIC

REPLY_TIMEOUT_SEC = 5.0   # the contract allows about this long for a reply
MIN_GAP_SEC = 1.0         # keeps a burst of clicks from filling the controller's command queue

MODES = ("auto", "manual", "sleep")
TARGET_MODES = ("auto", "sleep")
MIST_MIN, MIST_MAX = 1, 9
TARGET_MIN, TARGET_MAX = 30, 80

_STATE_KEYS = ("mcu_link", "power", "mode", "mist_level", "output_level", "mist_active",
               "humidity", "target_humidity", "target_stop_active", "water_empty",
               "tank_removed", "error_code", "link_shutoff")

_pending_lock = threading.Lock()
_pending: dict = {}       # request_id -> {"event": Event, "reply": dict | None}
_send_lock = threading.Lock()
_last_done = 0.0


def _whole(value, name: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("{} must be a whole number".format(name))
    if not low <= value <= high:
        raise ValueError("{} must be {}-{}".format(name, low, high))
    return value


def parse(data) -> dict:
    """Return the command for a request body, or raise ValueError.

    The body holds one action: {power}, {mode}, {mist_level}, or {target_humidity} with an
    optional mode of auto or sleep to switch to at the same time.
    """
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")
    keys = set(data)
    if keys == {"power"}:
        if not isinstance(data["power"], bool):
            raise ValueError("power must be true or false")
        return {"type": "set_power", "power": data["power"]}
    if keys == {"mode"}:
        if data["mode"] not in MODES:
            raise ValueError("mode must be auto, manual or sleep")
        return {"type": "set_mode", "mode": data["mode"]}
    if keys == {"mist_level"}:
        level = _whole(data["mist_level"], "mist_level", MIST_MIN, MIST_MAX)
        return {"type": "set_mist_level", "level": level}
    if keys in ({"target_humidity"}, {"target_humidity", "mode"}):
        target = _whole(data["target_humidity"], "target_humidity", TARGET_MIN, TARGET_MAX)
        command = {"type": "set_target_humidity", "humidity": target}
        if "mode" in data:
            if data["mode"] not in TARGET_MODES:
                raise ValueError("a target needs mode auto or sleep")
            command["mode"] = data["mode"]
        return command
    raise ValueError("send one of power, mode, mist_level or target_humidity")


def on_response(msg: dict) -> None:
    """Hand a humidifier_response to whoever is waiting for its request_id."""
    if msg.get("type") != "humidifier_response":
        return  # button events share the topic
    with _pending_lock:
        entry = _pending.get(msg.get("request_id"))
    if entry is not None:
        entry["reply"] = msg
        entry["event"].set()


def _request(publish, body: dict) -> dict:
    """Publish one request and wait for its reply. Returns the reply, or an error dict."""
    request_id = "ui-{}".format(uuid4().hex[:8])
    payload = dict(body, v=1, request_id=request_id)
    entry = {"event": threading.Event(), "reply": None}
    with _pending_lock:
        _pending[request_id] = entry
    try:
        if not publish(HUMIDIFIER_CMD_TOPIC, json.dumps(payload)):
            return {"ok": False, "error": "not_connected"}
        if not entry["event"].wait(REPLY_TIMEOUT_SEC):
            return {"ok": False, "error": "no_reply"}
        return entry["reply"]
    finally:
        with _pending_lock:
            _pending.pop(request_id, None)


def _state(result) -> dict | None:
    """The humidifier-state fields of a reply's result."""
    if not isinstance(result, dict) or "mcu_link" not in result:
        return None
    return {k: result[k] for k in _STATE_KEYS if k in result}


def _run(publish, command: dict) -> dict:
    reply = _request(publish, command)
    if reply.get("ok"):
        return {"ok": True, "state": _state(reply.get("result"))}
    out = {"ok": False, "error": reply.get("error") or "failed",
           "message": reply.get("message"), "state": None}
    if out["error"] == "no_reply":
        # The command may not have arrived, or only the reply was lost: ask, do not resend.
        probe = _request(publish, {"type": "get_status"})
        out["state"] = _state(probe.get("result")) if probe.get("ok") else None
    return out


def send(publish, command: dict) -> dict:
    """Run one command from parse(). `publish(topic, payload) -> bool` sends one message.

    Never raises for a device-level failure; the result has ok, and on failure an error
    code (the firmware's own, or no_reply / not_connected). `state` is what the humidifier
    reports, which may differ from what was asked for.
    """
    global _last_done
    with _send_lock:
        wait = MIN_GAP_SEC - (time.monotonic() - _last_done)
        if wait > 0:
            time.sleep(wait)
        try:
            return _run(publish, command)
        finally:
            _last_done = time.monotonic()
