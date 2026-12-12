import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_module  # noqa: E402
import history  # noqa: E402

TOKEN = "test-session-token"


class RouteTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.object(history, "DB_PATH", os.path.join(self.tmp.name, "grow_history.db"))
        patch.start()
        self.addCleanup(patch.stop)
        # Anything that could publish is watched: these routes must never touch MQTT.
        pub = mock.patch.object(app_module._mqtt, "publish")
        self.publish = pub.start()
        self.addCleanup(pub.stop)
        app_module._authed_tokens.add(TOKEN)
        self.addCleanup(app_module._authed_tokens.discard, TOKEN)
        self.client = app_module.app.test_client()
        self.client.set_cookie("grow_session", TOKEN)

    def post(self, path, body=None):
        return self.client.post(path, json=body if body is not None else {})

    def ok(self, path, body=None):
        r = self.post(path, body)
        self.assertEqual(r.status_code, 200, (path, r.get_json()))
        return r.get_json()["id"]

    def records(self):
        r = self.client.get("/records")
        self.assertEqual(r.status_code, 200)
        return r.get_json()


class AuthTests(RouteTestCase):
    def test_every_records_route_needs_a_login(self):
        anon = app_module.app.test_client()
        for method, path in (("get", "/records"), ("post", "/grows"), ("post", "/grows/1/finish"),
                             ("post", "/batches"), ("post", "/batches/1"), ("post", "/transfer"),
                             ("post", "/flip"), ("post", "/events"), ("post", "/events/1/delete"),
                             ("post", "/light_schedule"), ("post", "/equipment")):
            r = getattr(anon, method)(path, **({"json": {}} if method == "post" else {}))
            self.assertEqual(r.status_code, 302, path)
            self.assertIn("/login", r.headers["Location"])


class WorkflowTests(RouteTestCase):
    def test_a_whole_grow_over_http(self):
        self.assertIsNone(self.records()["grow"])
        grow = self.ok("/grows", {"name": "Spring run", "notes": "first with the camera"})
        batch = self.ok("/batches", {"grow_id": grow, "strain": "Test strain", "source": "clone", "plant_count": 2})
        rec = self.records()
        self.assertEqual((rec["grow"]["name"], rec["grow"]["stage"]), ("Spring run", "veg"))
        self.assertEqual((rec["batches"][0]["tent_id"], rec["batches"][0]["plant_count"]), ("big", 2))

        self.ok("/batches/%d" % batch, {"plant_count": 3})
        self.ok("/events", {"type": "light_height", "data": {"cm": 42}, "note": "after raising"})
        self.ok("/events", {"type": "camera_change", "data": {"change": "refocused", "focus": 1000}})
        self.ok("/transfer", {"batch_id": batch, "to_tent": "small"})
        self.ok("/transfer", {"batch_id": batch, "to_tent": "big"})
        self.ok("/flip", {"on_time": "06:00", "off_time": "18:00"})
        self.ok("/light_schedule", {"tent_id": "small", "on_time": "04:00", "off_time": "22:00"})
        self.ok("/equipment", {"kind": "light", "model": "Bar", "watts": 240})

        rec = self.records()
        self.assertEqual((rec["grow"]["stage"], rec["batches"][0]["plant_count"]), ("flower", 3))
        self.assertEqual({e["type"] for e in rec["events"]}, {"light_height", "camera_change", "transfer", "flip"})
        schedules = {s["tent_id"]: (s["on_time"], s["off_time"]) for s in rec["light_schedule"]}
        self.assertEqual(schedules, {"big": ("06:00", "18:00"), "small": ("04:00", "22:00")})
        self.assertEqual(len(rec["equipment"]), 1)

        self.ok("/grows/%d/finish" % grow)
        self.assertIsNone(self.records()["grow"])
        self.assertEqual(self.publish.call_count, 0)

    def test_a_test_event_can_be_deleted(self):
        event = self.ok("/events", {"type": "observation", "note": "test entry"})
        self.assertEqual(len(self.records()["events"]), 1)
        self.ok("/events/%d/delete" % event)
        self.assertEqual(self.records()["events"], [])

    def test_times_sent_by_the_page_are_stored_as_given(self):
        when = time.time() - 7200
        self.ok("/events", {"type": "observation", "ts": when, "note": "two hours ago"})
        self.assertAlmostEqual(self.records()["events"][0]["ts"], when, places=3)


class ErrorTests(RouteTestCase):
    def test_bad_input_is_a_400_with_a_message(self):
        grow = self.ok("/grows", {"name": "G"})
        cases = [
            ("/grows", {"name": ""}),                                        # name required
            ("/grows", {"name": "second"}),                                  # one active grow
            ("/batches", {"grow_id": grow, "plant_count": 0}),
            ("/batches/99", {"plant_count": 2}),
            ("/events", {"type": "nonsense"}),
            ("/events", {"type": "light_height", "data": {"cm": "tall"}}),
            ("/events", {"type": "transfer", "data": {}}),
            ("/transfer", {"batch_id": 99, "to_tent": "small"}),
            ("/flip", {"on_time": "bad", "off_time": "18:00"}),
            ("/light_schedule", {"on_time": "08:00"}),
            ("/equipment", {}),
            ("/events/999/delete", {}),
        ]
        for path, body in cases:
            r = self.post(path, body)
            self.assertEqual(r.status_code, 400, (path, body, r.get_json()))
            self.assertTrue(r.get_json()["error"], (path, body))

    def test_a_non_json_body_is_treated_as_empty(self):
        r = self.client.post("/grows", data="not json", content_type="text/plain")
        self.assertEqual(r.status_code, 400)

    def test_a_database_failure_is_a_500_not_a_crash(self):
        with mock.patch("grow_records.connect", side_effect=OSError("disk gone")):
            self.assertEqual(self.post("/grows", {"name": "G"}).status_code, 500)
            self.assertEqual(self.client.get("/records").status_code, 500)

    def test_nothing_in_the_records_routes_publishes_to_mqtt(self):
        grow = self.ok("/grows", {"name": "G"})
        batch = self.ok("/batches", {"grow_id": grow, "plant_count": 1})
        self.ok("/transfer", {"batch_id": batch, "to_tent": "small"})
        self.ok("/flip", {"on_time": "06:00", "off_time": "18:00"})
        self.client.get("/records")
        self.publish.assert_not_called()


class DevicesRouteTests(RouteTestCase):
    def test_the_devices_route_includes_the_camera(self):
        r = self.client.get("/devices")
        self.assertEqual(r.status_code, 200)
        self.assertIn("camera", [d["id"] for d in r.get_json()["devices"]])


if __name__ == "__main__":
    unittest.main()
