import copy
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import devices  # noqa: E402
from config import CAMERA_STATUS_TOPIC as TOPIC, MQTT_STATUS_TOPIC  # noqa: E402

T0 = 1_800_000_000.0


def heartbeat(**over):
    msg = {"v": 1, "type": "controller_status", "controller_id": "growcam", "state": "alive",
           "ts": T0, "ip": "10.0.0.198", "uptime_sec": 5000, "chip_temp": 120.2, "wifi_rssi": -52,
           "disk_free_mb": 18000, "outbox_count": 3, "last_capture_ts": T0 - 600,
           "last_capture_status": "ok", "next_capture_ts": T0 + 3600, "clock_synced": True,
           "throttled": False, "timer_enabled": True, "dark_streak": 0}
    msg.update(over)
    return msg


class CameraTestCase(unittest.TestCase):
    def setUp(self):
        self._saved = (copy.deepcopy(devices._state), devices._started_at)
        devices._state["camera"] = copy.deepcopy(devices._state["camera"])
        devices._state["camera"].update(controller_id=None, ip=None, state=None, seen_at=None,
                                        heartbeat={}, status={}, last_event=None)
        devices._started_at = T0 - 3600
        self.addCleanup(self.restore)

    def restore(self):
        devices._state.clear()
        devices._state.update(self._saved[0])
        devices._started_at = self._saved[1]

    def feed(self, msg, now=T0, retained=False):
        devices.record(TOPIC, msg, retained=retained, now=now)

    def view(self, now=T0, connected=True):
        snap = devices.snapshot(connected, now=now)
        return [d for d in snap["devices"] if d["id"] == "camera"][0]


class HealthyTests(CameraTestCase):
    def test_a_normal_heartbeat_is_ok_and_shows_everything(self):
        self.feed(heartbeat())
        v = self.view(T0 + 10)
        self.assertEqual((v["status"], v["reasons"]), ("ok", []))
        self.assertEqual((v["name"], v["controller_id"], v["ip"]), ("Grow camera", "growcam", "10.0.0.198"))
        self.assertEqual((v["wifi_rssi"], v["chip_temp"], v["uptime_sec"]), (-52, 120.2, 5000))
        self.assertEqual((v["disk_free_mb"], v["outbox_count"], v["dark_streak"]), (18000, 3, 0))
        self.assertEqual((v["last_capture_status"], v["next_capture_ts"]), ("ok", T0 + 3600))
        self.assertAlmostEqual(v["last_capture_age_sec"], 610)
        self.assertAlmostEqual(v["heartbeat_age_sec"], 10)

    def test_the_other_devices_are_unaffected(self):
        self.feed(heartbeat())
        snap = devices.snapshot(True, now=T0)
        self.assertEqual([d["id"] for d in snap["devices"]], ["pump", "sensor", "fan", "humidifier", "camera"])
        devices.record(MQTT_STATUS_TOPIC, {"type": "controller_status", "state": "alive"}, now=T0)
        self.assertEqual(self.view()["controller_id"], "growcam")

    def test_not_connected_to_the_broker_is_unknown(self):
        self.feed(heartbeat())
        v = self.view(connected=False)
        self.assertEqual(v["status"], "unknown")


class LivenessTests(CameraTestCase):
    def test_never_heard_is_unknown_then_warn_then_down(self):
        self.assertEqual(self.view(T0 - 3500)["status"], "unknown")   # just after grow-ui started
        self.assertEqual(self.view(T0 - 3600 + 200)["status"], "warn")
        self.assertEqual(self.view(T0 - 3600 + 700)["status"], "down")

    def test_heartbeat_age_thresholds_are_3_and_10_minutes(self):
        self.feed(heartbeat())
        self.assertEqual(self.view(T0 + 170)["status"], "ok")
        v = self.view(T0 + 200)
        self.assertEqual(v["status"], "warn")
        self.assertIn("No heartbeat", v["reasons"][0])
        self.assertEqual(self.view(T0 + 590)["status"], "warn")
        self.assertEqual(self.view(T0 + 601)["status"], "down")

    def test_a_retained_message_does_not_prove_the_camera_is_alive(self):
        self.feed(heartbeat(state="online"), retained=True)
        v = self.view(T0 + 5)
        self.assertIsNone(v["heartbeat_age_sec"])
        self.assertIsNone(v["disk_free_mb"])

    def test_the_last_will_marks_it_down_and_blanks_its_numbers(self):
        self.feed(heartbeat())
        self.feed({"v": 1, "type": "controller_status", "controller_id": "growcam", "state": "offline"},
                  now=T0 + 20, retained=True)
        v = self.view(T0 + 21)
        self.assertEqual(v["status"], "down")
        self.assertIn("offline", v["reasons"][0])
        self.assertIsNone(v["disk_free_mb"])
        self.assertIsNone(v["next_capture_ts"])


class WarningTests(CameraTestCase):
    def warns(self, now=T0 + 5, **over):
        self.feed(heartbeat(**over))
        v = self.view(now)
        return v["status"], v["reasons"]

    def test_failed_last_photo_with_the_reason_from_the_capture_event(self):
        devices.record(TOPIC, {"type": "capture_event", "photo_id": "big_x", "ts": T0 - 5,
                               "status": "failed", "light_seen": None, "error": "focus_failed"}, now=T0 - 5)
        status, reasons = self.warns(last_capture_status="failed")
        self.assertEqual(status, "warn")
        self.assertEqual(reasons, ["Last photo failed: focus_failed"])

    def test_late_photo_only_after_15_minutes_and_only_with_the_timer_on(self):
        late = dict(next_capture_ts=T0 - 1000, last_capture_ts=T0 - 12000)
        status, reasons = self.warns(**late)
        self.assertEqual(status, "warn")
        self.assertIn("scheduled photo", reasons[0])
        self.assertEqual(self.warns(next_capture_ts=T0 - 800, last_capture_ts=T0 - 12000)[0], "ok")
        self.assertEqual(self.warns(timer_enabled=False, **late)[0], "ok")

    def test_a_photo_taken_for_that_slot_clears_the_late_warning(self):
        self.assertEqual(self.warns(next_capture_ts=T0 - 1000, last_capture_ts=T0 - 990)[0], "ok")

    def test_disk_clock_throttling_and_dark_photos(self):
        cases = [({"disk_free_mb": 1500}, "Disk low"), ({"disk_free_mb": 2047}, "Disk low"),
                 ({"clock_synced": False}, "Clock is not synced"), ({"throttled": True}, "Throttled"),
                 ({"dark_streak": 2}, "2 dark photos")]
        for over, text in cases:
            status, reasons = self.warns(**over)
            self.assertEqual(status, "warn", over)
            self.assertIn(text, reasons[0], over)
        for over in ({"disk_free_mb": 2048}, {"dark_streak": 1}):
            self.assertEqual(self.warns(**over)[0], "ok", over)

    def test_several_problems_are_all_listed(self):
        status, reasons = self.warns(disk_free_mb=100, throttled=True, dark_streak=3)
        self.assertEqual((status, len(reasons)), ("warn", 3))

    def test_down_beats_warn(self):
        self.feed(heartbeat(disk_free_mb=100))
        self.assertEqual(self.view(T0 + 700)["status"], "down")


class CaptureEventTests(CameraTestCase):
    def test_the_last_event_is_kept_for_the_card(self):
        self.feed(heartbeat())
        devices.record(TOPIC, {"type": "capture_event", "photo_id": "big_a", "ts": T0 + 30,
                               "status": "ok", "light_seen": 1, "error": None}, now=T0 + 31)
        v = self.view(T0 + 60)
        self.assertEqual((v["last_event"]["photo_id"], v["last_event"]["status"], v["last_event"]["light_seen"]),
                         ("big_a", "ok", 1))
        self.assertAlmostEqual(v["last_event"]["age_sec"], 30)

    def test_a_retained_capture_event_is_ignored_and_junk_is_survived(self):
        devices.record(TOPIC, {"type": "capture_event", "photo_id": "old", "status": "ok"}, retained=True, now=T0)
        self.feed(heartbeat(disk_free_mb="lots", dark_streak=True, last_capture_status="weird",
                            clock_synced="yes"))
        devices.record(TOPIC, {"type": "capture_event", "photo_id": 5, "status": "great", "light_seen": 7,
                               "error": 3}, now=T0)
        v = self.view(T0 + 1)
        self.assertEqual((v["disk_free_mb"], v["dark_streak"], v["last_capture_status"], v["clock_synced"]),
                         (None, None, None, None))
        self.assertEqual(v["last_event"]["status"], None)
        self.assertIsNone(v["last_event"]["photo_id"])


if __name__ == "__main__":
    unittest.main()
