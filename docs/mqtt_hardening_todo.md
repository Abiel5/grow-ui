# MQTT hardening: to do

Goal: move the broker from one shared login with full access to one login per client, each limited
to the topics it needs. The client list and topics are in `mqtt_clients.md`. The broker rules are in
`deploy/mosquitto/acl`, and applying them is described in `deploy/mosquitto/README.md`.

Today every ESP32, grow-ui, Mycodo and the grow camera use the login `mqttclient`, which can read and write
every topic. The broker has no ACL file. A restricted `growcam` login is written in `deploy/mosquitto/acl` but
deliberately not applied yet.

## Ground rules

- [ ] Change the broker only when no dosing batch is running.
- [ ] Back up `/etc/mosquitto` before each change (step 1 of the README).
- [ ] Move **one client at a time** and check it before the next. A wrong rule fails quietly: the client
      connects, but its publishes are dropped.
- [ ] Keep `mqttclient` with full access in the ACL until every client has moved. Remove it last.
- [ ] Never test a denied publish on an `esp32/` topic. Use `acltest/` or similar.
- [ ] Passwords go only in `.env`, `secrets.h`, Mycodo settings or `mqtt.toml`. Never in git, docs or chat.

## Phase 0: check where things stand

- [ ] On the Pi, confirm `allow_anonymous false` is in effect (a connect with no login is refused).
- [ ] Confirm the broker listens only where intended (`ss -ltnp | grep 1883`), and that port 1883 is not
      forwarded on the router.
- [ ] Decide whether Tailscale access to 1883 is wanted. If not, bind the listener to the LAN address only.
- [ ] Confirm `persistence true` so retained `online` / `controller_status` messages survive a broker restart.
- [ ] Confirm the password file is hashed (lines start with `user:$7$`). If any line is plain text, re-add that
      user with `mosquitto_passwd`.
- [ ] Turn on denial logging for the rollout: `log_type subscribe`, `log_type unsubscribe` and
      `log_type warning` in `conf.d/local.conf`. Turn the extra types off afterwards.

## Phase 1: turn the ACL on (rules already written)

This is the first change to the live broker, because once `acl_file` is set it applies to every login.
The camera is the first client to move, since its rules already exist.

- [ ] Follow `deploy/mosquitto/README.md` to create the `growcam` login and enable `acl_file`.
- [ ] Put the new login in `~/grow-cam-data/mqtt.toml` on the camera Pi (replacing `mqttclient`).
- [ ] Check the Devices tab in grow-ui still shows all four heartbeats, and Mycodo still receives readings.
- [ ] Check the camera: `growcam/test` is delivered, `acltest/x` is not, and the camera card in grow-ui
      still goes Up once its status service runs.
- [ ] Update the camera row in `mqtt_clients.md` and the camera line in the workspace notes.

## Phase 2: one login per client

Names below are suggestions. Each needs a `mosquitto_passwd` entry, a new password, and a block in `acl`.
Add the ACL block **before** switching the client over.

| Login | Publishes | Subscribes |
|---|---|---|
| `humidifier-esp` | `esp32/humidifier/resp`, `esp32/humidifier/status` | `esp32/humidifier/cmd`, `esp32/sensors/status` |
| `pump-esp` | `esp32/pump/resp`, `esp32/pump/status` | `esp32/pump/cmd` |
| `sensor-esp` | `esp32/sensors/resp`, `esp32/sensors/status` | `esp32/sensors/cmd` |
| `fan-esp` | `esp32/fan/resp`, `esp32/fan/status` | `esp32/fan/cmd` |
| `mycodo` | `esp32/pump/cmd`, `esp32/sensors/cmd` | `esp32/pump/{resp,status}`, `esp32/sensors/{resp,status}` |
| `growui` | `esp32/{pump,sensors,fan,humidifier}/cmd` | `esp32/{pump,sensors,fan,humidifier}/{resp,status}`, `growcam/status` |
| `growcam` | `growcam/status` | nothing |
| `admin` (for `mosquitto_sub` debugging, from your own machine) | nothing | `esp32/#`, `growcam/#`, `$SYS/#` |

In Mosquitto's ACL file, "publishes" is `topic write ...` and "subscribes" is `topic read ...`. The ESP32
last-will message is published on the `status` topic, so that write permission must be there.

Suggested order, safest last. The grow camera is not listed because it moves in Phase 1.

- [ ] **Humidifier first.** It is the least trusted device and still in testing. Add the `humidifier-esp` block,
      create the login, change `secrets.h`, flash over OTA, check `esp32/humidifier/status` still arrives.
- [ ] **Fan.** Same steps. It is on the bench, so this is low risk.
- [ ] **Sensor controller.** Same steps. Check `sensor_reading` still arrives every 60 s and a `read_all` still works.
- [ ] **Pump controller.** Do this when no batch is running. After the flash, check the heartbeat, a `scan`, and a
      harmless short `raw` command. Do not run a real dosing batch as the first test.
- [ ] **Mycodo.** Set the new login on the pump output, the sensor reader and the pump event logger (three places in
      Mycodo's settings). Restart Mycodo. Check the sensor dashboard and `grow_history.db` get new rows.
- [ ] **grow-ui.** Change `MQTT_USER` / `MQTT_PASS` in `.env` and restart the `grow-ui` service. Check the live
      sensor card, the Devices tab, and the camera card if deployed.
- [ ] Add the `admin` login for your own `mosquitto_sub` use.

## Phase 3: close the shared login

- [ ] Watch the broker log for a few days for anything still using `mqttclient`.
- [ ] Remove the `mqttclient` block from `acl` and delete the user from the password file.
- [ ] Restart the broker, then confirm every client reconnects.
- [ ] Update `mqtt_clients.md` (broker user column and the note about the shared login) and the table in
      `deploy/mosquitto/acl`.
- [ ] Update the workspace-level notes that say the broker has no ACL.

## Phase 4: further hardening, optional

- [ ] Give each ESP32 a fixed client ID tied to its login, and use the `%c` / `%u` ACL patterns so a login can only
      use its own topics.
- [ ] Set `max_connections` and `message_size_limit` on the listener.
- [ ] TLS on the listener. This needs a certificate on each ESP32, so only do it if the network stops being trusted
      (guests on the Wi-Fi, or 1883 reachable from outside).
- [ ] Rotate passwords on a schedule or after any device is lost or sold. With per-client logins, only that one device
      has to be re-flashed.
- [ ] Check retained messages once: `mosquitto_sub -R` skips them, so list them without `-R` and clear any stale ones
      from topics no longer used.

## Troubleshooting

- A client connects but nothing arrives: a subscribe was denied. The broker log shows a granted QoS of 128.
- A client publishes but nobody sees it: the publish was dropped by the ACL. With MQTT 3.1.1 there is no error back
  to the client, so check the ACL first.
- Everything stopped after enabling `acl_file`: a user with no entry can do nothing. Check the rule for the shared
  login is still there, or roll back (README, "Roll back").
- A pump looks stuck mid-batch after a cutover: `pump-esp` is likely missing write access to `esp32/pump/resp`.

## Done when

- [ ] No client uses `mqttclient`, and the user no longer exists. That includes the grow camera, whose
      `~/grow-cam-data/mqtt.toml` must hold the `growcam` login (check it is still mode 600).
- [ ] The camera login can write only under `growcam/` and cannot read anything.
- [ ] Only `growui` and `mycodo` can publish to any `*/cmd` topic.
- [ ] Each ESP32 can only publish to its own `resp` and `status` topics.
- [ ] `mqtt_clients.md` matches what is on the broker.
