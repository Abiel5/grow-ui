import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_module  # noqa: E402
import camera_live  # noqa: E402

TOKEN = "test-session-token"
VIDEO = b"--frame\r\nContent-Type: image/jpeg\r\n\r\nJPEG\r\n"


class FakeCamera(BaseHTTPRequestHandler):
    refuse = False
    stops = 0

    def log_message(self, *args):
        pass

    def reply(self, code, content_type, body):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/status":
            self.reply(200, "application/json", json.dumps({"state": "ready"}).encode())
        elif self.refuse:
            self.reply(409, "application/json", json.dumps({"reason": "A photo is due."}).encode())
        else:
            self.reply(200, "multipart/x-mixed-replace; boundary=frame", VIDEO)

    def do_POST(self):
        type(self).stops += 1
        self.reply(200, "application/json", b"{}")


class LiveViewRouteTests(unittest.TestCase):
    def setUp(self):
        FakeCamera.refuse, FakeCamera.stops = False, 0
        server = ThreadingHTTPServer(("127.0.0.1", 0), FakeCamera)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.use(f"http://127.0.0.1:{server.server_address[1]}")
        app_module._authed_tokens.add(TOKEN)
        self.addCleanup(app_module._authed_tokens.discard, TOKEN)
        self.client = app_module.app.test_client()
        self.client.set_cookie("grow_session", TOKEN)

    def use(self, url):
        patch = mock.patch.object(camera_live, "CAMERA_LIVE_URL", url)
        patch.start()
        self.addCleanup(patch.stop)

    def test_every_route_needs_a_login(self):
        anon = app_module.app.test_client()
        for method, path in (("get", "/camera/live"), ("get", "/camera/live/stream"),
                             ("post", "/camera/live/stop")):
            self.assertEqual(getattr(anon, method)(path).status_code, 302, path)
        self.assertEqual(FakeCamera.stops, 0)

    def test_relays_status_video_and_stop(self):
        self.assertEqual(self.client.get("/camera/live").get_json(), {"state": "ready"})
        video = self.client.get("/camera/live/stream?id=a")
        self.assertIn("multipart/x-mixed-replace", video.content_type)
        self.assertEqual(video.data, VIDEO)
        self.assertTrue(self.client.post("/camera/live/stop").get_json()["ok"])
        self.assertEqual(FakeCamera.stops, 1)

    def test_passes_on_a_refusal(self):
        FakeCamera.refuse = True
        r = self.client.get("/camera/live/stream?id=a")
        self.assertEqual((r.status_code, r.get_json()["reason"]), (409, "A photo is due."))

    def test_an_unreachable_camera_is_reported_not_raised(self):
        self.use("http://127.0.0.1:1")
        self.assertEqual(self.client.get("/camera/live").get_json()["state"], "unavailable")
        self.assertEqual(self.client.get("/camera/live/stream?id=a").status_code, 502)
        self.assertFalse(self.client.post("/camera/live/stop").get_json()["ok"])


if __name__ == "__main__":
    unittest.main()
