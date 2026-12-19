"""Use Bleak's actual Linux client and GATT lookup against an in-memory BlueZ bus."""
import asyncio
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from test_recovery import Broker, MAC, app, bedjet, packet, sleep
from const import BEDJET_COMMAND_UUID, BEDJET_SUBSCRIPTION_UUID, BEDJET_SERVICE_UUID

if sys.platform == 'linux':
    from bleak.backends.bluezdbus import client, defs
    from bleak.backends.bluezdbus.manager import BlueZManager
    from dbus_fast import MessageType

ADAPTER = '/org/bluez/hci0'
DEVICE = ADAPTER + '/dev_AA_BB_CC_DD_EE_FF'
SERVICE = DEVICE + '/service0010'
STATUS = SERVICE + '/char0011'
COMMAND = SERVICE + '/char0012'


@unittest.skipUnless(sys.platform == 'linux', 'BlueZ backend')
class Connected(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.broker = Broker()
        self.manager = m = BlueZManager()
        self.props = dict(Name='BEDJET_V3', Address=MAC.upper(), Adapter=ADAPTER,
                          Connected=True, ServicesResolved=True)
        self.service = dict(UUID=BEDJET_SERVICE_UUID, Device=DEVICE)
        self.status = dict(UUID=BEDJET_SUBSCRIPTION_UUID, Service=SERVICE,
                           Flags=['notify'], Notifying=False, Value=packet())
        self.command = dict(UUID=BEDJET_COMMAND_UUID, Service=SERVICE, Flags=['write'])
        m._adapters.add(ADAPTER)
        m._properties = {
            ADAPTER: {defs.ADAPTER_INTERFACE: {'Powered': True}},
            DEVICE: {defs.DEVICE_INTERFACE: self.props},
            SERVICE: {defs.GATT_SERVICE_INTERFACE: self.service},
            STATUS: {defs.GATT_CHARACTERISTIC_INTERFACE: self.status},
            COMMAND: {defs.GATT_CHARACTERISTIC_INTERFACE: self.command},
        }
        m._service_map = {DEVICE: {SERVICE}}
        m._characteristic_map = {SERVICE: {STATUS, COMMAND}}
        self.calls = []
        self.task = None
        for mocked in (
            patch.object(app, 'Client', return_value=self.broker),
            patch.object(app.BleakScanner, 'discover', return_value=[]),
            patch.object(app.BleakScanner, 'find_device_by_address', return_value=None),
            patch.object(bedjet, '_bluez_manager', return_value=m),
            patch.object(client, 'get_global_bluez_manager', return_value=m),
            patch.object(client.BlueZFeatures, 'checked_bluez_version', True),
            patch.object(client, 'MessageBus', return_value=self),
        ):
            mocked.start()
            self.addCleanup(mocked.stop)
        self.addAsyncCleanup(self.stop)

    async def connect(self):
        return self

    def disconnect(self):
        pass

    async def call(self, message):
        self.calls.append((message.member, message.path))
        if message.member == 'Disconnect':
            for watcher in list(self.manager._device_watchers[DEVICE]):
                watcher.on_connected_changed(False)
        return SimpleNamespace(message_type=MessageType.METHOD_RETURN)

    async def stop(self):
        if self.task:
            self.task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(self.task, 2)
            self.task = None
        self.assertFalse(self.manager._device_watchers)

    async def until(self, check):
        async def wait():
            while not check():
                if self.task.done():
                    self.task.result()
                    self.fail('Bridge stopped')
                await sleep(.001)
        await asyncio.wait_for(wait(), 2)

    async def test_nonadvertising_link_waits_for_a_new_notification(self):
        self.task = asyncio.create_task(app.main())
        await self.until(lambda: self.calls and self.broker.states())
        self.assertEqual(self.calls, [('StartNotify', STATUS)])
        self.assertEqual(self.broker.states(), ['offline'])
        self.assertEqual(self.broker.counts(), [0])
        self.broker.command()
        await self.until(lambda: self.broker.messages.empty())
        watcher, = self.manager._device_watchers[DEVICE]
        watcher.on_characteristic_value_changed(STATUS, b'bad')
        self.assertNotIn('online', self.broker.states())
        with self.assertLogs(level='INFO') as log:
            watcher.on_characteristic_value_changed(STATUS, packet())
            await self.until(lambda: 'online' in self.broker.states())
        self.assertIn(f'Subscribed to {MAC} and received state', log.output[-1])
        self.assertEqual(self.broker.states('hvac-mode'), ['off'])
        self.assertEqual(self.calls, [('StartNotify', STATUS)])
        app.BleakScanner.find_device_by_address.assert_not_called()
        await self.stop()
        self.assertEqual(self.calls[-1], ('Disconnect', DEVICE))
        self.assertEqual(self.broker.states()[-1], 'offline')

    async def test_shutdown_before_fresh_state(self):
        self.task = asyncio.create_task(app.main())
        await self.until(lambda: self.calls)
        await self.stop()
        self.assertNotIn('online', self.broker.states())
        self.assertEqual(self.calls, [('StartNotify', STATUS), ('Disconnect', DEVICE)])

    async def test_recovery_by_known_address_only(self):
        self.assertEqual(await bedjet.connected_bedjets('ee:ee:ee:ee:ee:ee'), {})
        jet = bedjet.BedJet(MAC, asyncio.Event())
        self.task = asyncio.create_task(jet.maintain())
        await self.until(lambda: self.calls)
        self.assertEqual(self.calls, [('StartNotify', STATUS)])
        app.BleakScanner.find_device_by_address.assert_not_called()

    async def test_wrong_device_or_incomplete_or_busy_link_is_ignored(self):
        for obj, key, bad in (
            (self.props, 'Connected', False), (self.props, 'ServicesResolved', False),
            (self.props, 'Name', 'OTHER'), (self.props, 'Adapter', '/org/bluez/hci1'),
            (self.props, 'Blocked', True), (self.service, 'UUID', BEDJET_COMMAND_UUID),
            (self.status, 'Notifying', True), (self.status, 'Flags', ['read']),
            (self.status, 'UUID', BEDJET_SERVICE_UUID), (self.command, 'Flags', ['read']),
            (self.command, 'UUID', BEDJET_SERVICE_UUID),
        ):
            with self.subTest(key=key, bad=bad), patch.dict(obj, {key: bad}):
                self.assertEqual(await bedjet.connected_bedjets(), {})
        self.assertFalse(self.calls)

    async def test_busy_scan_result_is_not_adopted(self):
        self.status['Notifying'] = True
        device = SimpleNamespace(address=MAC, name='BEDJET_V3', details={'props': self.props})
        app.BleakScanner.discover.return_value = [device]
        with patch.object(app.asyncio, 'sleep', side_effect=asyncio.CancelledError), \
                patch.object(bedjet.BedJet, 'maintain') as maintain:
            with self.assertRaises(asyncio.CancelledError):
                await app.maintain_bedjets({}, asyncio.Event())
            maintain.assert_not_called()

    async def test_scan_and_bluez_share_one_owner(self):
        app.BleakScanner.discover.return_value = [SimpleNamespace(address=MAC, name='BEDJET_V3')]
        with patch.object(bedjet.BedJet, 'maintain') as maintain:
            await app.maintain_bedjets({}, asyncio.Event())
            maintain.assert_awaited_once()
            self.assertEqual(maintain.await_args.args[0].details['path'], DEVICE)

    async def test_bus_lookup_failure_leaves_scan_available(self):
        device = SimpleNamespace(address=MAC, name='BEDJET_V3')
        app.BleakScanner.discover.return_value = [device]
        bedjet._bluez_manager.side_effect = OSError('unavailable')
        with patch.object(bedjet.BedJet, 'maintain') as maintain:
            await app.maintain_bedjets({}, asyncio.Event())
            maintain.assert_awaited_once_with(device)
