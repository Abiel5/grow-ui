# MQTT hardening: to do

Goal: move the broker from one shared login with full access to one login per client, each limited
to the topics it needs. The client list is in `mqtt_clients.md`, the rules are in
`deploy/mosquitto/acl`, and applying them is described in `deploy/mosquitto/README.md`.

## Ground rules

- [ ] Change the broker only when no dosing batch is running.
- [ ] Back up `/etc/mosquitto` before each change (step 1 of the README).
- [ ] Move **one client at a time** and verify it before the next. A wrong rule fails quietly: the
      client connects, but messages go missing.
- [x] Keep `mqttclient` with full access until every client has moved. Remove it last.
- [ ] Never test a denied publish on an `esp32/` topic. Use `acltest/` or similar.
- [ ] One random password per login, from a password manager. They go only in `.env`, `secrets.h`,
      Mycodo settings or `mqtt.toml`. Never in git, docs or chat.

## Phase 0: where things stand (checked 2026-12-16)

- [x] A connection with no login is refused.
- [x] The password file is hashed. Its only user is `mqttclient`.
- [x] `persistence true`. Retained messages exist only on the four `esp32/*/status` topics and
      `growcam/status`. No command is retained.
- [x] Logging is already `log_type all`, so refused publishes and every delivery are recorded.
- [x] A week of broker logs shows each client publishing and receiving only what the rules allow.
- [x] Mosquitto is 2.0.11-1.2+deb12u2, the newest Debian bookworm package. Debian's security
      tracker still lists CVE-2026-130491 and CVE-2026-126763 as open for it.
- [x] Port 1883 is not forwarded on the router (confirmed 2026-12-16).
- [x] Tailscale access to 1883 is left open (decided 2026-12-16): the tunnel is encrypted, each login
      is limited to its topics, only the owner's devices are on the tailnet, and nothing is shared
      to the internet. Closing it by listener would need two listeners, the LAN address and
      `127.0.0.1` (some of Mycodo's connections use `localhost`), and a LAN-address listener can
      fail to bind at boot because the broker starts before the network is guaranteed up.

## Phase 1: turn the rules on

- [x] Applied 2026-12-16 with a reload. Backup: `/etc/mosquitto.bak-20261216`.
- [x] All nine connections stayed up, heartbeats were delivered to grow-ui and Mycodo, readings were
      still recorded and the log showed no `Denied PUBLISH`.

Enforcement was proven with the camera's login: a publish to `acltest/x` was refused and logged.

## Phase 2: move one client at a time

For each: add the login, put it in the client, then confirm in the broker log that everything the
client publishes is accepted and everything it subscribes to is delivered (`Sending PUBLISH to`).

Before any firmware flash, check the project has no unreleased changes that would ship with it. All
four controllers keep wireless updates running when the broker refuses their login, so a mistyped
password can be flashed again.

- [x] **Grow camera** (`growcam`), moved 2026-12-16. Heartbeats are accepted and delivered to
      grow-ui. Still to check: the next capture event.
- [x] **Fan** (`fan-esp`), moved 2026-12-16 over OTA. Heartbeats, a speed command and its reply all
      passed, with nothing refused.
- [x] **Humidifier** (`humidifier-esp`), moved 2026-12-16 over OTA. Mycodo's control was left active
      and switched it on 90 s after the reboot. Checked: its readings are accepted, the tent readings
      are delivered to it, and Mycodo's commands and its replies passed, with nothing refused.
      The cut-offs themselves are still untested on the unit.
- [x] **Sensor controller** (`sensor-esp`), moved 2026-12-16 over OTA. Readings reach grow-ui, Mycodo
      and the humidifier, and Mycodo keeps storing them. `read_all` is answered with a reading on
      `esp32/sensors/status`. A single-sensor read is answered on `esp32/sensors/resp`, and it passed.
- [x] **Pump controller** (`pump-esp`), moved 2026-12-16 over OTA while idle. The heartbeat reaches
      grow-ui and Mycodo's event logger, and an Info query on one pump was answered and delivered
      to both, with nothing refused. No real dosing batch has been run under the new login yet.
- [x] **Mycodo** (`mycodo`), moved 2026-12-16 in all six places. Mycodo's saved settings do not
      update until each item's own Save is clicked: a running input must be deactivated first, and
      each action in a function has its own small Save, separate from the function's. The pump event
      logger takes its login from the pump output, so restart that input after changing the output.
      Mycodo shows these passwords in plain text. Checked: readings are stored, the water input and
      pump event logger receive their messages, and the on and manual commands reached the humidifier.
      The off command has not fired under the new login yet.
- [x] **grow-ui** (`growui`), moved 2026-12-16 (`.env` on the Pi, service restarted). Every status
      topic is delivered to it. Commands and replies passed for the fan, sensors and pump. Its
      humidifier command was not exercised (the rule matches the proven ones). The `.env` on the PC
      still holds `mqttclient` and needs the new login before it is run locally again.
- [x] **Watching by hand** (`admin`), created and tested 2026-12-16. To keep the password off the
      command line, put it in `~/.config/mosquitto_sub`.

## Phase 3: close the shared login

- [x] The broker log showed nothing but check scripts using `mqttclient`.
- [x] Removed 2026-12-16 (the `acl` block and the user, with a reload and a backup at
      `/etc/mosquitto.bak-20261216-b`). Every client stayed connected, and the log showed no refusals.
- [x] Updated `mqtt_clients.md`, the README and the workspace notes.

## Later, optional

- [ ] Set `max_connections` and `message_size_limit` on the listener.
- [ ] TLS. Without it, anyone able to capture traffic on the network can read the passwords,
      whatever the rules say. It needs a certificate and code changes on each ESP32.
- [ ] Apply a Mosquitto update when Debian releases one.
- [ ] After a device is lost or sold, change its password.

## If something goes wrong

- A client connects but receives nothing: a read rule is missing. The subscription is still
  accepted and nothing is logged, so compare the rules with the client's topics.
- A client publishes but nobody sees it: look for `Denied PUBLISH` in the broker log.
- A pump seems stuck mid-batch after its move: check `pump-esp` can write `esp32/pump/resp`.

## Done when

- [x] No client uses `mqttclient`, and the user no longer exists.
- [ ] Only `growui` can command the pumps and fan, and only `growui` and `mycodo` can command the
      sensors and humidifier.
- [ ] Each ESP32 can publish only to its own `resp` and `status` topics.
- [ ] `mqtt_clients.md` matches what is on the broker.
