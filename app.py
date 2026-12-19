from asyncio_mqtt import Client, MqttError, Will
from bleak import BleakScanner
from bedjet import BedJet, already_connected, connected_bedjets, BLE_TIMEOUT, RETRY_MIN, RETRY_MAX
from datetime import datetime, timezone
import asyncio
import config
import json
import logging
import signal


async def supervise(*workers):
    """End the group when one worker exits, including on MQTT errors."""
    tasks = [asyncio.create_task(worker) for worker in workers]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def maintain_bedjets(bedjets, changed):
    devices = {}
    delay = RETRY_MIN
    # Discover by name at startup. Only recovery uses the learned address.
    while not devices:
        try:
            found = await asyncio.wait_for(BleakScanner.discover(), BLE_TIMEOUT)
            devices = {d.address.lower(): d for d in found
                       if d.name == 'BEDJET_V3' and not already_connected(d)}
        except Exception as error:
            logging.warning('BLE scan failed: %r', error)
        # A BedJet can stay connected to BlueZ across process restarts
        # and stop advertising. Merge by address to keep a single owner.
        devices.update(await connected_bedjets())
        if devices:
            bedjets.update({mac: BedJet(mac, changed) for mac in devices})
            changed.set()
            break
        logging.info('No BedJet found, scanning again in %ds', delay)
        await asyncio.sleep(delay)
        delay = min(RETRY_MAX, delay * 2)

    await supervise(*(bedjets[mac].maintain(device) for mac, device in devices.items()))


async def heartbeat(client, bedjets, interval=30):
    while True:
        payload = json.dumps({
            "ts": datetime.now(tz=timezone.utc).isoformat(),
            "bedjets_connected": sum(1 for b in bedjets.values() if b.is_connected)
        })
        await client.publish('bedjet/heartbeat', payload=payload.encode(), qos=1, retain=True)
        await asyncio.sleep(interval)


async def publish_states(client, bedjets, changed):
    # Serialize retained updates and coalesce changes while waiting for MQTT.
    previous = {}
    changed.set()
    while True:
        await changed.wait()
        changed.clear()
        for mac, bedjet in list(bedjets.items()):
            if mac not in previous:
                await bedjet.publish_config(client)
            session = bedjet.ready_since
            state = dict(bedjet.state) if bedjet.is_connected else {}
            # Publish availability last, after a fresh snapshot for each session.
            state['available'] = 'online' if bedjet.is_connected else 'offline'
            last_session, last_state = previous.get(mac, (None, {}))
            for attr, value in state.items():
                if session != bedjet.ready_since:
                    # A disconnect or recovery occurred while awaiting an ACK.
                    break
                if session == last_session and last_state.get(attr) == value:
                    continue
                if isinstance(value, datetime):
                    value = value.isoformat()
                topic = attr.replace('_', '-')
                await client.publish(f'{bedjet.mqtt_topic}/{topic}/state',
                                     payload=value, qos=1, retain=True)
            previous[mac] = session, state


async def commands(messages, bedjets):
    async for message in messages:
        _, mac, command, _ = message.topic.split('/')
        bedjet = bedjets.get(mac)
        # Paho timestamps incoming messages on the monotonic clock, before
        # asyncio-mqtt queues them. Drop anything from before this BLE session.
        if (message.retain or not bedjet or not bedjet.is_connected
                or message.timestamp < bedjet.ready_since):
            continue
        value = message.payload.decode()
        if command == 'hvac-mode':
            await bedjet.set_hvac_mode(value)
        elif command == 'target-temperature':
            await bedjet.set_temperature(value)
        elif command == 'fan-mode':
            await bedjet.set_fan_mode(value)


OFFLINE = json.dumps({"ts": None, "bedjets_connected": 0}).encode()


async def run(bedjets, changed):
    mqtt = config.MQTT
    async with Client(
        mqtt['host'],
        port=mqtt.get('port', 1883),
        username=mqtt['username'],
        password=mqtt['password'],
        will=Will('bedjet/heartbeat', payload=OFFLINE, qos=1, retain=True)
    ) as client:
        async with client.filtered_messages('bedjet/+/+/set') as messages:
            await client.subscribe('bedjet/+/+/set')
            try:
                await supervise(heartbeat(client, bedjets),
                                publish_states(client, bedjets, changed),
                                commands(messages, bedjets))
            except asyncio.CancelledError:
                for bedjet in bedjets.values():
                    await client.publish(f'{bedjet.mqtt_topic}/available/state',
                                         payload='offline', qos=1, retain=True)
                await client.publish('bedjet/heartbeat', payload=OFFLINE, qos=1, retain=True)
                raise


async def mqtt_loop(bedjets, changed):
    while True:
        try:
            # Keep cancellation of this loop independent of broker errors
            # raised by the MQTT context manager during shutdown.
            await supervise(run(bedjets, changed))
        except MqttError as error:
            logging.error('MQTT error %s, reconnecting in 3s', error)
        await asyncio.sleep(3)


async def main():
    changed = asyncio.Event()
    bedjets = {}
    await supervise(maintain_bedjets(bedjets, changed), mqtt_loop(bedjets, changed))


async def service():
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, asyncio.current_task().cancel)
    try:
        await main()
    except asyncio.CancelledError:
        pass


if __name__ == '__main__':
    asyncio.run(service())
