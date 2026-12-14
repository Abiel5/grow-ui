"""Pass the grow camera's live view through to the browser.

The camera Pi decides whether a stream may run, so that it never gets in the way of a photo.
This module only relays its status, its video and the stop request, behind grow-ui's login.
"""

import http.client
import json
import urllib.error
import urllib.parse
import urllib.request

from config import CAMERA_LIVE_URL

# The camera is on the LAN, so any proxy in the environment is ignored.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_ERRORS = (OSError, ValueError, http.client.HTTPException)


def _unavailable() -> dict:
    return {"state": "unavailable", "reason": "The camera is not reachable."}


def status() -> dict:
    try:
        with _opener.open(CAMERA_LIVE_URL + "/status", timeout=4) as resp:
            return json.load(resp)
    except _ERRORS:
        return _unavailable()


def stop() -> bool:
    try:
        with _opener.open(CAMERA_LIVE_URL + "/stop", data=b"", timeout=6):
            return True
    except _ERRORS:
        return False


def open_stream(stream_id: str) -> tuple:
    """Return (200, open response) or (error code, {"reason": ...})."""
    url = CAMERA_LIVE_URL + "/stream?" + urllib.parse.urlencode({"id": stream_id})
    try:
        return 200, _opener.open(url, timeout=20)
    except urllib.error.HTTPError as err:
        try:
            body = json.load(err)
        except _ERRORS:
            body = _unavailable()
        err.close()
        return err.code, body
    except _ERRORS:
        return 502, _unavailable()


def relay(resp):
    """Yield the video as it arrives, and hang up on the camera when the viewer leaves."""
    try:
        while True:
            chunk = resp.read1(65536)
            if not chunk:
                return
            yield chunk
    except _ERRORS:
        return
    finally:
        resp.close()
