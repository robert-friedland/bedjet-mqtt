from bleak import BleakClient, BleakError, BleakScanner
from const import BEDJET_COMMAND_UUID, BEDJET_SUBSCRIPTION_UUID, BEDJET_COMMANDS, BEDJET_FAN_MODES
from datetime import datetime
import asyncio
import time
from typing import TypedDict, Union
import logging
import json

logger = logging.getLogger()
logger.setLevel(logging.INFO)
formatter = logging.Formatter("(%(asctime)s) %(levelname)s:%(message)s",
                              "%Y-%m-%d %H:%M:%S")
ch = logging.StreamHandler()
ch.setLevel(logging.INFO)
ch.setFormatter(formatter)

# add ch to logger
logger.addHandler(ch)


class BedJetState(TypedDict, total=False):
    current_temperature: int
    target_temperature: int
    hvac_mode: str
    preset_mode: str
    time: str
    timestring: str
    fan_pct: int
    fan_mode: str
    last_seen: datetime


RETRY_MIN = 3
RETRY_MAX = 60
BLE_TIMEOUT = 20
FIRST_STATE_TIMEOUT = 60


class BedJet:
    def __init__(self, mac, changed):
        self._mac = mac.lower()
        self._state: BedJetState = BedJetState()
        self._client = None
        self._changed = changed
        self._disconnected = asyncio.Event()
        self._first_state = asyncio.Event()
        self.ready_since = None

    @property
    def mqtt_topic(self):
        return f'bedjet/{self.mac}'

    async def publish_config(self, mqtt):
        config = {
            "unique_id": self.unique_id,
            "name": self.name,
            "modes": ["off", "cool", "heat", "dry"],
            "preset_modes": ["off", "cool", "heat", "dry", "ext_ht", "turbo"],
            "fan_modes": ["min", "low", "medium", "high", "max"],
            "min_temp": 66,
            "max_temp": 109,
            "mode_command_topic": f"{self.mqtt_topic}/hvac-mode/set",
            "mode_state_topic": f"{self.mqtt_topic}/hvac-mode/state",
            "preset_mode_command_topic": f"{self.mqtt_topic}/hvac-mode/set",
            "preset_mode_state_topic": f"{self.mqtt_topic}/preset-mode/state",
            "current_temperature_topic": f"{self.mqtt_topic}/current-temperature/state",
            "temperature_command_topic": f"{self.mqtt_topic}/target-temperature/set",
            "temperature_state_topic": f"{self.mqtt_topic}/target-temperature/state",
            "fan_mode_command_topic": f"{self.mqtt_topic}/fan-mode/set",
            "fan_mode_state_topic": f"{self.mqtt_topic}/fan-mode/state",
            "availability_topic": f"{self.mqtt_topic}/available/state"
        }
        await mqtt.publish(f'homeassistant/climate/{self.unique_id}/config',
                           payload=json.dumps(config), qos=1, retain=True)

    def state_attr(self, attr: str) -> Union[int, str, datetime]:
        return self.state.get(attr)

    def set_state_attr(self, attr: str, value: Union[int, str, datetime]):
        if self.state_attr(attr) == value:
            return

        self._state[attr] = value
        self._changed.set()

    @property
    def name(self):
        return f'BedJet {self.mac.replace(":", "_")}'

    @property
    def unique_id(self):
        return f'bedjet_{self.mac.replace(":","_")}'

    @ property
    def mac(self):
        return self._mac

    @ property
    def state(self):
        return self._state

    @ property
    def current_temperature(self) -> int:
        return self.state_attr('current_temperature')

    @ property
    def target_temperature(self) -> int:
        return self.state_attr('target_temperature')

    @ property
    def time(self) -> str:
        return self.state_attr('time')

    @ property
    def timestring(self) -> str:
        return self.state_attr('timestring')

    @ property
    def fan_pct(self) -> int:
        return self.state_attr('fan_pct')

    @ property
    def hvac_mode(self) -> str:
        return self.state_attr('hvac_mode')

    @ property
    def preset_mode(self) -> str:
        return self.state_attr('preset_mode')

    @ property
    def fan_mode(self) -> str:
        return self.state_attr('fan_mode')

    @ property
    def last_seen(self) -> datetime:
        return self.state_attr('last_seen')

    @ property
    def is_connected(self):
        return self.ready_since is not None and self._client.is_connected

    @ current_temperature.setter
    def current_temperature(self, value: int):
        self.set_state_attr('current_temperature', value)

    @ target_temperature.setter
    def target_temperature(self, value: int):
        self.set_state_attr('target_temperature', value)

    @ time.setter
    def time(self, value: str):
        self.set_state_attr('time', value)

    @ timestring.setter
    def timestring(self, value: str):
        self.set_state_attr('timestring', value)

    @ fan_pct.setter
    def fan_pct(self, value: int):
        self.set_state_attr('fan_pct', value)
        self.set_state_attr('fan_mode', self.determine_fan_mode(value))

    def determine_fan_mode(self, fan_pct: int) -> str:
        fan_pct = fan_pct or 0
        for fan_mode, pct in BEDJET_FAN_MODES.items():
            if fan_pct <= pct:
                return fan_mode

    @ hvac_mode.setter
    def hvac_mode(self, value: str):
        self.set_state_attr('hvac_mode', value)

    @ preset_mode.setter
    def preset_mode(self, value: str):
        self.set_state_attr('preset_mode', value)

    @ last_seen.setter
    def last_seen(self, value: datetime):
        self.set_state_attr('last_seen', value)

    def _offline(self):
        self.ready_since = None
        self._state = BedJetState()
        self._changed.set()

    def on_disconnect(self, client):
        # BlueZ can signal disconnect even during connect or cleanup.
        if client is not self._client or self._disconnected.is_set():
            return
        logger.warning('Disconnected from %s', self.mac)
        self._offline()
        self._disconnected.set()
        self._first_state.set()  # also wake a pending subscription

    def _notification(self, client, characteristic, value):
        if client is not self._client or self._disconnected.is_set():
            return
        if len(value) < 15:
            return
        try:
            self.handle_data(characteristic, value)
        except KeyError:
            # Unknown preset. Do not declare this session ready.
            return
        self._first_state.set()

    async def _session(self, device):
        self._disconnected.clear()
        self._first_state.clear()
        client = self._client = BleakClient(device, disconnected_callback=self.on_disconnect)
        try:
            await asyncio.wait_for(client.connect(), BLE_TIMEOUT)
            if self._disconnected.is_set() or not client.is_connected:
                return
            if not list(client.services):
                raise BleakError('No GATT services')
            await asyncio.wait_for(client.start_notify(
                BEDJET_SUBSCRIPTION_UUID,
                lambda char, data: self._notification(client, char, data)
            ), BLE_TIMEOUT)
            await asyncio.wait_for(self._first_state.wait(), FIRST_STATE_TIMEOUT)
            if self._disconnected.is_set() or not client.is_connected:
                return
            self.ready_since = time.monotonic()
            self._changed.set()
            logger.info('Subscribed to %s and received state', self.mac)
            await self._disconnected.wait()
            return True
        finally:
            self._client = None
            self._offline()
            try:
                await asyncio.wait_for(client.disconnect(), BLE_TIMEOUT)
            except Exception as error:
                logger.warning('BLE cleanup failed for %s: %r', self.mac, error)

    async def maintain(self, device=None):
        """One owner per MAC, from startup through shutdown."""
        delay = RETRY_MIN
        while True:
            try:
                if device is None:
                    device = await asyncio.wait_for(
                        BleakScanner.find_device_by_address(self.mac, timeout=15), BLE_TIMEOUT)
                if device is None:
                    raise BleakError('Device not found')
                if await self._session(device):
                    delay = RETRY_MIN
            except Exception as error:
                logger.warning('BLE session failed for %s: %r', self.mac, error)
            device = None
            logger.info('Rediscovering %s in %ds', self.mac, delay)
            await asyncio.sleep(delay)
            delay = min(RETRY_MAX, delay * 2)

    def handle_data(self, characteristic, value):
        def get_current_temperature(value):
            return round(((int(value[7]) - 0x26) + 66) - ((int(value[7]) - 0x26) / 9))

        def get_target_temperature(value):
            return round(((int(value[8]) - 0x26) + 66) - ((int(value[8]) - 0x26) / 9))

        def get_time(value):
            return (int(value[4]) * 60 * 60) + (int(value[5]) * 60) + int(value[6])

        def get_timestring(value):
            return str(int(value[4])) + ":" + str(int(value[5])) + ":" + str(int(value[6]))

        def get_fan_pct(value):
            return int(value[10]) * 5

        def get_preset_mode(value):
            if value[14] == 0x50 and value[13] == 0x14:
                return "off"
            if value[14] == 0x34:
                return "cool"
            if value[14] == 0x56:
                return "turbo"
            if value[14] == 0x50 and value[13] == 0x2d:
                return "heat"
            if value[14] == 0x3e:
                return "dry"
            if value[14] == 0x43:
                return "ext_ht"

        def get_hvac_mode(value):
            PRESET_TO_HVAC = {
                'off': 'off',
                'cool': 'cool',
                'turbo': 'heat',
                'heat': 'heat',
                'dry': 'dry',
                'ext_ht': 'heat'
            }

            return PRESET_TO_HVAC[get_preset_mode(value)]

        hvac_mode = get_hvac_mode(value)
        self.current_temperature = get_current_temperature(value)
        self.target_temperature = get_target_temperature(value)
        self.time = get_time(value)
        self.timestring = get_timestring(value)
        self.fan_pct = get_fan_pct(value)
        self.hvac_mode = hvac_mode
        self.preset_mode = get_preset_mode(value)
        self.last_seen = datetime.now()

    async def send_command(self, command):
        client = self._client
        if not self.is_connected:
            return
        try:
            await asyncio.wait_for(client.write_gatt_char(BEDJET_COMMAND_UUID, command),
                                   BLE_TIMEOUT)
        except Exception as error:
            logger.warning('BLE write failed for %s, dropping command: %r', self.mac, error)
            self.on_disconnect(client)

    async def set_mode(self, mode):
        return await self.send_command([0x01, mode])

    async def set_time(self, minutes):
        return await self.send_command([0x02, minutes // 60, minutes % 60])

    async def set_fan_mode(self, fan_mode):
        if str(fan_mode).isnumeric():
            fan_pct = int(fan_mode)
        else:
            fan_pct = BEDJET_FAN_MODES.get(fan_mode)

        if not (fan_pct >= 0 and fan_pct <= 100):
            return

        await self.send_command([0x07, round(fan_pct/5)-1])

    async def set_temperature(self, temperature):
        temp = round(float(temperature))
        temp_byte = (int((temp - 60) / 9) + (temp - 66)) + 0x26
        await self.send_command([0x03, temp_byte])

    async def set_hvac_mode(self, hvac_mode):
        client = self._client
        await self.set_mode(BEDJET_COMMANDS.get(hvac_mode))
        if client is self._client and self.is_connected:
            await self.set_time(600)

    async def set_preset_mode(self, preset_mode):
        await self.set_mode(BEDJET_COMMANDS.get(preset_mode))
