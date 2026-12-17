# MQTT clients

Every program that connects to the Mosquitto broker on the hydroponics Pi, what it publishes and
subscribes to, and where its login is kept. Keep this file in step with the code and with
`deploy/mosquitto/acl`.

Topic names and message shapes are defined in each firmware's contract document and in
`esp32-pump-controller/docs/mqtt_conventions.md`. The camera's messages are in
`grow-cam/docs/mqtt_contract.md`.

"Login" below is each client's own login. The old shared login, `mqttclient`, was removed on 2026-12-16.
The `.env` on the PC still holds its details, so grow-ui cannot connect from there until it is given
the `growui` login.

| Client (client ID) | Runs on | Login | Publishes | Subscribes | Heartbeat |
|---|---|---|---|---|---|
| grow-ui (`grow-ui`) | hydroponics Pi | `growui` | `esp32/pump/cmd`, `esp32/sensors/cmd`, `esp32/fan/cmd`, `esp32/humidifier/cmd` | `esp32/pump/{resp,status}`, `esp32/sensors/{resp,status}`, `esp32/fan/{resp,status}`, `esp32/humidifier/{resp,status}`, `growcam/status` | none |
| Mycodo: pump output (`mycodo_ezo_pmp_<random>`, connects only to send) | hydroponics Pi | `mycodo` | `esp32/pump/cmd`, only when used by hand | nothing | none |
| Mycodo: pump event logger (`pump_evt_<id>`) | hydroponics Pi | `mycodo` | nothing | `esp32/pump/resp`, `esp32/pump/status` | none |
| Mycodo: sensor reader (`sensor_mqtt_<id>`) | hydroponics Pi | `mycodo` | `esp32/sensors/cmd` | `esp32/sensors/status` | none |
| Mycodo: humidifier control actions (`mycodo-hum-on`, `mycodo-hum-manual`, `mycodo-hum-off`, connect only to send) | hydroponics Pi | `mycodo` | `esp32/humidifier/cmd` | nothing | none |
| Mycodo: "Humidifier water" input (`mycodo-hum-water`) | hydroponics Pi | `mycodo` | nothing | `esp32/humidifier/status` | none |
| Pump controller (`esp32-pump-01`) | Feather ESP32 v2 | `pump-esp` | `esp32/pump/resp`, `esp32/pump/status` | `esp32/pump/cmd` | `esp32/pump/status` |
| Sensor controller (`esp32-sensor-01`) | Feather ESP32 v2 | `sensor-esp` | `esp32/sensors/resp`, `esp32/sensors/status` | `esp32/sensors/cmd` | `esp32/sensors/status` |
| Fan controller (`esp32-fan-01`) | ESP32 DevKit | `fan-esp` | `esp32/fan/resp`, `esp32/fan/status` | `esp32/fan/cmd` | `esp32/fan/status` |
| Humidifier module (`esp32-humidifier-01`) | ESP32-SOLO-1C in the humidifier | `humidifier-esp` | `esp32/humidifier/resp`, `esp32/humidifier/status` | `esp32/humidifier/cmd`, `esp32/sensors/status` (tent humidity) | `esp32/humidifier/status` |
| Grow camera (`growcam`, and `growcam-event-<time>` after each photo) | camera Pi | `growcam` | `growcam/status` | nothing | `growcam/status` |
| Watching traffic by hand (`mosquitto_sub`) | any machine | `admin` | nothing | `esp32/#`, `growcam/#`, `$SYS/#` | none |

## Where each login is kept

| Client | Place |
|---|---|
| grow-ui | `MQTT_USER` and `MQTT_PASS` in `.env` next to the app, not in git |
| Mycodo | Six places in Mycodo's settings: the pump output (the event logger takes its login from it), the sensor reader input, the "Humidifier water" input, and each of the three MQTT Publish actions of "Humidifier control" |
| ESP32 controllers | `include/secrets.h` in each firmware project, not in git |
| Grow camera | `~/grow-cam-data/mqtt.toml` on the camera Pi (mode 600), written by `pi/set_login.py` |

## Notes

- The broker refuses connections with no login, and its access rules are on: each login can use only
  the topics in the table above, for example `growcam` can only publish to `growcam/status`.
- The broker listens on all of the Pi's network interfaces, including Tailscale (left open on
  purpose; the Tailscale tunnel is encrypted), without TLS of its own.
- Commands are published without the retain flag, so a client that reconnects is not sent an old
  command. Only the `status` topics hold retained messages.
- Mycodo's topics are set per input, output and action. If they are changed in Mycodo, this file
  is out of date.
- Passwords never appear in this file or anywhere in git.
