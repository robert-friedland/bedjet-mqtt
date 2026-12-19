"""Exercise the service without a config file, radio, broker or appliance."""
import asyncio
import json
import runpy
import signal
import sys
import time
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch

from asyncio_mqtt import MqttError
from bleak import BleakError
from paho.mqtt.client import MQTTMessage

import bedjet
from const import BEDJET_COMMAND_UUID, BEDJET_SUBSCRIPTION_UUID, BEDJET_SERVICE_UUID

MAC = 'aa:bb:cc:dd:ee:ff'
TOPIC = f'bedjet/{MAC}'
CONFIG = SimpleNamespace(MQTT=dict(host='unused', username=None, password=None),
                         MAC_ADDRESSES=['00:00:00:00:00:01'])
with patch.dict(sys.modules, config=CONFIG):
    import app

sleep = asyncio.sleep


def packet():
    data = bytearray(20)
    data[7:9] = [0x26, 0x2f]
    data[10] = 10
    data[13:15] = [0x14, 0x50]
    return data


def simulated_service(uuid):
    if uuid != BEDJET_SERVICE_UUID:
        return None
    chars = {
        BEDJET_SUBSCRIPTION_UUID: SimpleNamespace(properties=['notify']),
        BEDJET_COMMAND_UUID: SimpleNamespace(properties=['write']),
    }
    return SimpleNamespace(get_characteristic=chars.get)


class Radio:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.clients = []
        self.scans = []
        self.writes = []
        self.delays = []
        self.tick = asyncio.Event()
        self.active = 0
        self.peak = 0

    async def backoff(self, seconds):
        if seconds == 30:  # heartbeat
            await self.tick.wait()
            self.tick.clear()
            return
        self.delays.append(seconds)
        await sleep(0)

    async def find_device_by_address(self, mac, timeout):
        assert mac == MAC
        return self.scan(mac)

    def scan(self, mac):
        self.scans.append(mac)
        result = self.outcomes.pop(0) if self.outcomes else 'ok'
        if result == 'missing':
            return None
        if result == 'scan-error':
            raise OSError('adapter unavailable')
        return SimpleNamespace(name='BEDJET_V3', address=MAC.upper(), result=result)

    async def discover(self):
        device = self.scan(None)
        other = SimpleNamespace(name='OTHER', address='00:00:00:00:00:01')
        return [other, device, device] if device else [other]

    def client(self, device, disconnected_callback):
        radio = self

        class Client:
            services = SimpleNamespace(get_service=(lambda _: None) if device.result == 'empty'
                                       else simulated_service)
            is_connected = False
            callback = None
            closed = False

            def drop(self):
                self.is_connected = False
                disconnected_callback(self)
                disconnected_callback(self)

            async def connect(self):
                radio.active += 1
                radio.peak = max(radio.peak, radio.active)
                await sleep(0)
                if isinstance(device.result, Exception):
                    self.drop()
                    raise device.result
                if device.result == 'hang':
                    await asyncio.Event().wait()
                self.is_connected = True

            async def start_notify(self, uuid, callback):
                assert uuid == BEDJET_SUBSCRIPTION_UUID
                await sleep(0)
                self.callback = callback
                if device.result == 'subscribe-error':
                    raise BleakError('characteristic could not be found')
                if device.result == 'disconnect':
                    self.drop()
                elif device.result != 'quiet':
                    callback(None, packet())

            async def disconnect(self):
                self.closed = True
                self.drop()
                radio.active -= 1

            async def write_gatt_char(self, uuid, data):
                assert uuid == BEDJET_COMMAND_UUID
                radio.writes.append(data)
                if device.result == 'write-error':
                    raise BleakError('Disconnected during command')

        client = Client()
        self.clients.append(client)
        return client


class Broker:
    def __init__(self):
        self.messages = asyncio.Queue()
        self.published = []
        self.connections = 0

    async def __aenter__(self):
        self.connections += 1
        return self

    async def __aexit__(self, *args):
        pass

    @asynccontextmanager
    async def filtered_messages(self, topic):
        assert topic == 'bedjet/+/+/set'

        async def stream():
            while True:
                msg = await self.messages.get()
                if isinstance(msg, Exception):
                    raise msg
                yield msg

        yield stream()

    async def subscribe(self, topic):
        assert topic == 'bedjet/+/+/set'

    async def publish(self, topic, payload, qos, retain):
        assert qos == 1 and retain
        self.published.append((topic, payload))

    def command(self, kind='hvac-mode', value='heat', retained=False, timestamp=None):
        msg = MQTTMessage(topic=f'{TOPIC}/{kind}/set'.encode())
        msg.payload = value.encode()
        msg.retain = retained
        msg.timestamp = time.monotonic() if timestamp is None else timestamp
        self.messages.put_nowait(msg)

    def states(self, attr='available'):
        return [v for t, v in self.published if t == f'{TOPIC}/{attr}/state']

    def counts(self):
        return [json.loads(v)['bedjets_connected']
                for t, v in self.published if t == 'bedjet/heartbeat']


class Recovery(unittest.IsolatedAsyncioTestCase):
    async def start(self, *outcomes, addresses=CONFIG.MAC_ADDRESSES):
        self.radio = Radio(*outcomes)
        self.broker = Broker()
        for mock in (
            patch.object(CONFIG, 'MAC_ADDRESSES', addresses),
            patch.object(bedjet, '_bluez_manager', return_value=SimpleNamespace(
                _properties={}, get_default_adapter=lambda: '/org/bluez/hci0')),
            patch.object(app, 'Client', return_value=self.broker),
            patch.object(app, 'BleakScanner', self.radio),
            patch.object(bedjet, 'BleakScanner', self.radio),
            patch.object(bedjet, 'BleakClient', self.radio.client),
            patch.object(asyncio, 'sleep', self.radio.backoff)
        ):
            mock.start()
            self.addCleanup(mock.stop)
        self.task = asyncio.create_task(app.main())
        self.addAsyncCleanup(self.stop)

    async def stop(self):
        self.task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(self.task, 2)
        self.assertEqual(self.radio.active, 0)
        self.assertTrue(all(c.closed for c in self.radio.clients))

    async def until(self, check):
        async def wait():
            while not check():
                if self.task.done():
                    self.task.result()
                    self.fail('Bridge exited')
                await sleep(0.001)
        await asyncio.wait_for(wait(), 2)

    async def test_duplicate_disconnect_retry_exhaustion_and_return(self):
        await self.start('ok', BleakError('In Progress'), BleakError('br-connection-canceled'),
                         *[BleakError('device not found') for _ in range(10)],
                         *['missing'] * 12, 'quiet')
        await self.until(lambda: 'online' in self.broker.states())
        old = self.radio.clients[0]
        old.drop()
        stale = time.monotonic()
        self.broker.command()
        await self.until(lambda: len(self.radio.scans) == 26 and
                         self.radio.clients[-1].callback is not None)
        current = self.radio.clients[-1]
        self.assertIsNot(old, current)
        self.assertEqual(self.radio.peak, 1)
        self.assertEqual(self.radio.delays, [3, 6, 12, 24, 48] + [60] * 20)
        self.assertEqual(self.broker.states(), ['offline', 'online', 'offline'])
        old.callback(None, packet())
        current.callback(None, b'bad')
        current.callback(None, bytes(20))
        await sleep(.01)
        self.assertEqual(self.broker.states()[-1], 'offline')
        current.callback(None, packet())
        await self.until(lambda: self.broker.states().count('online') == 2)
        old.drop()
        self.broker.command(retained=True)
        self.broker.command(timestamp=stale)
        await sleep(.01)
        self.assertEqual(self.radio.writes, [])
        self.assertEqual(self.broker.states('hvac-mode'), ['off', 'off'])
        self.assertEqual(self.broker.states('target-temperature'), [74, 74])
        self.assertEqual(self.broker.states('fan-mode'), ['medium', 'medium'])
        current.drop()
        await self.until(lambda: self.broker.states().count('online') == 3)
        self.assertEqual(self.radio.delays[-1], 3)
        self.assertEqual(self.broker.connections, 1)

    async def test_ignore_saved_addresses_and_recover_only_discovered_device(self):
        await self.start('ok', 'missing', 'ok')
        await self.until(lambda: 'online' in self.broker.states())
        self.assertEqual(self.radio.scans, [None])
        self.assertEqual(len(self.radio.clients), 1)
        self.radio.clients[0].drop()
        await self.until(lambda: self.broker.states().count('online') == 2)
        self.assertEqual(self.radio.scans, [None, MAC, MAC])
        self.assertEqual(self.radio.peak, 1)
        self.assertEqual(self.radio.writes, [])

    async def test_startup_no_advertisers_then_discovery(self):
        await self.start('scan-error', 'missing', 'missing', 'ok', addresses=[''])
        await self.until(lambda: 'online' in self.broker.states())
        self.assertEqual(self.radio.delays, [3, 6, 12])
        self.assertEqual(self.broker.counts(), [0])
        self.assertEqual(self.radio.writes, [])

    async def test_unusable_session_never_counts_online(self):
        with patch.object(bedjet, 'BLE_TIMEOUT', .05), patch.object(bedjet, 'FIRST_STATE_TIMEOUT', .05):
            await self.start('hang', 'empty', 'subscribe-error', 'disconnect', 'quiet', 'ok')
            await self.until(lambda: 'online' in self.broker.states())
        self.assertEqual(self.broker.states(), ['offline', 'online'])
        self.assertEqual(self.radio.delays, [3, 6, 12, 24, 48])
        self.assertEqual(self.radio.writes, [])

    async def test_mqtt_reconnect_and_live_command_routing(self):
        await self.start('ok')
        await self.until(lambda: 'online' in self.broker.states())
        self.broker.messages.put_nowait(MqttError('broker lost'))
        await self.until(lambda: self.broker.states().count('online') == 2)
        self.assertEqual(self.radio.scans, [None])
        self.assertEqual(self.broker.counts(), [0, 1])
        self.broker.command()
        self.broker.command('fan-mode', 'medium')
        self.broker.command('target-temperature', '74')
        await self.until(lambda: len(self.radio.writes) == 4)
        self.assertEqual(self.radio.writes, [[1, 3], [2, 10, 0], [7, 9], [3, 47]])

    async def test_write_failure_never_replays_or_finishes_on_new_session(self):
        await self.start('write-error', 'ok')
        await self.until(lambda: 'online' in self.broker.states())
        self.broker.command()
        await self.until(lambda: self.broker.states().count('online') == 2)
        self.assertEqual(self.radio.writes, [[1, 3]])

    async def test_heartbeat_counts_only_ready_sessions(self):
        await self.start('ok', 'quiet')
        await self.until(lambda: 'online' in self.broker.states())
        self.radio.tick.set()
        await self.until(lambda: self.broker.counts() == [0, 1])
        self.radio.clients[0].drop()
        await self.until(lambda: len(self.radio.clients) == 2 and self.radio.clients[1].callback)
        self.radio.tick.set()
        await self.until(lambda: self.broker.counts() == [0, 1, 0])
        self.radio.clients[1].callback(None, packet())
        await self.until(lambda: self.broker.states().count('online') == 2)
        self.radio.tick.set()
        await self.until(lambda: self.broker.counts() == [0, 1, 0, 1])
        self.assertEqual(self.radio.writes, [])

    async def test_shutdown_during_backoff(self):
        await self.start('ok')
        await self.until(lambda: 'online' in self.broker.states())
        sleeping = asyncio.Event()

        async def hold(seconds):
            self.assertEqual(seconds, 3)
            sleeping.set()
            await asyncio.Event().wait()

        with patch.object(asyncio, 'sleep', hold):
            self.radio.clients[0].drop()
            await asyncio.wait_for(sleeping.wait(), 1)
            self.task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(self.task, 1)
        self.assertEqual(self.radio.scans, [None])
        self.assertEqual(self.broker.states()[-1], 'offline')

    async def test_shutdown_with_failed_offline_publish(self):
        await self.start('ok')
        await self.until(lambda: 'online' in self.broker.states())

        async def broker_lost(*args, **kwargs):
            raise MqttError('broker unavailable during shutdown')

        self.broker.publish = broker_lost
        self.task.cancel()
        done, _ = await asyncio.wait([self.task], timeout=.2)
        self.assertIn(self.task, done)
        self.assertEqual(self.broker.connections, 1)

    async def test_delayed_publish_does_not_skip_new_session_state(self):
        await self.start('quiet', 'ok')
        await self.until(lambda: self.radio.clients and self.radio.clients[0].callback)
        published = asyncio.Event()
        resume = asyncio.Event()
        publish = self.broker.publish

        async def delayed_publish(topic, payload, qos, retain):
            await publish(topic, payload, qos, retain)
            if topic.endswith('/current-temperature/state'):
                published.set()
                await resume.wait()

        self.broker.publish = delayed_publish
        before = self.radio.clients[0]
        data = packet()
        data[13] = 0x2d  # old session was heating
        before.callback(None, data)
        await asyncio.wait_for(published.wait(), 1)
        before.drop()
        await self.until(lambda: len(self.radio.clients) > 1 and self.radio.clients[1].callback)
        await sleep(.01)
        resume.set()
        await self.until(lambda: 'online' in self.broker.states())
        self.assertEqual(self.broker.states('hvac-mode'), ['off'])
        self.assertEqual(self.broker.states('current-temperature'), [66, 66])

    async def test_shutdown_while_connecting(self):
        await self.start('hang')
        await self.until(lambda: self.radio.active == 1 and self.broker.states())
        self.assertEqual(self.broker.states(), ['offline'])


class EntryPoint(unittest.TestCase):
    def test_app_py_sigterm(self):
        radio = Radio('ok')
        broker = Broker()
        signals = {}

        async def publish(topic, payload, qos, retain):
            broker.published.append((topic, payload))
            if topic == f'{TOPIC}/available/state' and payload == 'online':
                signals[signal.SIGTERM]()

        broker.publish = publish
        with patch.dict(sys.modules, config=CONFIG), \
                patch('asyncio_mqtt.Client', return_value=broker), \
                patch.object(bedjet, '_connected_devices', return_value={}), \
                patch('bleak.BleakScanner', radio), \
                patch.object(bedjet, 'BleakScanner', radio), \
                patch.object(bedjet, 'BleakClient', radio.client), \
                patch('asyncio.SelectorEventLoop.add_signal_handler',
                      side_effect=lambda sig, callback: signals.update({sig: callback})):
            runpy.run_path('app.py', run_name='__main__')
        self.assertEqual(broker.states(), ['offline', 'online', 'offline'])
        self.assertEqual(broker.counts(), [0, 0])
        self.assertEqual(radio.writes, [])
        self.assertEqual(radio.active, 0)
