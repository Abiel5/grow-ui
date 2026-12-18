import json
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import grow_records as gr  # noqa: E402

NOW = 1_800_000_000.0      # a fixed "now" so tests do not depend on the clock
DAY = 86400.0


class RecordsTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "grow_history.db")

    # shorthand: every call gets the temporary database and the fixed clock
    def kw(self, **extra):
        return dict(now=NOW, path=self.path, **extra)

    def conn(self):
        c = gr.connect(self.path)
        self.addCleanup(c.close)
        return c

    def rows(self, sql, *args):
        return [dict(r) for r in self.conn().execute(sql, args)]

    def start_grow(self, name="Test grow", batches=1):
        gid = gr.create_grow(name, start_ts=NOW - 30 * DAY, **self.kw())
        ids = [gr.create_batch(gid, "Strain", "clone", 2, start_ts=NOW - 20 * DAY, **self.kw())
               for _ in range(batches)]
        return gid, ids


class SchemaTests(RecordsTestCase):
    def test_creation_is_repeatable_and_seeds_only_tents_and_big_light_times(self):
        for _ in range(3):
            gr.snapshot(**self.kw())
        c = self.conn()
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertEqual(tables - {"sqlite_sequence"}, {
            "tents", "grows", "plant_batches", "placements", "events", "light_schedule", "equipment"})
        self.assertEqual(self.rows("SELECT tent_id, kind FROM tents ORDER BY tent_id"),
                         [{"tent_id": "big", "kind": "both"}, {"tent_id": "small", "kind": "veg"}])
        self.assertEqual(self.rows("SELECT tent_id, on_time, off_time FROM light_schedule"),
                         [{"tent_id": "big", "on_time": "18:00", "off_time": "10:00"}])
        for table in ("grows", "plant_batches", "placements", "events", "equipment"):
            self.assertEqual(c.execute("SELECT COUNT(*) FROM " + table).fetchone()[0], 0, table)

    def test_existing_tables_in_the_shared_database_are_left_alone(self):
        c = sqlite3.connect(self.path)
        c.execute("CREATE TABLE dosing_events (id INTEGER PRIMARY KEY, ts REAL)")
        c.execute("INSERT INTO dosing_events (ts) VALUES (5)")
        c.commit()
        c.close()
        gr.snapshot(**self.kw())
        self.assertEqual(self.rows("SELECT id, ts FROM dosing_events"), [{"id": 1, "ts": 5.0}])

    def test_the_light_seed_is_not_repeated_after_the_schedule_changes(self):
        gr.set_light_schedule("big", "06:00", "18:00", effective_from=NOW - DAY, **self.kw())
        gr.snapshot(**self.kw())
        self.assertEqual(len(self.rows("SELECT * FROM light_schedule")), 2)

    def test_foreign_keys_are_enforced(self):
        gr.snapshot(**self.kw())
        c = self.conn()
        self.assertEqual(c.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        with self.assertRaises(sqlite3.IntegrityError):
            c.execute("INSERT INTO plant_batches (grow_id, plant_count) VALUES (999, 1)")
        with self.assertRaises(sqlite3.IntegrityError):
            c.execute("INSERT INTO events (ts, created_ts, type, tent_id) VALUES (1, 1, 'x', 'nowhere')")

    def test_only_one_open_placement_per_batch(self):
        _, (batch,) = self.start_grow()
        c = self.conn()
        with self.assertRaises(sqlite3.IntegrityError):
            c.execute("INSERT INTO placements (batch_id, tent_id, start_ts) VALUES (?, 'small', 1)", (batch,))


class GrowAndBatchTests(RecordsTestCase):
    def test_one_active_grow_at_a_time(self):
        gid, _ = self.start_grow()
        with self.assertRaises(ValueError):
            gr.create_grow("Another", **self.kw())
        gr.finish_grow(gid, **self.kw())
        self.assertGreater(gr.create_grow("Next", **self.kw()), gid)

    def test_a_new_batch_is_placed_in_the_big_tent(self):
        gid, (batch,) = self.start_grow()
        snap = gr.snapshot(**self.kw())
        b = snap["batches"][0]
        self.assertEqual((b["batch_id"], b["tent_id"], b["plant_count"], b["days_in_tent"]),
                         (batch, "big", 2, 20))
        self.assertEqual(snap["grow"]["grow_id"], gid)

    def test_batch_validation(self):
        gid, _ = self.start_grow()
        for kwargs in ({"plant_count": 0}, {"plant_count": 2.5}, {"plant_count": "x"},
                       {"plant_count": 1, "source": "cutting"}, {"plant_count": 1, "tent_id": "attic"}):
            args = dict(strain="S", source="seed", plant_count=1, tent_id="big")
            args.update(kwargs)
            with self.assertRaises(ValueError, msg=str(kwargs)):
                gr.create_batch(gid, **args, **self.kw())
        with self.assertRaises(ValueError):
            gr.create_batch(999, "S", "seed", 1, **self.kw())

    def test_no_batch_in_a_finished_grow(self):
        gid, _ = self.start_grow()
        gr.finish_grow(gid, **self.kw())
        with self.assertRaises(ValueError):
            gr.create_batch(gid, "S", "seed", 1, **self.kw())

    def test_update_plant_count_and_harvest_fields(self):
        _, (batch,) = self.start_grow()
        gr.update_batch(batch, {"plant_count": 3}, **self.kw())
        gr.update_batch(batch, {"harvest_ts": NOW - 3600, "wet_g": "812.5", "dry_g": 190,
                                "quality_notes": "dense"}, **self.kw())
        row = self.rows("SELECT * FROM plant_batches")[0]
        self.assertEqual((row["plant_count"], row["wet_g"], row["dry_g"], row["quality_notes"]),
                         (3, 812.5, 190.0, "dense"))
        for bad in ({}, {"plant_count": 0}, {"wet_g": -1}, {"grow_id": 2}, {"harvest_ts": 5}):
            with self.assertRaises(ValueError, msg=str(bad)):
                gr.update_batch(batch, bad, **self.kw())
        with self.assertRaises(ValueError):
            gr.update_batch(999, {"plant_count": 1}, **self.kw())

    def test_finishing_a_grow_closes_open_placements(self):
        gid, (batch,) = self.start_grow()
        gr.finish_grow(gid, **self.kw())
        self.assertEqual(self.rows("SELECT end_ts FROM placements")[0]["end_ts"], NOW)
        self.assertEqual(self.rows("SELECT status FROM grows")[0]["status"], "done")
        with self.assertRaises(ValueError):
            gr.finish_grow(gid, **self.kw())


class TransferTests(RecordsTestCase):
    def test_transfer_closes_opens_and_logs_together(self):
        _, (batch,) = self.start_grow()
        ts = NOW - 5 * DAY
        event_id = gr.transfer(batch, "small", ts=ts, note="to veg", **self.kw())
        places = self.rows("SELECT tent_id, start_ts, end_ts FROM placements ORDER BY placement_id")
        self.assertEqual(places, [{"tent_id": "big", "start_ts": NOW - 20 * DAY, "end_ts": ts},
                                  {"tent_id": "small", "start_ts": ts, "end_ts": None}])
        ev = self.rows("SELECT type, tent_id, batch_id, data, note FROM events WHERE event_id = ?", event_id)[0]
        self.assertEqual((ev["type"], ev["tent_id"], ev["batch_id"], ev["note"]), ("transfer", "small", batch, "to veg"))
        self.assertEqual(json.loads(ev["data"]), {"from_tent": "big", "to_tent": "small"})

    def test_a_failure_part_way_leaves_nothing_changed(self):
        _, (batch,) = self.start_grow()
        before = self.rows("SELECT * FROM placements")
        with mock.patch.object(gr, "_insert_event", side_effect=RuntimeError("disk full")):
            with self.assertRaises(RuntimeError):
                gr.transfer(batch, "small", **self.kw())
        self.assertEqual(self.rows("SELECT * FROM placements"), before)
        self.assertEqual(self.rows("SELECT * FROM events"), [])

    def test_bad_transfers_change_nothing(self):
        _, (batch,) = self.start_grow()
        for args, kw in (((batch, "big"), {}),                       # already there
                         ((batch, "attic"), {}),                     # no such tent
                         ((999, "small"), {}),                       # no such batch
                         ((batch, "small"), {"ts": NOW - 25 * DAY})):  # before it arrived
            with self.assertRaises(ValueError, msg=str(args) + str(kw)):
                gr.transfer(*args, **kw, **self.kw())
        self.assertEqual(len(self.rows("SELECT * FROM placements")), 1)
        self.assertIsNone(self.rows("SELECT end_ts FROM placements")[0]["end_ts"])
        self.assertEqual(self.rows("SELECT * FROM events"), [])

    def test_tent_at_follows_the_placements(self):
        _, (batch,) = self.start_grow()
        t1, t2 = NOW - 10 * DAY, NOW - 4 * DAY
        gr.transfer(batch, "small", ts=t1, **self.kw())
        gr.transfer(batch, "big", ts=t2, **self.kw())
        c = self.conn()
        self.assertEqual(gr.tent_at(c, batch, NOW - 15 * DAY), "big")
        self.assertEqual(gr.tent_at(c, batch, t1 + 1), "small")
        self.assertEqual(gr.tent_at(c, batch, t2 + 1), "big")
        self.assertIsNone(gr.tent_at(c, batch, NOW - 25 * DAY))
        self.assertEqual(gr.days_in_tent(c, batch, NOW), 4)

    def test_grow_at_uses_the_batch_placed_in_the_tent(self):
        gid, (batch,) = self.start_grow()
        gr.transfer(batch, "small", ts=NOW - 5 * DAY, **self.kw())
        c = self.conn()
        self.assertEqual(gr.grow_at(c, NOW - 15 * DAY), gid)
        self.assertIsNone(gr.grow_at(c, NOW - 2 * DAY))                # it is in the small tent now
        self.assertEqual(gr.grow_at(c, NOW - 2 * DAY, "small"), gid)


class FlipTests(RecordsTestCase):
    def test_flip_logs_the_event_and_starts_a_light_schedule_together(self):
        gid, _ = self.start_grow()
        ts = NOW - 2 * DAY
        event_id = gr.flip("06:00", "18:00", ts=ts, **self.kw())
        ev = self.rows("SELECT type, grow_id, tent_id FROM events WHERE event_id = ?", event_id)[0]
        self.assertEqual(ev, {"type": "flip", "grow_id": gid, "tent_id": "big"})
        sched = self.rows("SELECT on_time, off_time, effective_from FROM light_schedule ORDER BY id")
        self.assertEqual(sched[-1], {"on_time": "06:00", "off_time": "18:00", "effective_from": ts})
        self.assertIn('"photoperiod": 12.0', self.rows("SELECT data FROM events")[0]["data"])

    def test_flip_is_all_or_nothing(self):
        self.start_grow()
        with mock.patch.object(gr, "_insert_event", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                gr.flip("06:00", "18:00", **self.kw())
        self.assertEqual(len(self.rows("SELECT * FROM light_schedule")), 1)
        self.assertEqual(self.rows("SELECT * FROM events"), [])

    def test_flip_needs_an_active_grow_and_good_times(self):
        with self.assertRaises(ValueError):
            gr.flip("06:00", "18:00", **self.kw())
        self.start_grow()
        for on, off in (("6:00", "18:00"), ("25:00", "18:00"), ("06:00", ""), ("06:00", None)):
            with self.assertRaises(ValueError, msg=str((on, off))):
                gr.flip(on, off, **self.kw())

    def test_stage_is_veg_before_the_flip_and_flower_from_it(self):
        gid, _ = self.start_grow()
        flip_ts = NOW - 10 * DAY
        c = self.conn()
        self.assertEqual(gr.stage_at(c, gid, NOW), "veg")
        gr.flip("06:00", "18:00", ts=flip_ts, **self.kw())
        self.assertEqual(gr.stage_at(c, gid, flip_ts - 1), "veg")
        self.assertEqual(gr.stage_at(c, gid, flip_ts), "flower")
        self.assertEqual(gr.stage_at(c, gid, NOW), "flower")
        self.assertEqual(gr.snapshot(**self.kw())["grow"]["stage"], "flower")

    def test_light_schedule_lookup_around_a_change(self):
        self.start_grow()
        flip_ts = NOW - 10 * DAY
        gr.flip("06:00", "18:00", ts=flip_ts, **self.kw())
        c = self.conn()
        before = gr.light_schedule_at(c, "big", flip_ts - 1)
        after = gr.light_schedule_at(c, "big", flip_ts + 1)
        self.assertEqual((before["on_time"], after["on_time"]), ("18:00", "06:00"))


class EventTests(RecordsTestCase):
    GOOD = {
        "calibration": {"probe": "ph", "points": 3, "slope": 98.5, "result": "ok"},
        "camera_change": {"change": "refocused", "focus": 1200},
        "light_height": {"cm": 45.5},
        "outage": {"kind": "power", "duration_min": 40},
        "reservoir_change": {"volume_gal": 5, "start_ph": 5.9, "start_ec": 1100},
        "topoff": {"volume_gal": 1},
        "flush": {"volume_gal": 5},
        "top": {"amount": "4 plants"},
        "defoliate": {"amount": "light"},
        "trim": {},
        "pest_treatment": {"product": "neem", "area": "whole canopy"},
        "observation": {},
        "nutrient_addition": {"amount": "20 ml CalMag"},
        "other": {},
    }

    def test_every_form_type_can_be_logged(self):
        self.start_grow()
        for etype, data in self.GOOD.items():
            event_id = gr.add_event(etype, ts=NOW - 60, data=data, note="n", **self.kw())
            self.assertGreater(event_id, 0, etype)
        got = {r["type"] for r in self.rows("SELECT type FROM events")}
        self.assertEqual(got, set(self.GOOD))
        self.assertEqual(set(self.GOOD) | set(gr.BUTTON_ONLY), set(gr.EVENT_FIELDS))

    def test_defaults_time_tent_and_active_grow(self):
        gid, _ = self.start_grow()
        gr.add_event("observation", note="leaves look good", **self.kw())
        row = self.rows("SELECT ts, created_ts, tent_id, grow_id FROM events")[0]
        self.assertEqual((row["ts"], row["created_ts"], row["tent_id"], row["grow_id"]), (NOW, NOW, "big", gid))

    def test_backdating_keeps_the_entry_time(self):
        gr.add_event("observation", ts=NOW - 3 * DAY, note="x", **self.kw())
        row = self.rows("SELECT ts, created_ts FROM events")[0]
        self.assertEqual((row["ts"], row["created_ts"]), (NOW - 3 * DAY, NOW))

    def test_bad_input_is_rejected_and_nothing_is_written(self):
        self.start_grow()
        bad = [
            ("mystery", {}),
            ("calibration", {}),                                     # probe required
            ("calibration", {"probe": "orp"}),
            ("calibration", {"probe": "ph", "points": 9}),
            ("calibration", {"probe": "ph", "extra": 1}),            # unknown field
            ("camera_change", {"change": "smashed"}),
            ("camera_change", {"change": "moved", "focus": 5000}),
            ("light_height", {"cm": 0}),
            ("light_height", {"cm": "tall"}),
            ("light_height", {"cm": float("nan")}),
            ("outage", {"kind": "power", "duration_min": -5}),
            ("reservoir_change", {}),
            ("reservoir_change", {"volume_gal": 5, "start_ph": 20}),
            ("topoff", {"volume_gal": True}),
            ("pest_treatment", {"area": "leaves"}),                  # product required
            ("observation", {"anything": 1}),
            ("observation", "not an object"),
            ("transfer", {"from_tent": "big", "to_tent": "small"}),  # button only
            ("flip", {"on_time": "06:00", "off_time": "18:00"}),     # button only
        ]
        for etype, data in bad:
            with self.assertRaises(ValueError, msg="%s %r" % (etype, data)):
                gr.add_event(etype, data=data, **self.kw())
        self.assertEqual(self.rows("SELECT * FROM events"), [])

    def test_bad_time_tent_grow_batch_and_note(self):
        self.start_grow()
        for kwargs in ({"ts": 5}, {"ts": NOW + 3 * DAY}, {"ts": "yesterday"}, {"tent_id": "attic"},
                       {"grow_id": 999}, {"batch_id": 999}, {"note": "x" * 1001}):
            with self.assertRaises(ValueError, msg=str(kwargs)):
                gr.add_event("observation", **kwargs, **self.kw())
        self.assertEqual(self.rows("SELECT * FROM events"), [])

    def test_an_outage_may_carry_its_own_start_time(self):
        gr.add_event("outage", data={"kind": "wifi", "start_ts": NOW - 7200, "duration_min": 90}, **self.kw())
        self.assertIn(str(NOW - 7200), self.rows("SELECT data FROM events")[0]["data"])

    def test_delete_a_mistaken_entry_but_not_a_transfer_or_flip(self):
        _, (batch,) = self.start_grow()
        obs = gr.add_event("observation", note="oops", **self.kw())
        moved = gr.transfer(batch, "small", **self.kw())
        flipped = gr.flip("06:00", "18:00", **self.kw())
        gr.delete_event(obs, path=self.path)
        for event_id in (moved, flipped):
            with self.assertRaises(ValueError):
                gr.delete_event(event_id, path=self.path)
        with self.assertRaises(ValueError):
            gr.delete_event(9999, path=self.path)
        self.assertEqual({r["type"] for r in self.rows("SELECT type FROM events")}, {"transfer", "flip"})

    def test_forms_describe_every_type(self):
        forms = {f["type"]: f for f in gr.event_forms()}
        self.assertEqual(set(forms), set(gr.EVENT_FIELDS))
        self.assertTrue(forms["flip"]["button_only"] and forms["transfer"]["button_only"])
        self.assertFalse(forms["calibration"]["button_only"])
        probe = [f for f in forms["calibration"]["fields"] if f["name"] == "probe"][0]
        self.assertEqual((probe["kind"], probe["required"], probe["choices"]), ("enum", True, ["ph", "ec"]))


class LightAndEquipmentTests(RecordsTestCase):
    def test_new_light_times_are_added_as_history(self):
        gr.set_light_schedule("big", "08:00", "20:00", effective_from=NOW - DAY, note="test", **self.kw())
        snap = gr.snapshot(**self.kw())
        big = [s for s in snap["light_schedule"] if s["tent_id"] == "big"][0]
        self.assertEqual((big["on_time"], big["off_time"], big["hours"]), ("08:00", "20:00", 12.0))
        self.assertEqual(len(self.rows("SELECT * FROM light_schedule")), 2)
        for args in (("attic", "08:00", "20:00"), ("big", "8:00", "20:00"), ("big", "08:00", "24:00")):
            with self.assertRaises(ValueError):
                gr.set_light_schedule(*args, **self.kw())

    def test_equipment_is_optional_and_editable(self):
        eid = gr.save_equipment({"tent_id": "big", "kind": "light", "model": "Bar", "watts": "240"}, **self.kw())
        gr.save_equipment({"equipment_id": eid, "removed_ts": NOW - 60}, **self.kw())
        row = self.rows("SELECT * FROM equipment")[0]
        self.assertEqual((row["kind"], row["watts"], row["removed_ts"]), ("light", 240.0, NOW - 60))
        for bad in ({}, {"watts": -1}, {"tent_id": "attic", "kind": "x"}, {"colour": "red"}):
            with self.assertRaises(ValueError, msg=str(bad)):
                gr.save_equipment(bad, **self.kw())
        with self.assertRaises(ValueError):
            gr.save_equipment({"equipment_id": 99, "kind": "x"}, **self.kw())


class SnapshotTests(RecordsTestCase):
    def test_empty_snapshot(self):
        snap = gr.snapshot(**self.kw())
        self.assertEqual((snap["grow"], snap["batches"], snap["events"], snap["equipment"]), (None, [], [], []))
        self.assertEqual({t["tent_id"] for t in snap["tents"]}, {"big", "small"})
        self.assertEqual(len(snap["event_forms"]), len(gr.EVENT_FIELDS))

    def test_events_newest_first_with_parsed_data(self):
        self.start_grow()
        gr.add_event("light_height", ts=NOW - 3 * DAY, data={"cm": 40}, **self.kw())
        gr.add_event("observation", ts=NOW - DAY, note="later", **self.kw())
        events = gr.snapshot(**self.kw())["events"]
        self.assertEqual([e["type"] for e in events], ["observation", "light_height"])
        self.assertEqual(events[1]["data"], {"cm": 40.0})
        self.assertTrue(all(e["deletable"] for e in events))

    def test_event_limit(self):
        for i in range(5):
            gr.add_event("observation", ts=NOW - i * 60, note=str(i), **self.kw())
        self.assertEqual(len(gr.snapshot(event_limit=3, **self.kw())["events"]), 3)


if __name__ == "__main__":
    unittest.main()
