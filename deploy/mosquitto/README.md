# Broker access rules

**Not applied.** The broker has no access-rules file, and the grow camera uses the shared
`mqttclient` login. This folder is a prepared option for later, if the camera is given its own login.

`acl` limits the camera's login (`growcam`) to `growcam/#` and keeps full access for the shared login
(`mqttclient`). Applying it changes the live broker, so do it when no dosing batch is running.

## Apply

On the hydroponics Pi:

```bash
# 1. Back up the broker's configuration
sudo cp -a /etc/mosquitto /etc/mosquitto.bak-$(date +%Y%m%d)

# 2. Install the rules (from a checkout of this repo)
# Same owner and mode as /etc/mosquitto/passwd, so the broker can certainly read it
sudo install -o root -g root -m 644 deploy/mosquitto/acl /etc/mosquitto/acl

# 3. Create the camera's login. You choose the password and type it at the prompt.
sudo mosquitto_passwd /etc/mosquitto/passwd growcam

# 4. Point the broker at the rules: add this line to /etc/mosquitto/conf.d/local.conf
#    acl_file /etc/mosquitto/acl

# 5. Reload the broker's configuration
sudo systemctl reload mosquitto
```

If `reload` does not pick up the new `acl_file` line, restart instead: `sudo systemctl restart mosquitto`.
A restart drops every client for a few seconds. They reconnect by themselves.

## Check

- The Devices tab in grow-ui shows the pump, sensor, fan and humidifier heartbeats again.
- Mycodo's inputs still receive readings.
- On the camera Pi, with the new login in `~/grow-cam-data/mqtt.toml`:
  a publish to `growcam/test` is delivered, and a publish to a harmless topic such as `acltest/x` is not.
- **Never test a denied publish on an `esp32/` topic.** Use `acltest/` or similar.

## Roll back

```bash
sudo cp -a /etc/mosquitto.bak-<date>/. /etc/mosquitto/
sudo systemctl restart mosquitto
```
