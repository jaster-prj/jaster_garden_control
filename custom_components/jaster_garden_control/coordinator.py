"""CANopen SDO polling and authoritative output feedback."""

import asyncio
import logging
from datetime import timedelta
from time import monotonic

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)
API_BASE = "http://canopenrest:8080/canopenrest/api/v1"
SDO_REQUEST_LOCK = asyncio.Lock()
SDO_POLL_INTERVAL = 30
FAST_REFRESH_INTERVAL = 1
FAST_REFRESH_COUNT = 10
OUTPUT_POLL_INTERVAL = 30
POOL_NODE_ID = 9
POOL_CONTROL_OBJECTS = {
    "sensor_enable": ("2102", "0"),
    "pool_pump_enable": ("2104", "0"),
    "peristaltic_pump_1": ("2118", "1"),
    "peristaltic_pump_2": ("2118", "2"),
}
DISTRIBUTOR_NODE_ID = "E"
RELAY_NODE_ID = "B"
CISTERN_NODE_ID = "C"
CISTERN_SENSOR_CONTROLS = {
    "pressure_sensor_enable": ("2102", "0"),
    "ultrasonic_sensor_enable": ("2110", "0"),
    "temperature_sensor_enable": ("2115", "0"),
}
WATER_VALVES = {
    "home_supplied_water": ("Home Supplied Water", "1"),
    "cistern_water": ("Cystern Water", "2"),
}
WATER_DISTRIBUTOR_CONTROLS = {
    "sensor_measurements_enabled": ("2102", "0"),
    "hall_sensor_house": ("2104", "1"),
    "hall_sensor_cistern": ("2104", "2"),
}
GARDENA_VALVES = {
    "lawn_watering": ("Lawn watering", "1"),
    "water_sockets": ("Water sockets", "2"),
    "flowerbed_1_watering": ("Flowerbed 1 watering", "3"),
    "front_yard_watering": ("Front yard watering", "5"),
    "flowerbed_2_watering": ("Flowerbed 2 watering", "6"),
}


async def _read_sdo(
    session: aiohttp.ClientSession,
    url: str,
    *,
    params: dict[str, str],
    timeout: int,
) -> bytes:
    """Serialize SDO reads; CANopen REST has one shared CAN SDO client."""
    async with SDO_REQUEST_LOCK:
        async with session.get(
            url,
            params=params,
            headers={"Accept": "application/octet-stream"},
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as response:
            response.raise_for_status()
            return await response.read()


async def _write_sdo(
    session: aiohttp.ClientSession,
    url: str,
    *,
    params: dict[str, str],
    value: bool,
    timeout: int = 3,
) -> None:
    """Serialize SDO writes with reads to protect the shared SDO channel."""
    async with SDO_REQUEST_LOCK:
        async with session.post(
            url,
            params=params,
            data="01" if value else "00",
            headers={"Content-Type": "text/plain"},
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as response:
            response.raise_for_status()


class FastRefreshMixin:
    """Run a short read-back burst after a control write."""

    def _init_fast_refresh(self) -> None:
        self._fast_refresh_task: asyncio.Task[None] | None = None

    def async_request_fast_refresh(self, key: str | None = None) -> None:
        """Refresh immediately, then once per second for ten reads."""
        if self._fast_refresh_task is not None:
            self._fast_refresh_task.cancel()
        self._fast_refresh_task = self.hass.async_create_task(
            self._async_fast_refresh(key)
        )

    async def _async_fast_refresh(self, key: str | None = None) -> None:
        try:
            for attempt in range(FAST_REFRESH_COUNT):
                await self.async_refresh()
                if attempt < FAST_REFRESH_COUNT - 1:
                    await asyncio.sleep(FAST_REFRESH_INTERVAL)
        except asyncio.CancelledError:
            raise


class PoolSDOCoordinator(
    FastRefreshMixin, DataUpdateCoordinator[dict[str, bool | None]]
):
    """Poll pool control feedback by SDO while the pool node is Operational."""

    def __init__(self, hass: HomeAssistant, session: aiohttp.ClientSession) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name="Pool CANopen controls",
            update_interval=timedelta(seconds=SDO_POLL_INTERVAL),
        )
        self.session = session
        self.api_base = API_BASE
        self.nmt_state: str | None = None
        self.data = dict.fromkeys(POOL_CONTROL_OBJECTS)
        self._init_fast_refresh()

    async def _async_fast_refresh(self, key: str | None = None) -> None:
        """Prioritize the changed pool flag instead of scanning all controls."""
        if key not in POOL_CONTROL_OBJECTS:
            await super()._async_fast_refresh()
            return

        index, subindex = POOL_CONTROL_OBJECTS[key]
        try:
            for attempt in range(FAST_REFRESH_COUNT):
                if self.nmt_state != "OPERATIONAL":
                    break
                try:
                    payload = await _read_sdo(
                        self.session,
                        f"{self.api_base}/sdo",
                        params={
                            "node": str(POOL_NODE_ID),
                            "index": index,
                            "subindex": subindex,
                        },
                        timeout=15,
                    )
                    if len(payload) != 1 or payload[0] not in (0, 1):
                        raise ValueError(f"invalid boolean SDO value: {payload.hex()}")
                    new_data = dict(self.data)
                    new_data[key] = bool(payload[0])
                    self.data = new_data
                    self.async_set_updated_data(new_data)
                except (aiohttp.ClientError, TimeoutError, ValueError) as err:
                    _LOGGER.debug("SDO read %s:%s failed: %s", index, subindex, err)
                if attempt < FAST_REFRESH_COUNT - 1:
                    await asyncio.sleep(FAST_REFRESH_INTERVAL)
        except asyncio.CancelledError:
            raise

    async def async_set_nmt_state(self, state: str) -> None:
        """Track the latest node-9 heartbeat and refresh when it becomes operational."""
        previous = self.nmt_state
        self.nmt_state = state
        if state == "OPERATIONAL" and previous != "OPERATIONAL":
            self.async_update_listeners()
        elif state != "OPERATIONAL" and previous == "OPERATIONAL":
            self.data = dict.fromkeys(POOL_CONTROL_OBJECTS)
            self.async_set_updated_data(self.data)
        else:
            # Heartbeats are the authoritative state source. Notify entities
            # even when the state is unchanged, e.g. after HA entity setup.
            self.async_update_listeners()

    async def _async_update_data(self) -> dict[str, bool | None]:
        """Read pool control feedback sequentially over the serialized SDO client."""
        if self.nmt_state != "OPERATIONAL":
            self.data = dict.fromkeys(POOL_CONTROL_OBJECTS)
            return self.data

        new_data = dict(self.data)
        for key, (index, subindex) in POOL_CONTROL_OBJECTS.items():
            try:
                payload = await _read_sdo(
                    self.session,
                    f"{self.api_base}/sdo",
                    params={
                        "node": str(POOL_NODE_ID),
                        "index": index,
                        "subindex": subindex,
                    },
                    timeout=15,
                )
                if len(payload) != 1 or payload[0] not in (0, 1):
                    raise ValueError(f"invalid boolean SDO value: {payload.hex()}")
                new_data[key] = bool(payload[0])
            except (aiohttp.ClientError, TimeoutError, ValueError) as err:
                _LOGGER.debug("SDO read %s:%s failed: %s", index, subindex, err)
                new_data[key] = None

        self.data = new_data
        return new_data


class CisternControlCoordinator(
    FastRefreshMixin, DataUpdateCoordinator[dict[str, bool | None]]
):
    """Poll and control the cistern's sensor-enable flags over CANopen SDO."""

    def __init__(self, hass: HomeAssistant, session: aiohttp.ClientSession) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name="Cistern sensor controls",
            update_interval=timedelta(seconds=SDO_POLL_INTERVAL),
        )
        self.session = session
        self.api_base = API_BASE
        self.nmt_state: str | None = None
        self.data: dict[str, bool | None] = dict.fromkeys(CISTERN_SENSOR_CONTROLS)
        self._init_fast_refresh()

    async def async_set_nmt_state(self, state: str) -> None:
        previous = self.nmt_state
        self.nmt_state = state
        if state == "OPERATIONAL" and previous != state:
            self.async_update_listeners()
        elif state != "OPERATIONAL" and previous == "OPERATIONAL":
            self.data = dict.fromkeys(CISTERN_SENSOR_CONTROLS)
            self.async_set_updated_data(self.data)

    async def _async_update_data(self) -> dict[str, bool | None]:
        if self.nmt_state != "OPERATIONAL":
            self.data = dict.fromkeys(CISTERN_SENSOR_CONTROLS)
            return self.data

        values: dict[str, bool | None] = {}
        for key, (index, subindex) in CISTERN_SENSOR_CONTROLS.items():
            try:
                payload = await _read_sdo(
                    self.session,
                    f"{self.api_base}/sdo",
                    params={
                        "node": CISTERN_NODE_ID,
                        "index": index,
                        "subindex": subindex,
                    },
                    timeout=15,
                )
                if len(payload) != 1 or payload[0] not in (0, 1):
                    raise ValueError(f"invalid boolean SDO value: {payload.hex()}")
                values[key] = bool(payload[0])
            except (aiohttp.ClientError, TimeoutError, ValueError) as err:
                _LOGGER.debug("Cistern SDO read %s:%s failed: %s", index, subindex, err)
                values[key] = None

        self.data = values
        return values

    async def async_set_sensor_enabled(self, key: str, enabled: bool) -> None:
        if self.nmt_state != "OPERATIONAL":
            raise HomeAssistantError("Cistern node 12 is not Operational")
        if key not in CISTERN_SENSOR_CONTROLS:
            raise HomeAssistantError(f"Unsupported cistern sensor control: {key}")
        index, subindex = CISTERN_SENSOR_CONTROLS[key]
        try:
            await _write_sdo(
                self.session,
                f"{self.api_base}/sdo",
                params={
                    "node": CISTERN_NODE_ID,
                    "index": index,
                    "subindex": subindex,
                },
                value=enabled,
            )
        except (aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.error("Cistern SDO write %s:%s failed: %s", index, subindex, err)
            raise HomeAssistantError(
                f"CANopen SDO write to 0x{index}:{subindex} failed: {err}"
            ) from err
        self.async_request_fast_refresh()


class WaterValveCoordinator(
    FastRefreshMixin, DataUpdateCoordinator[dict[str, bool | None]]
):
    """Poll wasserverteiler controls, Hall inputs, and valve states over SDO."""

    def __init__(self, hass: HomeAssistant, session: aiohttp.ClientSession) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name="Water distributor valve states",
            update_interval=timedelta(seconds=SDO_POLL_INTERVAL),
        )
        self.session = session
        self.api_base = API_BASE
        self.nmt_state: str | None = None
        self.data: dict[str, bool | None] = dict.fromkeys(
            (*WATER_VALVES, *WATER_DISTRIBUTOR_CONTROLS), None
        )
        self._init_fast_refresh()

    async def async_set_nmt_state(self, state: str) -> None:
        """Follow the node-14 heartbeat and refresh when it becomes operational."""
        previous = self.nmt_state
        self.nmt_state = state
        if state == "OPERATIONAL" and previous != "OPERATIONAL":
            self.async_update_listeners()
        elif state != "OPERATIONAL" and previous == "OPERATIONAL":
            self.data = dict.fromkeys(
                (*WATER_VALVES, *WATER_DISTRIBUTOR_CONTROLS), None
            )
            self.async_set_updated_data(self.data)
        else:
            self.async_update_listeners()

    async def _async_update_data(self) -> dict[str, bool | None]:
        """Read each reported valve state while the CANopen node is operational."""
        if self.nmt_state != "OPERATIONAL":
            self.data = dict.fromkeys(
                (*WATER_VALVES, *WATER_DISTRIBUTOR_CONTROLS), None
            )
            return self.data

        new_data: dict[str, bool | None] = {}
        objects = {
            **{key: ("2108", subindex) for key, (_, subindex) in WATER_VALVES.items()},
            **WATER_DISTRIBUTOR_CONTROLS,
        }
        for key, (index, subindex) in objects.items():
            try:
                payload = await _read_sdo(
                    self.session,
                    f"{self.api_base}/sdo",
                    params={
                        "node": DISTRIBUTOR_NODE_ID,
                        "index": index,
                        "subindex": subindex,
                    },
                    timeout=15,
                )
                if len(payload) != 1 or payload[0] not in (0, 1, 0xFF):
                    raise ValueError(f"invalid boolean SDO value: {payload.hex()}")
                new_data[key] = None if payload[0] == 0xFF else bool(payload[0])
            except (aiohttp.ClientError, TimeoutError, ValueError) as err:
                _LOGGER.debug("Distributor SDO read %s:%s failed: %s", index, subindex, err)
                new_data[key] = None

        self.data = new_data
        return new_data

    async def async_set_valve(self, key: str, opened: bool) -> None:
        """Command one valve through its writable 0x2109 subindex."""
        if self.nmt_state != "OPERATIONAL":
            raise HomeAssistantError("Water distributor node 14 is not Operational")
        if key not in WATER_VALVES:
            raise HomeAssistantError(f"Unsupported water valve: {key}")
        _, subindex = WATER_VALVES[key]
        try:
            await _write_sdo(
                self.session,
                f"{self.api_base}/sdo",
                params={
                    "node": DISTRIBUTOR_NODE_ID,
                    "index": "2109",
                    "subindex": subindex,
                },
                value=opened,
            )
        except (aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.error("Valve command SDO write %s failed: %s", subindex, err)
            raise HomeAssistantError(
                f"CANopen SDO write to 0x2109:{subindex} failed: {err}"
            ) from err
        self.async_request_fast_refresh()

    async def async_set_sensor_measurements(self, enabled: bool) -> None:
        """Enable or disable the two Hall sensor measurements over SDO."""
        if self.nmt_state != "OPERATIONAL":
            raise HomeAssistantError("Water distributor node 14 is not Operational")
        index, subindex = WATER_DISTRIBUTOR_CONTROLS["sensor_measurements_enabled"]
        try:
            await _write_sdo(
                self.session,
                f"{self.api_base}/sdo",
                params={
                    "node": DISTRIBUTOR_NODE_ID,
                    "index": index,
                    "subindex": subindex,
                },
                value=enabled,
            )
        except (aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.error("Sensor measurement SDO write failed: %s", err)
            raise HomeAssistantError(
                f"CANopen SDO write to 0x{index}:{subindex} failed: {err}"
            ) from err
        self.async_request_fast_refresh()


IO_OUTPUTS = {
    "pool_filter_pump": ("Filter pump", "mdi:pool", 1),
    "cistern_pump": ("Water distribution power", "mdi:lightning-bolt", 2),
    "gardenhouse_left_socket": ("Gardenhouse left socket", "mdi:power-socket-eu", 3),
    "gardenhouse_right_socket": ("Cistern pump", "mdi:pump", 4),
    "spare_output_5": ("Spare output 5", "mdi:power-plug-off", 5),
}


OUTPUT_HEARTBEAT_TIMEOUT = 3
class OutputCoordinator(
    FastRefreshMixin, DataUpdateCoordinator[dict[str, bool | None]]
):
    """Use TPDO feedback, with SDO fallback for nodes without periodic TPDOs."""

    def __init__(
        self,
        hass: HomeAssistant,
        session: aiohttp.ClientSession,
        *,
        name: str,
        node_id: str,
        outputs: dict[str, int],
        output_count: int,
        active_low: bool = False,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=name,
            update_interval=timedelta(seconds=OUTPUT_POLL_INTERVAL),
        )
        self.session = session
        self.api_base = API_BASE
        self.node_id = node_id
        self.outputs = outputs
        self.output_count = output_count
        self.active_low = active_low
        self.nmt_state: str | None = None
        self.data: dict[str, bool | None] = dict.fromkeys(outputs, None)
        self._mqtt_connected = False
        self._last_heartbeat: float | None = None
        self._last_tpdo: float | None = None
        self._feedback_version = 0
        self._init_fast_refresh()

    @property
    def heartbeat_available(self) -> bool:
        """Never allow a command based on an expired heartbeat."""
        return (
            self._mqtt_connected
            and self.nmt_state == "OPERATIONAL"
            and self._last_heartbeat is not None
            and monotonic() - self._last_heartbeat <= OUTPUT_HEARTBEAT_TIMEOUT
        )

    def _invalidate(self, state: str) -> None:
        self.nmt_state = state
        self._last_heartbeat = None
        self._last_tpdo = None
        self._feedback_version += 1
        self.async_set_updated_data(dict.fromkeys(self.outputs, None))

    def async_set_connection_state(self, connected: bool) -> None:
        """A reconnect requires a new heartbeat and new output feedback."""
        self._mqtt_connected = connected
        if not connected:
            self._invalidate("OFFLINE")

    def async_expire_heartbeat(self) -> None:
        if (
            self._last_heartbeat is not None
            and monotonic() - self._last_heartbeat > OUTPUT_HEARTBEAT_TIMEOUT
        ):
            self._invalidate("OFFLINE")

    async def async_set_nmt_state(self, state: str) -> None:
        if not self._mqtt_connected:
            return
        previous = self.nmt_state
        if state != "OPERATIONAL":
            self._invalidate(state)
            return
        self.nmt_state = state
        self._last_heartbeat = monotonic()
        self.async_update_listeners()
        if previous != state:
            # Unlike a push-only coordinator, this has an actual SDO reader.
            await self.async_request_refresh()

    def async_set_outputs(self, payload: bytes | str) -> None:
        """Ignore unsolicited/stale feedback until a live Operational heartbeat."""
        if not self.heartbeat_available:
            return
        if isinstance(payload, str):
            payload = payload.encode("latin-1")
        if len(payload) != self.output_count or any(
            value not in (0, 1) for value in payload
        ):
            _LOGGER.debug(
                "Ignoring invalid node %s output TPDO: %r", self.node_id, payload
            )
            return
        self._last_tpdo = monotonic()
        self._feedback_version += 1
        self.async_set_updated_data(
            {
                key: bool(payload[subindex - 1]) != self.active_low
                for key, subindex in self.outputs.items()
            }
        )

    async def _async_update_data(self) -> dict[str, bool | None]:
        if not self.heartbeat_available:
            return dict.fromkeys(self.outputs, None)
        if (
            self._last_tpdo is not None
            and monotonic() - self._last_tpdo < OUTPUT_POLL_INTERVAL
        ):
            return dict(self.data)

        version = self._feedback_version
        data = dict.fromkeys(self.outputs, None)
        for key, subindex in self.outputs.items():
            try:
                payload = await _read_sdo(
                    self.session,
                    f"{self.api_base}/sdo",
                    params={
                        "node": self.node_id,
                        "index": "2102",
                        "subindex": str(subindex),
                    },
                    timeout=15,
                )
                if len(payload) != 1 or payload[0] not in (0, 1):
                    raise ValueError(f"invalid output SDO: {payload.hex()}")
                data[key] = bool(payload[0]) != self.active_low
            except (aiohttp.ClientError, TimeoutError, ValueError) as err:
                _LOGGER.debug(
                    "Node %s output %s read failed: %s", self.node_id, subindex, err
                )
            # Do not resurrect data after disconnect, or overwrite newer TPDOs.
            if version != self._feedback_version or not self.heartbeat_available:
                return dict(self.data)
        return data

    async def async_set_output(self, key: str, enabled: bool) -> None:
        """Write only this subindex; concurrent commands cannot clobber peers."""
        if key not in self.outputs:
            raise HomeAssistantError(f"Unsupported I/O output: {key}")
        if not self.heartbeat_available:
            raise HomeAssistantError(
                f"Node {self.node_id} has no live Operational heartbeat"
            )
        try:
            await _write_sdo(
                self.session,
                f"{self.api_base}/sdo",
                params={
                    "node": self.node_id,
                    "index": "2102",
                    "subindex": str(self.outputs[key]),
                },
                value=enabled != self.active_low,
            )
        except (aiohttp.ClientError, TimeoutError) as err:
            raise HomeAssistantError(
                f"Failed to command node {self.node_id} output: {err}"
            ) from err
        # No optimistic state: switches follow TPDO, or SDO on hardware without it.
        self._last_tpdo = None
        self.async_request_fast_refresh()


class GardenaValveCoordinator(OutputCoordinator):
    """Track the relay outputs and command the four used zones on node 11."""

    def __init__(self, hass: HomeAssistant, session: aiohttp.ClientSession) -> None:
        super().__init__(
            hass,
            session,
            name="Gardena relay valve states",
            node_id=RELAY_NODE_ID,
            outputs={
                key: int(subindex) for key, (_, subindex) in GARDENA_VALVES.items()
            },
            output_count=6,
        )

    async def async_set_valve(self, key: str, opened: bool) -> None:
        await self.async_set_output(key, opened)


class IOModuleCoordinator(OutputCoordinator):
    """Track and command node 13's active-low outputs."""

    def __init__(self, hass: HomeAssistant, session: aiohttp.ClientSession) -> None:
        super().__init__(
            hass,
            session,
            name="I/O module outputs",
            node_id="D",
            outputs={key: output_index for key, (_, _, output_index) in IO_OUTPUTS.items()},
            output_count=8,
            active_low=True,
        )
