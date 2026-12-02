"""Fan commands: validation, publishing, and matching replies to requests.

The fan controller answers every request on esp32/fan/resp with a fan_response that echoes
the request_id. send() publishes one request at a time and waits for that reply, which is
fed in from the MQTT callback through on_response().
"""
import json
import threading
import time
from uuid import uuid4

import config
from config import FAN_CMD_TOPIC

REPLY_TIMEOUT_SEC = 5.0   # the firmware answers within about this long
MIN_GAP_SEC = 2.0         # a speed change takes ~5 s to settle; do not send them back to back

_STATE_KEYS = ("power", "target_speed", "duty_pct", "rpm", "tach", "runtime_sec")

_pending_lock = threading.Lock()
_pending: dict = {}       # request_id -> {"event": Event, "reply": dict | None}
_send_lock = threading.Lock()
_last_done = 0.0


def parse(data) -> tuple:
    """Return (power, speed) from a request body, or raise ValueError."""
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")
    power = data.get("power")
    speed = data.get("speed")
    if power is None and speed is None:
        raise ValueError("send power and/or speed")
    if power is not None and not isinstance(power, bool):
        raise ValueError("power must be true or false")
    if speed is not None:
        if isinstance(speed, bool) or not isinstance(speed, int):
            raise ValueError("speed must be a whole number")
        if not 0 <= speed <= config.FAN_MAX_SPEED:
            raise ValueError("speed must be 0-{}".format(config.FAN_MAX_SPEED))
    return power, speed


def on_response(msg: dict) -> None:
    """Hand a fan_response to whoever is waiting for its request_id."""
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
        if not publish(FAN_CMD_TOPIC, json.dumps(payload)):
            return {"ok": False, "error": "not_connected"}
        if not entry["event"].wait(REPLY_TIMEOUT_SEC):
            return {"ok": False, "error": "no_reply"}
        return entry["reply"]
    finally:
        with _pending_lock:
            _pending.pop(request_id, None)


def _state(result) -> dict | None:
    """The fan-state fields of a reply's result, with the no-signal -1 turned into None."""
    if not isinstance(result, dict) or "power" not in result:
        return None
    state = {k: result[k] for k in _STATE_KEYS if k in result}
    if isinstance(state.get("rpm"), (int, float)) and state["rpm"] < 0:
        state["rpm"] = None
    return state


def _commands(power, speed) -> list:
    # Switching on: set the speed first so the fan never starts at an old speed.
    # Switching off: stop first; the speed is remembered either way.
    cmds = []
    if power is False:
        cmds.append({"type": "set_power", "power": False})
        if speed is not None:
            cmds.append({"type": "set_speed", "speed": speed})
    else:
        if speed is not None:
            cmds.append({"type": "set_speed", "speed": speed})
        if power is True:
            cmds.append({"type": "set_power", "power": True})
    return cmds


def _run(publish, cmds: list) -> dict:
    steps = []
    state = None
    for cmd in cmds:
        reply = _request(publish, cmd)
        step = {"type": cmd["type"], "ok": bool(reply.get("ok"))}
        for key in ("error", "message"):
            if reply.get(key):
                step[key] = reply[key]
        steps.append(step)
        if reply.get("ok"):
            state = _state(reply.get("result")) or state
            continue
        out = {"ok": False, "error": reply.get("error") or "failed",
               "message": reply.get("message"), "steps": steps}
        if out["error"] == "no_reply":
            # The command may not have arrived, or only the reply was lost: ask what the fan is doing.
            probe = _request(publish, {"type": "get_status"})
            out["state"] = _state(probe.get("result")) if probe.get("ok") else None
        return out
    return {"ok": True, "steps": steps, "state": state}


def send(publish, power, speed) -> dict:
    """Run a power and/or speed change. `publish(topic, payload) -> bool` sends one message.

    Never raises for a device-level failure; the result has ok, and on failure an error
    code (the firmware's own, or no_reply / not_connected), plus the state the fan reports.
    """
    global _last_done
    cmds = _commands(power, speed)
    with _send_lock:
        wait = MIN_GAP_SEC - (time.monotonic() - _last_done)
        if wait > 0:
            time.sleep(wait)
        try:
            return _run(publish, cmds)
        finally:
            _last_done = time.monotonic()
