# coding=utf-8
#
# grow_records.py - grows, plant batches, tent placements, the event log, light schedules
# and equipment.
#
# These tables give the sensor history and the plant photos their context: which grow a
# reading belongs to, which tent a batch was in, when the plants were flipped. They live in
# the shared grow_history.db but are written only by grow-ui, so there is no Mycodo-side copy
# of this schema. Existing tables (sensor_readings, dosing_events, nutrient_*) are untouched.
#
# Pattern follows nutrients.py: the schema is created on first use, writes go through one
# lock, and every function opens its own connection. Foreign keys are enforced.
#
# Timestamps are epoch seconds in UTC, like the other tables. Dates and times of day are
# never parsed out of IDs. Stage (veg or flower) is derived, never stored: see stage_at().
#
import json
import math
import re
import sqlite3
import threading
import time

import history

_lock = threading.RLock()

DEFAULT_TENT = "big"
MIN_TS = 946684800.0            # 2000-01-01: anything earlier is a mistake
MAX_FUTURE_SEC = 24 * 3600      # an event may be at most a day ahead
HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS tents (
    tent_id  TEXT PRIMARY KEY,
    name     TEXT NOT NULL,
    kind     TEXT,
    notes    TEXT
);

CREATE TABLE IF NOT EXISTS grows (
    grow_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    name     TEXT NOT NULL,
    start_ts REAL,
    end_ts   REAL,
    status   TEXT NOT NULL DEFAULT 'active',
    notes    TEXT
);

CREATE TABLE IF NOT EXISTS plant_batches (
    batch_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    grow_id       INTEGER NOT NULL REFERENCES grows(grow_id),
    strain        TEXT,
    source        TEXT,
    plant_count   INTEGER NOT NULL,
    harvest_ts    REAL,
    wet_g         REAL,
    dry_g         REAL,
    quality_notes TEXT,
    notes         TEXT
);

CREATE TABLE IF NOT EXISTS placements (
    placement_id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id     INTEGER NOT NULL REFERENCES plant_batches(batch_id),
    tent_id      TEXT    NOT NULL REFERENCES tents(tent_id),
    start_ts     REAL    NOT NULL,
    end_ts       REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_placements_open
    ON placements (batch_id) WHERE end_ts IS NULL;

CREATE TABLE IF NOT EXISTS events (
    event_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         REAL NOT NULL,
    created_ts REAL NOT NULL,
    type       TEXT NOT NULL,
    tent_id    TEXT REFERENCES tents(tent_id),
    grow_id    INTEGER REFERENCES grows(grow_id),
    batch_id   INTEGER REFERENCES plant_batches(batch_id),
    data       TEXT,
    note       TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_ts      ON events (ts);
CREATE INDEX IF NOT EXISTS idx_events_type_ts ON events (type, ts);

CREATE TABLE IF NOT EXISTS light_schedule (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    tent_id        TEXT NOT NULL REFERENCES tents(tent_id),
    effective_from REAL NOT NULL,
    on_time        TEXT NOT NULL,
    off_time       TEXT NOT NULL,
    note           TEXT
);

CREATE TABLE IF NOT EXISTS equipment (
    equipment_id INTEGER PRIMARY KEY AUTOINCREMENT,
    tent_id      TEXT REFERENCES tents(tent_id),
    kind         TEXT,
    model        TEXT,
    watts        REAL,
    installed_ts REAL,
    removed_ts   REAL,
    notes        TEXT
);
"""

# ── Event types ──────────────────────────────────────────────────────────────
# Field kinds: enum (choices), num / int (min, max), str (max length), hhmm, ts.
# `required` fields must be present; anything not listed is rejected.
LABELS = {
    "calibration": "Probe calibration",
    "camera_change": "Camera change",
    "light_height": "Light height",
    "outage": "Outage",
    "transfer": "Transfer",
    "flip": "Flip to flower",
    "reservoir_change": "Reservoir change",
    "topoff": "Top-off",
    "flush": "Flush",
    "nutrient_addition": "Nutrients added",
    "top": "Topping",
    "defoliate": "Defoliation",
    "trim": "Trim",
    "pest_treatment": "Pest treatment",
    "observation": "Observation",
    "other": "Other",
}

EVENT_FIELDS = {
    "calibration": {
        "probe":  ("enum", True, ("ph", "ec")),
        "points": ("int", False, (1, 5)),
        "slope":  ("num", False, (0, 200)),
        "result": ("str", False, 200),
    },
    "camera_change": {
        "change":    ("enum", True, ("moved", "refocused", "cleaned", "exposure", "started", "other")),
        "camera_id": ("str", False, 60),
        "focus":     ("int", False, (0, 4095)),
    },
    "light_height": {"cm": ("num", True, (0.1, 1000))},
    "outage": {
        "kind":         ("enum", True, ("power", "wifi", "pump", "probe", "other")),
        "start_ts":     ("ts", False, None),
        "duration_min": ("num", False, (0, 10 ** 6)),
    },
    "transfer": {"from_tent": ("str", True, 40), "to_tent": ("str", True, 40)},
    "flip": {
        "photoperiod": ("num", False, (0, 24)),
        "on_time":     ("hhmm", True, None),
        "off_time":    ("hhmm", True, None),
    },
    "reservoir_change": {
        "volume_gal": ("num", True, (0.01, 1000)),
        "start_ph":   ("num", False, (0, 14)),
        "start_ec":   ("num", False, (0, 20000)),
    },
    "topoff": {"volume_gal": ("num", True, (0.01, 1000))},
    "flush":  {"volume_gal": ("num", True, (0.01, 1000))},
    "nutrient_addition": {"amount": ("str", False, 100)},
    "top":       {"amount": ("str", False, 100)},
    "defoliate":  {"amount": ("str", False, 100)},
    "trim":       {"amount": ("str", False, 100)},
    "pest_treatment": {"product": ("str", True, 100), "area": ("str", False, 100)},
    "observation": {},
    "other": {},
}

# These two change other rows, so they are only written by transfer() and flip().
BUTTON_ONLY = ("transfer", "flip")


# ── Connection and schema ────────────────────────────────────────────────────

def connect(path=None):
    conn = sqlite3.connect(path or history.DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def ensure_schema(conn):
    """Create the tables if needed and seed the two tents and the big tent's light times."""
    conn.executescript(SCHEMA)
    with conn:
        conn.execute("INSERT OR IGNORE INTO tents (tent_id, name, kind) VALUES ('big', 'Big tent', 'both')")
        conn.execute("INSERT OR IGNORE INTO tents (tent_id, name, kind) VALUES ('small', 'Small tent', 'veg')")
        has = conn.execute("SELECT 1 FROM light_schedule WHERE tent_id = 'big'").fetchone()
        if not has:
            conn.execute("INSERT INTO light_schedule (tent_id, effective_from, on_time, off_time, note) "
                         "VALUES ('big', 0, '18:00', '10:00', 'initial schedule')")


class _Db:
    """`with _Db() as conn:` - lock held, schema ensured, connection closed afterwards."""

    def __init__(self, path=None):
        self.path = path

    def __enter__(self):
        _lock.acquire()
        try:
            self.conn = connect(self.path)
            ensure_schema(self.conn)
        except BaseException:
            _lock.release()
            raise
        return self.conn

    def __exit__(self, *exc):
        try:
            self.conn.close()
        finally:
            _lock.release()
        return False


# ── Input checks ─────────────────────────────────────────────────────────────

def _fail(msg):
    raise ValueError(msg)


def _number(value, name, lo=None, hi=None):
    if isinstance(value, bool) or value is None or value == "":
        _fail("{} must be a number".format(name))
    try:
        v = float(value)
    except (TypeError, ValueError):
        _fail("{} must be a number".format(name))
    if not math.isfinite(v):
        _fail("{} must be a number".format(name))
    if lo is not None and v < lo:
        _fail("{} must be at least {}".format(name, lo))
    if hi is not None and v > hi:
        _fail("{} must be at most {}".format(name, hi))
    return v


def _integer(value, name, lo=None, hi=None):
    v = _number(value, name, lo, hi)
    if v != int(v):
        _fail("{} must be a whole number".format(name))
    return int(v)


def _text(value, name, max_len, required=False):
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            _fail("{} is required".format(name))
        return None
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        _fail("{} must be text".format(name))
    s = str(value).strip()
    if len(s) > max_len:
        _fail("{} is too long (at most {} characters)".format(name, max_len))
    return s


def _timestamp(value, name, now=None, default=None):
    if value is None or value == "":
        return default
    v = _number(value, name)
    now = time.time() if now is None else now
    if v < MIN_TS:
        _fail("{} is not a valid date".format(name))
    if v > now + MAX_FUTURE_SEC:
        _fail("{} is more than a day in the future".format(name))
    return v


def _hhmm(value, name):
    if not isinstance(value, str) or not HHMM.match(value.strip()):
        _fail("{} must be a time like 18:00".format(name))
    return value.strip()


def _clean_data(event_type, data, now, event_ts):
    """Validate the per-type fields. Returns the dict to store."""
    spec = EVENT_FIELDS[event_type]
    data = data or {}
    if not isinstance(data, dict):
        _fail("data must be an object")
    unknown = sorted(set(data) - set(spec))
    if unknown:
        _fail("unknown field for {}: {}".format(event_type, ", ".join(unknown)))
    out = {}
    for name, (kind, required, opt) in spec.items():
        value = data.get(name)
        if value is None or value == "":
            if required:
                _fail("{} is required".format(name))
            continue
        if kind == "enum":
            if value not in opt:
                _fail("{} must be one of: {}".format(name, ", ".join(opt)))
            out[name] = value
        elif kind == "num":
            out[name] = _number(value, name, *opt)
        elif kind == "int":
            out[name] = _integer(value, name, *opt)
        elif kind == "str":
            out[name] = _text(value, name, opt, required)
        elif kind == "hhmm":
            out[name] = _hhmm(value, name)
        elif kind == "ts":
            out[name] = _timestamp(value, name, now)
    return out


def event_forms():
    """The form definition for each event type, so the page is built from one source."""
    forms = []
    for etype, spec in EVENT_FIELDS.items():
        fields = []
        for name, (kind, required, opt) in spec.items():
            f = {"name": name, "kind": kind, "required": required}
            if kind == "enum":
                f["choices"] = list(opt)
            elif kind in ("num", "int"):
                f["min"], f["max"] = opt
            elif kind == "str":
                f["max_len"] = opt
            fields.append(f)
        forms.append({"type": etype, "label": LABELS[etype], "fields": fields,
                      "button_only": etype in BUTTON_ONLY})
    return forms


# ── Lookups ──────────────────────────────────────────────────────────────────

def _tent_exists(conn, tent_id):
    return conn.execute("SELECT 1 FROM tents WHERE tent_id = ?", (tent_id,)).fetchone() is not None


def _need_tent(conn, tent_id):
    if not isinstance(tent_id, str) or not _tent_exists(conn, tent_id):
        _fail("unknown tent: {}".format(tent_id))
    return tent_id


def active_grow(conn):
    return conn.execute("SELECT * FROM grows WHERE status = 'active' ORDER BY grow_id DESC LIMIT 1").fetchone()


def _need_grow(conn, grow_id):
    row = conn.execute("SELECT * FROM grows WHERE grow_id = ?", (grow_id,)).fetchone()
    if row is None:
        _fail("unknown grow: {}".format(grow_id))
    return row


def _need_batch(conn, batch_id):
    row = conn.execute("SELECT * FROM plant_batches WHERE batch_id = ?", (batch_id,)).fetchone()
    if row is None:
        _fail("unknown batch: {}".format(batch_id))
    return row


def _open_placement(conn, batch_id):
    return conn.execute("SELECT * FROM placements WHERE batch_id = ? AND end_ts IS NULL", (batch_id,)).fetchone()


# ── Derived values (never stored) ────────────────────────────────────────────

def tent_at(conn, batch_id, ts):
    """The tent a batch was in at ts, or None."""
    row = conn.execute(
        "SELECT tent_id FROM placements WHERE batch_id = ? AND start_ts <= ? "
        "AND (end_ts IS NULL OR end_ts > ?) ORDER BY start_ts DESC LIMIT 1", (batch_id, ts, ts)).fetchone()
    return row["tent_id"] if row else None


def days_in_tent(conn, batch_id, now=None):
    """Whole days since the open placement started, or None if the batch is in no tent."""
    now = time.time() if now is None else now
    row = _open_placement(conn, batch_id)
    return None if row is None else max(0, int((now - row["start_ts"]) // 86400))


def stage_at(conn, grow_id, ts):
    """'veg' before the grow's first flip event at or before ts, 'flower' once one has happened."""
    row = conn.execute("SELECT 1 FROM events WHERE type = 'flip' AND grow_id = ? AND ts <= ? LIMIT 1",
                       (grow_id, ts)).fetchone()
    return "flower" if row else "veg"


def grow_at(conn, ts, tent_id=DEFAULT_TENT):
    """The grow that had a batch placed in the tent at ts (for sensor readings and doses)."""
    row = conn.execute(
        "SELECT b.grow_id FROM placements p JOIN plant_batches b ON b.batch_id = p.batch_id "
        "WHERE p.tent_id = ? AND p.start_ts <= ? AND (p.end_ts IS NULL OR p.end_ts > ?) "
        "ORDER BY p.start_ts DESC LIMIT 1", (tent_id, ts, ts)).fetchone()
    return row["grow_id"] if row else None


def light_schedule_at(conn, tent_id, ts):
    return conn.execute(
        "SELECT * FROM light_schedule WHERE tent_id = ? AND effective_from <= ? "
        "ORDER BY effective_from DESC, id DESC LIMIT 1", (tent_id, ts)).fetchone()


def _hours_between(on_time, off_time):
    on = int(on_time[:2]) * 60 + int(on_time[3:])
    off = int(off_time[:2]) * 60 + int(off_time[3:])
    return round(((off - on) % 1440 or 1440) / 60, 2)


# ── Writes ───────────────────────────────────────────────────────────────────

def _insert_event(conn, etype, ts, now, tent_id, grow_id, batch_id, data, note):
    cur = conn.execute(
        "INSERT INTO events (ts, created_ts, type, tent_id, grow_id, batch_id, data, note) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (ts, now, etype, tent_id, grow_id, batch_id, json.dumps(data) if data else None, note))
    return cur.lastrowid


def _event_context(conn, tent_id, grow_id, batch_id):
    tent_id = _need_tent(conn, tent_id or DEFAULT_TENT)
    if grow_id in (None, ""):
        g = active_grow(conn)
        grow_id = g["grow_id"] if g else None
    else:
        grow_id = _integer(grow_id, "grow_id")
        _need_grow(conn, grow_id)
    if batch_id in (None, ""):
        batch_id = None
    else:
        batch_id = _integer(batch_id, "batch_id")
        _need_batch(conn, batch_id)
    return tent_id, grow_id, batch_id


def add_event(etype, ts=None, tent_id=None, grow_id=None, batch_id=None, data=None, note=None,
              now=None, path=None):
    """Log one event of a form type. Returns its event_id."""
    if etype not in EVENT_FIELDS:
        _fail("unknown event type: {}".format(etype))
    if etype in BUTTON_ONLY:
        _fail("{} events are made with the {} button".format(etype, "Transfer" if etype == "transfer" else "Flip"))
    now = time.time() if now is None else now
    ts = _timestamp(ts, "time", now, default=now)
    note = _text(note, "note", 1000)
    clean = _clean_data(etype, data, now, ts)
    with _Db(path) as conn:
        tent_id, grow_id, batch_id = _event_context(conn, tent_id, grow_id, batch_id)
        with conn:
            return _insert_event(conn, etype, ts, now, tent_id, grow_id, batch_id, clean, note)


def delete_event(event_id, path=None):
    """Remove a logged event (for a mistaken entry). Transfers and flips have side effects."""
    with _Db(path) as conn:
        row = conn.execute("SELECT type FROM events WHERE event_id = ?", (event_id,)).fetchone()
        if row is None:
            _fail("unknown event: {}".format(event_id))
        if row["type"] in BUTTON_ONLY:
            _fail("{} events cannot be deleted; they changed other records".format(row["type"]))
        with conn:
            conn.execute("DELETE FROM events WHERE event_id = ?", (event_id,))


def create_grow(name, start_ts=None, notes=None, now=None, path=None):
    now = time.time() if now is None else now
    name = _text(name, "name", 100, required=True)
    start_ts = _timestamp(start_ts, "start", now, default=now)
    notes = _text(notes, "notes", 1000)
    with _Db(path) as conn:
        if active_grow(conn):
            _fail("a grow is already active; finish it before starting another")
        with conn:
            return conn.execute("INSERT INTO grows (name, start_ts, status, notes) VALUES (?, ?, 'active', ?)",
                                (name, start_ts, notes)).lastrowid


def finish_grow(grow_id, end_ts=None, now=None, path=None):
    """Mark a grow done and close its batches' open placements at the same moment."""
    now = time.time() if now is None else now
    end_ts = _timestamp(end_ts, "end", now, default=now)
    with _Db(path) as conn:
        g = _need_grow(conn, grow_id)
        if g["status"] != "active":
            _fail("that grow is already finished")
        if g["start_ts"] is not None and end_ts < g["start_ts"]:
            _fail("end is before the start")
        with conn:
            conn.execute("UPDATE placements SET end_ts = ? WHERE end_ts IS NULL AND batch_id IN "
                         "(SELECT batch_id FROM plant_batches WHERE grow_id = ?) AND start_ts <= ?",
                         (end_ts, grow_id, end_ts))
            conn.execute("UPDATE grows SET status = 'done', end_ts = ? WHERE grow_id = ?", (end_ts, grow_id))


def create_batch(grow_id, strain, source, plant_count, tent_id=DEFAULT_TENT, start_ts=None,
                 notes=None, now=None, path=None):
    """A group of one strain that moves together, placed in a tent. Returns its batch_id."""
    now = time.time() if now is None else now
    strain = _text(strain, "strain", 100)
    if source not in (None, "", "clone", "seed"):
        _fail("source must be clone or seed")
    source = source or None
    count = _integer(plant_count, "plant count", 1, 1000)
    start_ts = _timestamp(start_ts, "start", now, default=now)
    notes = _text(notes, "notes", 1000)
    with _Db(path) as conn:
        grow = _need_grow(conn, _integer(grow_id, "grow_id"))
        if grow["status"] != "active":
            _fail("that grow is finished")
        tent_id = _need_tent(conn, tent_id or DEFAULT_TENT)
        with conn:
            batch_id = conn.execute(
                "INSERT INTO plant_batches (grow_id, strain, source, plant_count, notes) VALUES (?, ?, ?, ?, ?)",
                (grow["grow_id"], strain, source, count, notes)).lastrowid
            conn.execute("INSERT INTO placements (batch_id, tent_id, start_ts) VALUES (?, ?, ?)",
                         (batch_id, tent_id, start_ts))
        return batch_id


BATCH_EDITABLE = ("strain", "plant_count", "harvest_ts", "wet_g", "dry_g", "quality_notes", "notes")


def update_batch(batch_id, fields, now=None, path=None):
    """Change a batch's plant count, strain or harvest details. Only the keys given change."""
    now = time.time() if now is None else now
    if not isinstance(fields, dict):
        _fail("fields must be an object")
    unknown = sorted(set(fields) - set(BATCH_EDITABLE))
    if unknown:
        _fail("cannot change: {}".format(", ".join(unknown)))
    clean = {}
    for key, value in fields.items():
        if key == "plant_count":
            clean[key] = _integer(value, "plant count", 1, 1000)
        elif key == "harvest_ts":
            clean[key] = None if value in (None, "") else _timestamp(value, "harvest time", now)
        elif key in ("wet_g", "dry_g"):
            clean[key] = None if value in (None, "") else _number(value, key, 0, 10 ** 6)
        elif key == "strain":
            clean[key] = _text(value, key, 100)
        else:
            clean[key] = _text(value, key, 1000)
    if not clean:
        _fail("nothing to change")
    with _Db(path) as conn:
        _need_batch(conn, batch_id)
        sets = ", ".join("{} = ?".format(k) for k in clean)
        with conn:
            conn.execute("UPDATE plant_batches SET {} WHERE batch_id = ?".format(sets),
                         list(clean.values()) + [batch_id])


def transfer(batch_id, to_tent, ts=None, note=None, now=None, path=None):
    """Move a batch: close its open placement, open the new one, log the event.

    All three happen in one transaction, so a failure leaves nothing half done.
    """
    now = time.time() if now is None else now
    ts = _timestamp(ts, "time", now, default=now)
    note = _text(note, "note", 1000)
    with _Db(path) as conn:
        batch = _need_batch(conn, _integer(batch_id, "batch_id"))
        to_tent = _need_tent(conn, to_tent)
        current = _open_placement(conn, batch["batch_id"])
        if current is None:
            _fail("that batch is not in a tent")
        if current["tent_id"] == to_tent:
            _fail("that batch is already in the {} tent".format(to_tent))
        if ts < current["start_ts"]:
            _fail("the transfer time is before the batch arrived in {}".format(current["tent_id"]))
        data = {"from_tent": current["tent_id"], "to_tent": to_tent}
        with conn:
            conn.execute("UPDATE placements SET end_ts = ? WHERE placement_id = ?", (ts, current["placement_id"]))
            conn.execute("INSERT INTO placements (batch_id, tent_id, start_ts) VALUES (?, ?, ?)",
                         (batch["batch_id"], to_tent, ts))
            return _insert_event(conn, "transfer", ts, now, to_tent, batch["grow_id"], batch["batch_id"], data, note)


def flip(on_time, off_time, ts=None, photoperiod=None, tent_id=DEFAULT_TENT, note=None, now=None, path=None):
    """Flip the active grow to flower: log the event and start a new light schedule together."""
    now = time.time() if now is None else now
    ts = _timestamp(ts, "time", now, default=now)
    on_time, off_time = _hhmm(on_time, "on_time"), _hhmm(off_time, "off_time")
    note = _text(note, "note", 1000)
    photoperiod = _hours_between(on_time, off_time) if photoperiod in (None, "") else _number(photoperiod, "photoperiod", 0, 24)
    with _Db(path) as conn:
        grow = active_grow(conn)
        if grow is None:
            _fail("there is no active grow to flip")
        tent_id = _need_tent(conn, tent_id or DEFAULT_TENT)
        data = {"photoperiod": photoperiod, "on_time": on_time, "off_time": off_time}
        with conn:
            event_id = _insert_event(conn, "flip", ts, now, tent_id, grow["grow_id"], None, data, note)
            conn.execute("INSERT INTO light_schedule (tent_id, effective_from, on_time, off_time, note) "
                         "VALUES (?, ?, ?, ?, 'flip')", (tent_id, ts, on_time, off_time))
        return event_id


def set_light_schedule(tent_id, on_time, off_time, effective_from=None, note=None, now=None, path=None):
    """A new set of light times from a date on. Earlier rows are kept as history."""
    now = time.time() if now is None else now
    effective_from = _timestamp(effective_from, "effective from", now, default=now)
    on_time, off_time = _hhmm(on_time, "on_time"), _hhmm(off_time, "off_time")
    note = _text(note, "note", 300)
    with _Db(path) as conn:
        tent_id = _need_tent(conn, tent_id or DEFAULT_TENT)
        with conn:
            return conn.execute("INSERT INTO light_schedule (tent_id, effective_from, on_time, off_time, note) "
                                "VALUES (?, ?, ?, ?, ?)", (tent_id, effective_from, on_time, off_time, note)).lastrowid


def save_equipment(fields, now=None, path=None):
    """Add a piece of equipment, or change one when `equipment_id` is given. Optional data."""
    now = time.time() if now is None else now
    if not isinstance(fields, dict):
        _fail("fields must be an object")
    clean = {}
    for key, value in fields.items():
        if key == "equipment_id":
            continue
        if key == "tent_id":
            clean[key] = value or None
        elif key in ("kind", "model"):
            clean[key] = _text(value, key, 100)
        elif key == "notes":
            clean[key] = _text(value, key, 1000)
        elif key == "watts":
            clean[key] = None if value in (None, "") else _number(value, key, 0, 100000)
        elif key in ("installed_ts", "removed_ts"):
            clean[key] = None if value in (None, "") else _timestamp(value, key, now)
        else:
            _fail("unknown field: {}".format(key))
    if not clean:
        _fail("nothing to save")
    with _Db(path) as conn:
        if clean.get("tent_id"):
            _need_tent(conn, clean["tent_id"])
        eid = fields.get("equipment_id")
        with conn:
            if eid in (None, ""):
                cols = ", ".join(clean)
                marks = ", ".join("?" for _ in clean)
                return conn.execute("INSERT INTO equipment ({}) VALUES ({})".format(cols, marks),
                                    list(clean.values())).lastrowid
            eid = _integer(eid, "equipment_id")
            if conn.execute("SELECT 1 FROM equipment WHERE equipment_id = ?", (eid,)).fetchone() is None:
                _fail("unknown equipment: {}".format(eid))
            sets = ", ".join("{} = ?".format(k) for k in clean)
            conn.execute("UPDATE equipment SET {} WHERE equipment_id = ?".format(sets), list(clean.values()) + [eid])
            return eid


# ── Reads for the Grow tab ───────────────────────────────────────────────────

def _event_view(row):
    data = None
    if row["data"]:
        try:
            data = json.loads(row["data"])
        except ValueError:
            data = None
    return {"event_id": row["event_id"], "ts": row["ts"], "created_ts": row["created_ts"],
            "type": row["type"], "label": LABELS.get(row["type"], row["type"]),
            "tent_id": row["tent_id"], "grow_id": row["grow_id"], "batch_id": row["batch_id"],
            "data": data, "note": row["note"], "deletable": row["type"] not in BUTTON_ONLY}


def snapshot(now=None, event_limit=50, path=None):
    """Everything the Grow tab shows."""
    now = time.time() if now is None else now
    with _Db(path) as conn:
        tents = [dict(r) for r in conn.execute("SELECT * FROM tents ORDER BY tent_id")]
        grow = active_grow(conn)
        grow_view, batches = None, []
        if grow is not None:
            grow_view = dict(grow, stage=stage_at(conn, grow["grow_id"], now))
            for b in conn.execute("SELECT * FROM plant_batches WHERE grow_id = ? ORDER BY batch_id", (grow["grow_id"],)):
                place = _open_placement(conn, b["batch_id"])
                batches.append(dict(b, tent_id=place["tent_id"] if place else None,
                                    placed_ts=place["start_ts"] if place else None,
                                    days_in_tent=days_in_tent(conn, b["batch_id"], now)))
        schedules = []
        for t in tents:
            row = light_schedule_at(conn, t["tent_id"], now)
            if row is not None:
                schedules.append({"tent_id": t["tent_id"], "on_time": row["on_time"], "off_time": row["off_time"],
                                  "effective_from": row["effective_from"], "note": row["note"],
                                  "hours": _hours_between(row["on_time"], row["off_time"])})
        events = [_event_view(r) for r in conn.execute("SELECT * FROM events ORDER BY ts DESC, event_id DESC LIMIT ?", (event_limit,))]
        equipment = [dict(r) for r in conn.execute("SELECT * FROM equipment ORDER BY equipment_id")]
        return {"now": now, "tents": tents, "grow": grow_view, "batches": batches,
                "light_schedule": schedules, "events": events, "equipment": equipment,
                "event_forms": event_forms()}
