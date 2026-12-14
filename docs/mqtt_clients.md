# MQTT clients

Every program that connects to the Mosquitto broker on the hydroponics Pi, what it may publish and
subscribe to, and where its login is kept. Keep this table in step with the code and with
`deploy/mosquitto/acl`.

Topic names and message shapes are defined in each firmware's contract document and in
`esp32-pump-controller/docs/mqtt_conventions.md`. The camera's messages are in
`grow-cam/docs/mqtt_contract.md`.

| Client | Runs on | Broker user | Publishes | Subscribes | Heartbeat | Login is kept in |
|---|---|---|---|---|---|---|
| grow-ui (`grow-ui`) | hydroponics Pi, `/home/pi/code/grow-ui` | `mqttclient` | `esp32/pump/cmd`, `esp32/sensors/cmd`, `esp32/fan/cmd`, `esp32/humidifier/cmd` | `esp32/pump/{resp,status}`, `esp32/sensors/{resp,status}`, `esp32/fan/{resp,status}`, `esp32/humidifier/{resp,status}`, `growcam/status` | none | `.env` next to the app (`MQTT_USER`, `MQTT_PASS`), not in git |
| Mycodo: pump output (`mycodo_ezo_pmp_<random>`) | hydroponics Pi, `/opt/Mycodo` | `mqttclient` | `esp32/pump/cmd` | `esp32/pump/resp`, `esp32/pump/status` | none | the output's settings in Mycodo |
| Mycodo: sensor reader (`sensor_mqtt_<id>`) | hydroponics Pi | `mqttclient` | `esp32/sensors/cmd` | `esp32/sensors/status` | none | the input's settings in Mycodo |
| Mycodo: pump event logger | hydroponics Pi | `mqttclient` | nothing | `esp32/pump/resp`, `esp32/pump/status` | none | the input's settings in Mycodo |
| Pump controller (`esp32-pump-01`) | Feather ESP32 v2 | `mqttclient` | `esp32/pump/resp`, `esp32/pump/status` | `esp32/pump/cmd` | `esp32/pump/status` | `include/secrets.h` in the firmware project, not in git |
| Sensor controller (`esp32-sensor-01`) | Feather ESP32 v2 | `mqttclient` | `esp32/sensors/resp`, `esp32/sensors/status` | `esp32/sensors/cmd` | `esp32/sensors/status` | `include/secrets.h`, not in git |
| Fan controller (`esp32-fan-01`) | ESP32 DevKit | `mqttclient` | `esp32/fan/resp`, `esp32/fan/status` | `esp32/fan/cmd` | `esp32/fan/status` | `include/secrets.h`, not in git |
| Humidifier module (`esp32-humidifier-01`) | ESP32-SOLO-1C in the humidifier | `mqttclient` | `esp32/humidifier/resp`, `esp32/humidifier/status` | `esp32/humidifier/cmd`, `esp32/sensors/status` (tent humidity) | `esp32/humidifier/status` | `include/secrets.h`, not in git |
| Grow camera (`growcam`) | camera Pi | `mqttclient` | `growcam/status` | nothing | `growcam/status` | `~/grow-cam-data/mqtt.toml` on the camera Pi (mode 600), not in git |

## Notes

- Every ESP32 and both Pi-side programs share one login, `mqttclient`. The access rules give it full
  access, the same as before there were any rules. Separate logins per client (so that only grow-ui
  and Mycodo may publish pump commands) are a later step, not done here.
- The camera uses the shared login too. A separate `growcam` login that can only write under `growcam/`
  is prepared in `deploy/mosquitto/` but is not applied: the broker has no access-rules file.
- Mycodo's topics are set per input and output and default to the names above. If they are changed in
  Mycodo, this table is out of date.
- Passwords never appear in this file or anywhere in git.
