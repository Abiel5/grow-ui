# CLAUDE.md

## Purpose

grow-ui is a lightweight Flask control panel for a hydroponic dosing system. It runs on
the Raspberry Pi and is the day-to-day operator interface: mix nutrients, run pumps by
hand, read sensors, review history. It is a dedicated panel for one grow, not a general
automation platform.

It does five things:

- computes nutrient doses from gallons, growth stage and strength, and publishes them as
  one `batch` to the pump ESP32 over MQTT
- sends manual pump commands, sensor read/calibration commands, fan speed and power, and
  humidifier power, mode, mist level and target
- streams ESP32 messages to the browser over SSE (all except the fan and humidifier's)
- logs doses to a shared SQLite database and shows that history
- keeps the grow records (grows, plant batches, tents, the event log, light times) that give
  the sensor history and the plant photos their context, and shows the grow camera's health

## Where it sits

- **grow-ui (this repo):** operator UI, nutrient math, command dispatch
- **ESP32 pump controller:** executes batches, reports events. Owns I2C addresses, PROFET
  channels and motor scheduling.
- **ESP32 sensor controller:** reads pH, EC, water temp, air temp/humidity
- **ESP32 fan controller:** drives one fan and reports speed, tach state and runtime. grow-ui
  controls it from the Climate tab and shows its health on the Devices tab.
- **ESP32 humidifier controller:** replacement firmware on the Wi-Fi module of a Levoit
  Classic 300S. grow-ui controls it from the Climate tab and shows its health on Devices.
- **Grow camera (a separate Raspberry Pi):** photographs the canopy on a schedule and reports
  its health on `growcam/status`. grow-ui shows it on the Devices tab and does not control it.
- **Mycodo (on the same Pi):** collects sensor readings for its dashboard and writes them
  to the shared database. Event-driven dosing from Mycodo is planned.

grow-ui never knows an I2C address or GPIO pin; it speaks only in `pump_id` and
`sensor_id` names. Mycodo can also publish to `esp32/pump/cmd`. The two do not
coordinate, so never run a batch from both at once.

## Stack

Python 3.10+, Flask 3, `paho-mqtt` 2.x (callback API `VERSION2`), `python-dotenv`, a
vanilla-JS single page (no framework), SQLite.

## Files

- `app.py` — routes, MQTT client, SSE broadcast, dosing logic, auth
- `config.py` — loads `.env`; topics, recipes, systems, delays, defaults
- `history.py` — SQLite writes for `dosing_events`, reads for the History tab
- `nutrients.py` — container sizes and levels for the Nutrient Levels card, and the
  usage counted from the pump's completion events
- `grow_records.py` — the grow-records tables, per-type event validation, transfer and flip,
  and the derived lookups (tent, stage, grow at a time) for the Grow tab
- `devices.py` — in-memory health of the four ESP32s and the grow camera (heartbeats, sensor pass/fail, last
  batch, fan speed and tach state, humidifier state), judged against the `DEVICE_*` thresholds; feeds the
  Devices tab
- `camera_live.py` — relays the grow camera's live view (status, video, stop) behind the login
- `templates/_live_view.html` — the live view controls and their script. No tracked page includes it;
  a part of the page that is kept outside git does, on the grow camera's card
- `fan.py` — fan command validation, publishing, and matching replies to requests
- `humidifier.py` — the same for the humidifier
- `templates/index.html` — the whole UI (Pumps, Sensors, Climate, Grow, History, Devices tabs)
- `tests/` — `unittest` tests (records, camera device logic, the records routes)
- `deploy/mosquitto/` — the broker access rules (`acl`) and how to apply them
- `docs/mqtt_clients.md` — every MQTT client, its login, topics and where its credentials live
- `templates/login.html` — login form
- `.env` — secrets and overrides (gitignored)

### Routes (all except `/login` require login)

| Route | Purpose |
|---|---|
| `POST /preview` | Compute doses and delays for display |
| `POST /dose` | Build and publish the `batch`, log doses |
| `POST /abort` | Publish `{"v":1,"type":"batch_abort"}` |
| `POST /command` | Manual pump command (single or multi-pump) |
| `POST /sensor_read` | `read` / `read_all` to the sensor ESP32 |
| `POST /sensor_cmd` | Raw Atlas command for `ph` or `ec` (calibration) |
| `GET /history` | Last 50 dosing events and sensor readings |
| `GET /nutrients` | Level, size and low flag for every pump's container |
| `POST /nutrients/<pump_id>` | Set a container's `capacity_ml`, `level_ml` and/or `color` (refill, correction or recolor) |
| `POST /fan` | Fan `{power?, speed?}`; waits for the controller's reply and returns the result |
| `POST /humidifier` | One of `{power}`, `{mode}`, `{mist_level}`, `{target_humidity, mode?}`; waits for the reply and returns the reported state |
| `GET /records` | Everything the Grow tab shows: current grow, batches, tents, light times, recent events, equipment, and the event form definitions |
| `POST /grows`, `POST /grows/<id>/finish` | Start a grow (one at a time), finish it and close its placements |
| `POST /batches`, `POST /batches/<id>` | Add a batch (placed in a tent), change plant count or harvest fields |
| `POST /transfer` | Move a batch to another tent: closes and opens placements and logs the event in one transaction |
| `POST /flip` | Flip the grow to flower: logs the event and starts a new light schedule in one transaction |
| `POST /events`, `POST /events/<id>/delete` | Log a form event, or delete a mistaken one (not transfers or flips) |
| `POST /light_schedule` | Add a new set of light times for a tent from a given time |
| `POST /equipment` | Add or change a piece of equipment (optional) |
| `GET /devices` | Live status of the four controllers and the camera, with ages measured on the server |
| `GET /stream` | SSE stream of all MQTT traffic |
| `GET /camera/live`, `GET /camera/live/stream`, `POST /camera/live/stop` | Live view: whether it may start, the MJPEG video, and stop. The camera Pi decides; grow-ui only relays |

## MQTT

JSON only, every message has `"v": 1`, commands carry a `request_id` the firmware echoes.

| Topic | Direction |
|---|---|
| `esp32/pump/cmd` | publish |
| `esp32/pump/resp`, `esp32/pump/status` | subscribe |
| `esp32/sensors/cmd` | publish |
| `esp32/sensors/resp`, `esp32/sensors/status` | subscribe |
| `esp32/fan/cmd` | publish (`set_speed`, `set_power`, `get_status`; never retained) |
| `esp32/fan/resp`, `esp32/fan/status` | subscribe |
| `esp32/humidifier/cmd` | publish (`set_power`, `set_mode`, `set_mist_level`, `set_target_humidity`, `get_status`; never retained) |
| `esp32/humidifier/resp`, `esp32/humidifier/status` | subscribe |
| `growcam/status` | subscribe (the camera's heartbeat and `capture_event`; recorded for its card, not broadcast) |

Every received message is forwarded to the browser unchanged, plus `_topic` and `_ts`,
except fan, humidifier and camera messages. Those are recorded for their cards and not broadcast,
so they stay out of the pump log and the replay buffer; command results come back from
`POST /fan` and `POST /humidifier`.

Pump names: `calmag`, `micro`, `gro`, `bloom`, `phup`, `phdown`. Sensor names: `ph`, `ec`,
`water_temp`, `air`. These come from the firmware; keep `SYSTEMS` in `config.py` aligned.

## Dosing

1. The form sends gallons, stage, strength and optional per-nutrient delays.
2. `/preview` returns the doses; `/dose` validates, builds the batch, publishes, logs.
3. The ESP32 runs the batch step by step, emitting `batch_item_event` and `batch_event`
   on `esp32/pump/resp`, which reach the browser over SSE.

Math: Cal-Mag is `gallons × CALMAG_ML_PER_GAL` (flat, **not** scaled by strength). Micro,
Gro and Bloom are `gallons × STAGE_RECIPES[stage][nutrient] × strength`. Recipes are GH
Flora ml/gal at full strength; the default strength is 0.33.

## Nutrient levels

The top of the Pumps tab shows a bottle graphic, a number and a percentage per pump, with
a LOW badge at or below `NUTRIENT_LOW_FRACTION` (20%). A level is the last value the
operator set, minus the volume dispensed since. Setting a level restarts the count, so a
new bottle is "Set / refill" then "New bottle (full)". Sizes and levels display in ml or
oz (a browser preference) and are stored in ml. Until a size is set a bottle is
`NUTRIENT_DEFAULT_CAPACITY_ML` (16 oz).

- Each bottle's fill color is picked from a fixed palette (`COLORS` in `nutrients.py`) in
  the Set / refill form and stored server-side so every device agrees. Red is not offered
  because a low bottle always draws red. Blue is the default.
- Usage is counted in `_on_message` from `pump_event` `completed` messages on
  `esp32/pump/resp`, using `reported_ml` when present, otherwise `estimated_ml`. It does
  not use `dosing_events`, so doses from Mycodo or manual commands count too, and a
  batch that is aborted counts only what ran.
- Tables `nutrient_containers` and `nutrient_usage` are in the shared `grow_history.db`
  and written only by grow-ui. They are created on first use, and `nutrients.py` adds the
  `color` column itself to a table made before it existed, so no manual `ALTER TABLE`.
- The level is an estimate from timer-based volumes, not a measurement. Correct it by
  hand when it drifts.

## Grow records

`grow_records.py` owns seven tables in the shared `grow_history.db`: `tents`, `grows`,
`plant_batches`, `placements`, `events`, `light_schedule` and `equipment`. They are written only by
grow-ui, created on first use (nothing to migrate or copy on the Mycodo side), and foreign keys are
enforced. Existing tables are untouched. Only the two tents (`big`, kind `both`; `small`, kind
`veg`) and the big tent's light times (18:00 to 10:00) are seeded: no grow, batch or equipment.

- One grow is active at a time. A batch (one strain, a plant count) is placed in a tent when it is
  added, and moves only through **Transfer**, which closes the old placement, opens the new one and
  logs a `transfer` event together or not at all. Plant count is edited in place.
- **Flip** logs a `flip` event and starts a new `light_schedule` row together. The page then reminds the
  operator to update the camera's own copy of the light times. Transfers and flips cannot be deleted.
- Stage is derived, never stored: `veg` until the grow's first `flip` event, `flower` from it. Which
  tent a batch was in, and which grow a time belongs to, come from `placements`.
- The Log event form is built from `event_forms()`, the server's list of event types and their
  fields, so the server validates exactly what the page offers. A new event type needs an entry in
  `EVENT_FIELDS` and a label, and no schema change. Times default to now and may be backdated, tent
  defaults to `big`.
- Times are epoch seconds in UTC. The page converts the browser's local time before sending.
- Nothing here publishes to MQTT. The records routes cannot move a pump.

## Grow camera

`devices.py` keeps the camera's state from `growcam/status`, like the other devices. The camera card
shows the last photo and its result, the next scheduled photo, files waiting to sync, free disk, clock
and power state, and the timer. Status rules, with thresholds in `config.py`:

- **down:** the camera reported `offline`, or no heartbeat for 10 minutes. It is amber after 3 minutes.
- **warn:** the last photo failed, a scheduled photo is more than 15 minutes late (only while the
  camera's timer is enabled), free disk is under 2 GB, the clock is not synced, the Pi is throttled,
  or two photos in a row were dark.

The **live view** shows video from the camera Pi's `live.py` server (`CAMERA_LIVE_URL`,
default `http://growcam.local:8000`), not over MQTT. The camera Pi refuses to start it close to a
photo and ends it before one; do not add rules on this side that could disagree. It stops as soon
as it is no longer on screen.

The camera connects with the shared `mqttclient` login. Access rules for a separate, restricted
`growcam` login are prepared in `deploy/mosquitto/` but not applied. `docs/mqtt_clients.md` lists every client.

## Authentication

`UI_USER` / `UI_PASS` from `.env`. Login issues a random token kept in an in-memory set
and sent as an HTTP-only cookie (`grow_session`, 30 days). Restarting the app logs
everyone out. The cookie is not marked `secure` because the panel is served over plain
HTTP on the LAN and Tailscale.

## History database

`/opt/Mycodo/mycodo/databases/grow_history.db`, shared with Mycodo.

- `dosing_events` — written by grow-ui (and, later, Mycodo)
- `sensor_readings` — written **only by Mycodo**; grow-ui just displays it

Both codebases define the schema independently, so a new column must be added in both,
plus a manual `ALTER TABLE` on the Pi (existing databases are not migrated). Logging
never raises: a failed write is silent.

## Configuration (`.env`)

| Variable | Default | Purpose |
|---|---|---|
| `MQTT_HOST` / `MQTT_PORT` | `10.0.0.232` / `1883` | Broker |
| `MQTT_USER` / `MQTT_PASS` | — | Broker credentials |
| `UI_USER` / `UI_PASS` | `admin` / — | Web UI login |
| `MYCODO_DASHBOARD_PATH` | `/dashboard/<Grow dashboard ID>` | Page the header's Mycodo link opens, over https on the same host as grow-ui. The ID changes if the dashboard is deleted and remade |
| `CALMAG_ML_PER_GAL` | `3.8` | Cal-Mag rate |
| `DEFAULT_STRENGTH` | `0.33` | Default strength factor |
| `DELAY_CALMAG_SEC` | `600` | Mixing delay after Cal-Mag |
| `DELAY_MICRO_SEC` | `150` | After Micro |
| `DELAY_GRO_SEC` | `90` | After Gro |
| `DELAY_BLOOM_SEC` | `90` | After Bloom |
| `NUTRIENT_DEFAULT_CAPACITY_ML` / `NUTRIENT_LOW_FRACTION` | `473.18` / `0.20` | Bottle size until set (16 oz), and the fraction at or below which a container shows LOW |
| `FAN_MAX_SPEED` | `80` | Highest fan speed (%) the Climate tab will send (1-100) |
| `DEVICE_HEARTBEAT_WARN_SEC` / `_DOWN_SEC` | `45` / `90` | Devices tab: heartbeat age that flags a controller amber / red. Also applied to fan and humidifier readings, which arrive at least every 30 s |
| `DEVICE_READING_WARN_SEC` / `_DOWN_SEC` | `90` / `180` | Devices tab: sensor reading age that flags amber / red |
| `CAMERA_HEARTBEAT_WARN_SEC` / `_DOWN_SEC` | `180` / `600` | Camera heartbeat age that flags amber / red |
| `CAMERA_CAPTURE_LATE_SEC` | `900` | How late a scheduled photo can be before the camera is amber |
| `CAMERA_MIN_FREE_MB` | `2048` | Camera free disk below which it is amber |
| `CAMERA_DARK_STREAK_WARN` | `2` | Dark photos in a row that flag amber |

Topic names can also be overridden (`MQTT_CMD_TOPIC`, `SENSOR_STATUS_TOPIC`,
`FAN_CMD_TOPIC`, `HUMIDIFIER_CMD_TOPIC`, `CAMERA_STATUS_TOPIC`, ...), but the defaults match the firmware.

## Tests

```bash
python -m unittest discover -s tests -t .
```

They use a temporary database and the Flask test client, and need the packages in
`requirements.txt`. No test connects to a broker.

## Deployment

Systemd service `grow-ui` on the Pi, working directory `/home/pi/code/grow-ui`, venv
`.venv`, port 5001.

```bash
cd /home/pi/code/grow-ui && git pull && sudo systemctl restart grow-ui
```

## Gotchas

1. **Dose order is fixed: Cal-Mag, Micro, Gro, Bloom.** GH labels require FloraMicro to
   go into fresh water first, and concentrates must never be mixed together.
2. **Delays come from the request.** `build_batch()` uses the submitted delays and falls
   back to the `.env` defaults; do not hardcode them. Timing belongs to the ESP32 — a batch
   can span 20+ minutes and must survive an app restart, so never sequence steps from here.
3. **Logged doses are the requested amounts.** `/dose` writes its rows when the batch is
   published, before anything runs. An aborted or failed batch still appears as dosed.
   Completion on the firmware is estimated from `ml / mlPerSec`, never measured.
4. **One motor runs at a time** (the 12 V supply cannot run two). Do not design anything
   that assumes parallel dosing.
5. **Manual commands** use `queue_if_busy` for single pumps so they are not rejected during
   a batch. Multi-pump motor commands go out as a `batch` with `stop_on_error: false`.
6. **pH Up / pH Down** doses over 20 ml prompt for confirmation. The threshold is hardcoded
   in `sendCommand()` in `index.html`. pH is manual here; it is a feedback loop, not part
   of the nutrient batch.
7. **SSE buffer:** the last 100 events are replayed to new connections so a refresh
   mid-batch keeps context. The buffer is in memory only and is lost on restart.
   `controller_status` heartbeats are deliberately not buffered: the pump and sensor
   controllers each send one every 30 s and would push batch events out within half an
   hour. Fan and humidifier messages are not broadcast at all (see MQTT above).
8. **paho-mqtt 2.x:** callbacks use the v2 signatures. v1-style callbacks fail silently.
9. **Multiple systems:** `SYSTEMS` in `config.py` maps nutrient roles to pump IDs. The
   selector appears only when more than one system is defined.
10. **Secrets stay out of git.** `.env` holds broker and UI credentials.
11. **Fan card:** "Off" means commanded off (`power` false or speed 0); 0% duty stops this
    fan (measured). `rpm` is `-1` when there is no tach signal and is never shown. RPM is
    shown with a "≈" because the tach's pulses per revolution (4) are inferred, not
    measured. `stalled` and `no_signal` make the card amber; `idle` is normal. Speed, duty
    and tach are blanked while the controller reports `offline`. A retained message never
    counts as proof the device is alive.
12. **Fan control** (Climate tab, `POST /fan`, `fan.py`):
    - Speed is capped at `FAN_MAX_SPEED` (default 80, the project's working ceiling) in the
      route, not by the firmware, which accepts 100. Whole numbers only.
    - "Run at N%" sends `set_speed` then `set_power` true, one at a time, each waiting for
      its `fan_response` (matched by `request_id`, 5 s). "Stop" sends `set_power` false.
      Commands are never retained.
    - No reply to a command triggers a `get_status`, so the UI can say what the fan is
      actually doing instead of guessing. Requests are serialized and spaced at least 2 s
      apart, since a speed change takes about 5 s to settle.
    - The slider starts at what the fan is set to: its speed while running, Off (0) while
      stopped or before the fan has reported. It follows the fan until touched. "Run" is
      disabled at 0.
    - The controls are disabled while the controller is Down, Unknown or the broker is
      unreachable, but stay enabled on a tach warning so a stalled fan can be stopped.
    - After 2 minutes without the broker the firmware caps a running fan at speed 50 and
      lifts the cap on reconnect. The card's "Applied duty" row shows it: duty far below
      what the speed implies. It is not a fault.
    - A manual command is final. Mycodo can also publish to `esp32/fan/cmd` and nothing
      coordinates the two, so run at most one automatic controller.
    - `set_config` is for tuning and is deliberately not exposed.
13. **Humidifier** (Climate tab, `POST /humidifier`, `humidifier.py`; contract in the
    humidifier repo's `docs/humidifier_mqtt_contract.md`):
    - Only a click on "Turn on" sends `set_power` true. Nothing switches it on by itself,
      including after `link_shutoff`, and a command is never sent twice. No reply (5 s)
      triggers one `get_status`.
    - Mode, level and target are disabled while it is off; the firmware refuses them with
      `power_off` anyway. Setting a level switches to Manual. In Manual the target button
      reads "Switch to Auto at N%" and sends the target with `mode: auto`.
    - What the reply or reading reports is shown, not what was asked. Sliders follow the
      device until touched. Humidity moves by a few percent, so readings come every few
      seconds; none are logged to history.
    - Once the controller is offline or silent for 90 s its values are blanked and the
      controls disabled, since it may have switched itself off.
    - Warnings: water empty, tank removed, a non-zero error code, `mcu_link` not `ok`, and
      `link_shutoff`. Plain off is not a warning.
    - Tested on the appliance (firmware 0.1.1): power, manual levels 1 and 9, readings, the
      front power button, tank removal. **Not tested:** Auto and Sleep, target humidity,
      running dry, and the switch-off after losing the broker. The UI labels or words these
      as untested; update it when they are proven.
    - Display, night light and stop-at-target are not exposed.
