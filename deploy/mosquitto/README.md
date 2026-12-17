# Broker access rules

**Applied 2026-12-16.** Every client has its own login, and there is a read-only `admin` login for
watching traffic. The old shared `mqttclient` login was removed the same day. The "Apply" steps below are for a rebuild.

`acl` gives each client its own login, limited to the topics it uses. How the move was done is in
`docs/mqtt_hardening_todo.md`.
Applying the rules changes the live broker, so do it when no dosing batch is running.

## Apply

On the hydroponics Pi:

```bash
# 1. Back up the broker's configuration
sudo cp -a /etc/mosquitto /etc/mosquitto.bak-$(date +%Y%m%d)

# 2. Install the rules (from a checkout of this repo)
# Same owner and mode as /etc/mosquitto/passwd, so the broker can certainly read it
sudo install -o root -g root -m 644 deploy/mosquitto/acl /etc/mosquitto/acl

# 3. Point the broker at the rules: add this line to /etc/mosquitto/conf.d/local.conf
#    acl_file /etc/mosquitto/acl

# 4. Reload the broker's configuration
sudo systemctl reload mosquitto
```

If `reload` does not pick up the new `acl_file` line, restart instead: `sudo systemctl restart mosquitto`.
A restart drops every client for a few seconds. They reconnect by themselves. The humidifier
switches off if it is without the broker for 2 minutes.

## Add a login

One per client, as it moves. You choose the password and type it at the prompt.

```bash
sudo mosquitto_passwd /etc/mosquitto/passwd <login>
sudo systemctl reload mosquitto
```

Never add `-c`: it replaces the whole password file.

## Check

The broker log is `/var/log/mosquitto/mosquitto.log` and already records at every level.

- A refused publish shows as `Denied PUBLISH`.
- A message that reached a client shows as `Sending PUBLISH to <client id>`. A missing read rule
  leaves no error, only the absence of these lines, so look for them for every topic the client
  should receive.
- **Never test a denied publish on an `esp32/` topic.** Use `acltest/` or similar.

## Roll back

- **One client:** check its login and the matching block in `acl`. A wrong rule shows as
  `Denied PUBLISH` or as silence on a topic.
- **All the rules:** remove the `acl_file` line from `/etc/mosquitto/conf.d/local.conf`, then
  `sudo systemctl restart mosquitto`. The logins stay, and every one has full access.
- **The whole configuration**, only if the broker will not start:

```bash
sudo cp -a /etc/mosquitto.bak-<date>/. /etc/mosquitto/
sudo systemctl restart mosquitto
```

This also restores the old password file, so any login added since the backup stops working.
