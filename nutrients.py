# coding=utf-8
#
# nutrients.py - how much nutrient is left in each pump's container.
#
# A container's level is the last level the operator set, minus the volume the pump
# reported dispensing since. Usage comes from `pump_event` completions on the pump
# response topic, so doses from any publisher (grow-ui, Mycodo, manual commands) count,
# and nothing depends on the dosing_events log.
#
# The volumes are the firmware's own: pump_reported after a stop, otherwise a timer
# estimate. They are not measured delivery, so the level is an estimate and is meant to
# be corrected by hand when a container is refilled or checked.
#
# Tables live in the shared grow_history.db but are written only by grow-ui, so there is
# no second copy of this schema on the Mycodo side.
#
import math
import sqlite3
import threading
import time

from config import NUTRIENT_DEFAULT_CAPACITY_ML, NUTRIENT_LOW_FRACTION
from history import DB_PATH

_lock = threading.Lock()

MAX_CAPACITY_ML = 20000.0

# Colors a bottle can be filled with. Red is left out because it marks a low container.
COLORS = {
    "blue":   "#38bdf8",
    "green":  "#4ade80",
    "yellow": "#facc15",
    "orange": "#fb923c",
    "pink":   "#f472b6",
    "purple": "#a78bfa",
    "teal":   "#2dd4bf",
    "white":  "#e5e7eb",
}
DEFAULT_COLOR = "blue"


def _conn():
    c = sqlite3.connect(DB_PATH)
    c.row_factory = sqlite3.Row
    return c


def _ensure_schema(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS nutrient_containers (
            pump_id      TEXT PRIMARY KEY,
            capacity_ml  REAL NOT NULL,
            level_ml     REAL,
            level_set_ts REAL,
            color        TEXT
        );
        CREATE TABLE IF NOT EXISTS nutrient_usage (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            ts            REAL NOT NULL,
            pump_id       TEXT NOT NULL,
            volume_ml     REAL NOT NULL,
            request_id    TEXT,
            result_source TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_nutrient_usage_pump_ts
            ON nutrient_usage (pump_id, ts);
    """)
    # The table predates the color column on databases created by the first release.
    columns = {r[1] for r in conn.execute("PRAGMA table_info(nutrient_containers)")}
    if "color" not in columns:
        conn.execute("ALTER TABLE nutrient_containers ADD COLUMN color TEXT")
    conn.commit()


def palette():
    """The selectable colors, in display order."""
    return [{"name": n, "hex": h} for n, h in COLORS.items()]


def dispensed_ml(msg):
    """Volume a completed pump_event dispensed, or None when it carries no amount."""
    for key in ("reported_ml", "estimated_ml"):
        v = msg.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0:
            return float(v)
    return None


def record_pump_event(msg):
    """Count one decoded pump_event message. Ignores anything but a completed dose.

    Never raises: a failed write must not break the MQTT callback.
    """
    if msg.get("type") != "pump_event" or msg.get("state") != "completed":
        return
    pump_id = msg.get("pump_id")
    ml = dispensed_ml(msg)
    if not pump_id or not ml:
        return
    with _lock:
        conn = None
        try:
            conn = _conn()
            _ensure_schema(conn)
            conn.execute(
                "INSERT INTO nutrient_usage (ts, pump_id, volume_ml, request_id, result_source) "
                "VALUES (?, ?, ?, ?, ?)",
                (time.time(), str(pump_id).lower(), ml, msg.get("request_id"), msg.get("result_source")),
            )
            conn.commit()
        except Exception:
            pass
        finally:
            if conn is not None:
                conn.close()


def _view(pump_id, row, used_ml):
    capacity = row["capacity_ml"] if row else NUTRIENT_DEFAULT_CAPACITY_ML
    level = None
    if row is not None and row["level_ml"] is not None:
        level = max(0.0, min(capacity, row["level_ml"] - used_ml))
    fraction = None if level is None else level / capacity
    color = row["color"] if row is not None and row["color"] in COLORS else DEFAULT_COLOR
    return {
        "pump_id": pump_id,
        "color": color,
        "color_hex": COLORS[color],
        "capacity_ml": round(capacity, 1),
        "level_ml": None if level is None else round(level, 1),
        "fraction": None if fraction is None else round(fraction, 4),
        "percent": None if fraction is None else round(fraction * 100),
        "low": fraction is not None and fraction <= NUTRIENT_LOW_FRACTION,
        "used_since_set_ml": None if row is None or row["level_ml"] is None else round(used_ml, 1),
        "set_at": None if row is None else row["level_set_ts"],
    }


def snapshot(pump_ids):
    """Level view for each pump in `pump_ids`, in that order."""
    with _lock:
        conn = _conn()
        try:
            _ensure_schema(conn)
            out = []
            for pid in pump_ids:
                row = conn.execute(
                    "SELECT * FROM nutrient_containers WHERE pump_id = ?", (pid,)
                ).fetchone()
                used = 0.0
                if row is not None and row["level_set_ts"] is not None:
                    used = conn.execute(
                        "SELECT COALESCE(SUM(volume_ml), 0) FROM nutrient_usage "
                        "WHERE pump_id = ? AND ts > ?",
                        (pid, row["level_set_ts"]),
                    ).fetchone()[0]
                out.append(_view(pid, row, used))
            return out
        finally:
            conn.close()


def _positive(value, name):
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError("{} must be a number".format(name))
    if not math.isfinite(v):
        raise ValueError("{} must be a number".format(name))
    return v


def set_container(pump_id, capacity_ml=None, level_ml=None, color=None):
    """Set a container's size, its current level (both in ml) and/or its color.

    Setting the level restarts the count: usage before this moment no longer matters.
    Raises ValueError for bad input and sqlite3.Error if the write fails.
    """
    if capacity_ml is None and level_ml is None and color is None:
        raise ValueError("capacity_ml, level_ml or color is required")
    if color is not None and color not in COLORS:
        raise ValueError("color must be one of: {}".format(", ".join(COLORS)))
    if capacity_ml is not None:
        capacity_ml = _positive(capacity_ml, "capacity_ml")
        if not (0 < capacity_ml <= MAX_CAPACITY_ML):
            raise ValueError("capacity_ml must be between 0 and {:g}".format(MAX_CAPACITY_ML))
    if level_ml is not None:
        level_ml = _positive(level_ml, "level_ml")
        if level_ml < 0:
            raise ValueError("level_ml must be 0 or more")

    with _lock:
        conn = _conn()
        try:
            _ensure_schema(conn)
            row = conn.execute(
                "SELECT * FROM nutrient_containers WHERE pump_id = ?", (pump_id,)
            ).fetchone()
            capacity = capacity_ml if capacity_ml is not None else (
                row["capacity_ml"] if row else NUTRIENT_DEFAULT_CAPACITY_ML)
            if level_ml is not None and level_ml > capacity + 0.05:
                raise ValueError("level_ml is more than the container holds ({:.0f} ml)".format(capacity))

            if capacity_ml is not None or level_ml is not None:
                if level_ml is not None:
                    level, set_ts = min(level_ml, capacity), time.time()
                else:
                    # Capacity only: keep the level as it stands now, so the count carries on.
                    level, set_ts = None, None
                    if row is not None and row["level_ml"] is not None:
                        used = conn.execute(
                            "SELECT COALESCE(SUM(volume_ml), 0) FROM nutrient_usage "
                            "WHERE pump_id = ? AND ts > ?",
                            (pump_id, row["level_set_ts"]),
                        ).fetchone()[0]
                        level = max(0.0, min(capacity, row["level_ml"] - used))
                        set_ts = time.time()

                conn.execute(
                    "INSERT INTO nutrient_containers (pump_id, capacity_ml, level_ml, level_set_ts) "
                    "VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(pump_id) DO UPDATE SET "
                    "capacity_ml = excluded.capacity_ml, "
                    "level_ml = excluded.level_ml, "
                    "level_set_ts = excluded.level_set_ts",
                    (pump_id, capacity, level, set_ts),
                )
            if color is not None:
                # capacity_ml only fills in a brand-new row; an existing one keeps its size.
                conn.execute(
                    "INSERT INTO nutrient_containers (pump_id, capacity_ml, color) VALUES (?, ?, ?) "
                    "ON CONFLICT(pump_id) DO UPDATE SET color = excluded.color",
                    (pump_id, NUTRIENT_DEFAULT_CAPACITY_ML, color),
                )
            conn.commit()
        finally:
            conn.close()
