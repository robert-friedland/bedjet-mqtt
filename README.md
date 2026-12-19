# bedjet-mqtt

Bridges a BedJet V3 over Bluetooth Low Energy to MQTT for Home Assistant.

## Setup

### Prerequisites

```bash
pip3 install bleak==1.1.1 asyncio-mqtt==0.12.1 paho-mqtt==1.6.1
```

### Configuration

Copy `sample_config.py` to `config.py` and fill in your MQTT broker details and BedJet MAC address(es).

### BLE recovery

Set `MAC_ADDRESSES` to the devices the bridge should manage. Earlier
versions ignored this list, so check it before upgrading. With an empty
list or only blank entries, the bridge scans for `BEDJET_V3` until at
least one device is found. Explicit addresses let it report each device
offline even if it is absent at startup.

Each address has a single connection loop. After a drop or failed setup
the bridge waits 3, 6, 12, 24, 48, then 60 seconds between attempts,
rescanning for the address and creating a fresh client each time. It
continues at 60 seconds until a subscription succeeds and a valid state
arrives. If no first state arrives within 60 seconds, it retries. Scans,
connections and cleanup take additional time. The bridge no longer runs
`reset_bluetooth.sh` or requires sudo for recovery.

While MQTT is connected, the heartbeat continues during BLE outages.
The bridge publishes fresh state before marking a device online. It
ignores retained commands and commands received before this session
was ready. Recovery never sends or retries a device command.

### Offline tests

Run `python3 -B -m unittest -v` from the project directory with the
dependencies above. The tests simulate BLE and MQTT, including startup,
duplicate disconnects, prolonged absence, delayed publishes and shutdown.
They do not load the local configuration or connect to a device or broker.

### Systemd service

```bash
sudo cp bedjet.service /etc/systemd/system/  # or create manually
sudo systemctl daemon-reload
sudo systemctl enable bedjet
sudo systemctl start bedjet
```

### MQTT Heartbeat

The service publishes to `bedjet/heartbeat` every 30 seconds with:

```json
{"ts": "2026-04-05T15:30:00+00:00", "bedjets_connected": 1}
```

Home Assistant sensor config:

```yaml
sensor:
    - name: "BedJet Pi Heartbeat"
      state_topic: "bedjet/heartbeat"
      value_template: "{{ value_json.ts }}"
      device_class: timestamp

    - name: "BedJet Pi BLE Connections"
      state_topic: "bedjet/heartbeat"
      value_template: "{{ value_json.bedjets_connected }}"
```

### Auto-update (optional)

`update.sh` can automatically pull the latest code from main and restart the service. Set it up with cron:

1. Allow passwordless sudo for service restart:

```bash
sudo bash -c 'echo "pi ALL=(ALL) NOPASSWD: /usr/bin/systemctl restart bedjet" > /etc/sudoers.d/bedjet-update'
sudo chmod 440 /etc/sudoers.d/bedjet-update
```

2. Ensure git can pull without a password prompt (SSH key with no passphrase).

3. Add a cron job (checks every 15 minutes):

```bash
crontab -e
# Add:
*/15 * * * * /home/pi/bedjet-mqtt/update.sh >> /var/log/bedjet-update.log 2>&1
```

## Diagnostics

Run `diagnose.py` on the Pi to independently test MQTT and BLE connectivity:

```bash
sudo systemctl stop bedjet
python3 diagnose.py
sudo systemctl restart bedjet
```
