"""CANopen pump enable controls for the pool module."""

import logging

import aiohttp
from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, entity_unique_id
from .coordinator import (
    GARDENA_VALVES,
    POOL_CONTROL_OBJECTS,
    POOL_NODE_ID,
    GardenaValveCoordinator,
    IO_OUTPUTS,
    IOModuleCoordinator,
    PoolSDOCoordinator,
    CisternControlCoordinator,
    WaterValveCoordinator,
)
from .irrigation import IrrigationNightSwitch

_LOGGER = logging.getLogger(__name__)

CISTERN_SENSOR_SWITCHES = {
    "pressure_sensor_enable": ("Pressure sensor", "mdi:gauge"),
    "ultrasonic_sensor_enable": ("Ultrasonic sensor", "mdi:arrow-expand-vertical"),
    "temperature_sensor_enable": ("Temperature sensors", "mdi:thermometer"),
}

PUMP_CONTROLS = {
    "sensor_enable": ("Sensor measurements", "mdi:water-thermometer"),
    "pool_pump_enable": ("Water pump", "mdi:pump"),
    "peristaltic_pump_1": ("Peristaltic pump 1", "mdi:water-pump"),
    "peristaltic_pump_2": ("Peristaltic pump 2", "mdi:water-pump"),
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create switches for the three pool pump enable flags."""
    registry = er.async_get(hass)
    for obsolete_unique_id in (
        "jaster_garden_control_13_water_supply_230v",
        "jaster_garden_control_13_water_distribution_power",
    ):
        obsolete_entity_id = registry.async_get_entity_id(
            "switch", DOMAIN, obsolete_unique_id
        )
        if obsolete_entity_id is not None:
            registry.async_remove(obsolete_entity_id)

    coordinator: PoolSDOCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    async_add_entities(
        PoolPumpSwitch(hass, entry.entry_id, coordinator, key, name, icon)
        for key, (name, icon) in PUMP_CONTROLS.items()
    )
    cistern: CisternControlCoordinator = hass.data[DOMAIN][entry.entry_id][
        "cistern_coordinator"
    ]
    async_add_entities(
        CisternSensorSwitch(entry.entry_id, cistern, key, name, icon)
        for key, (name, icon) in CISTERN_SENSOR_SWITCHES.items()
    )
    distributor: WaterValveCoordinator = hass.data[DOMAIN][entry.entry_id][
        "valve_coordinator"
    ]
    async_add_entities([WaterDistributorSensorSwitch(entry.entry_id, distributor)])
    relay: GardenaValveCoordinator = hass.data[DOMAIN][entry.entry_id][
        "relay_coordinator"
    ]
    async_add_entities(
        GardenaValveSwitch(entry.entry_id, relay, key, name)
        for key, (name, _) in GARDENA_VALVES.items()
    )
    io_module: IOModuleCoordinator = hass.data[DOMAIN][entry.entry_id][
        "io_coordinator"
    ]
    async_add_entities(
        IOModuleOutputSwitch(entry.entry_id, io_module, key, name, icon)
        for key, (name, icon, _output_index) in IO_OUTPUTS.items()
    )
    async_add_entities(
        [IrrigationNightSwitch(hass.data[DOMAIN][entry.entry_id]["irrigation"])]
    )


class CisternSensorSwitch(
    CoordinatorEntity[CisternControlCoordinator], SwitchEntity
):
    """Enable or disable one cistern sensor through its CANopen OD flag."""

    _attr_has_entity_name = True

    def __init__(
        self,
        entry_id: str,
        coordinator: CisternControlCoordinator,
        key: str,
        name: str,
        icon: str,
    ) -> None:
        super().__init__(coordinator)
        self._key = key
        self._attr_unique_id = entity_unique_id(entry_id, f"node_12_{key}")
        self._attr_name = name
        self._attr_icon = icon
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry_id}_node-12")},
            name="Cistern module",
            manufacturer="Jaster Products",
            model="Gartennode cistern",
        )

    @property
    def is_on(self) -> bool | None:
        return self.coordinator.data.get(self._key)

    @property
    def available(self) -> bool:
        return (
            super().available
            and self.coordinator.nmt_state == "OPERATIONAL"
            and self.is_on is not None
        )

    async def async_turn_on(self, **kwargs: object) -> None:
        await self.coordinator.async_set_sensor_enabled(self._key, True)

    async def async_turn_off(self, **kwargs: object) -> None:
        await self.coordinator.async_set_sensor_enabled(self._key, False)


class PoolPumpSwitch(CoordinatorEntity[PoolSDOCoordinator], SwitchEntity):
    """A read-from-SDO, write-to-SDO pump enable switch."""

    _attr_has_entity_name = True

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        coordinator: PoolSDOCoordinator,
        key: str,
        name: str,
        icon: str,
    ) -> None:
        super().__init__(coordinator)
        self.hass = hass
        self._key = key
        self._attr_unique_id = entity_unique_id(entry_id, f"node_9_{key}")
        self._attr_name = name
        self._attr_icon = icon
        self._session = async_get_clientsession(hass)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry_id}_node-9")},
            name="Pool module",
            manufacturer="Jaster Products",
            model="Gartennode pool",
        )

    @property
    def is_on(self) -> bool | None:
        """Report the latest value read from the object dictionary."""
        return self.coordinator.data.get(self._key)

    @property
    def available(self) -> bool:
        """Only allow a control when its value is being polled successfully."""
        return (
            self.coordinator.nmt_state == "OPERATIONAL"
            and self.coordinator.data.get(self._key) is not None
        )

    async def async_turn_on(self, **kwargs: object) -> None:
        """Enable the selected pump."""
        await self._async_write(True)

    async def async_turn_off(self, **kwargs: object) -> None:
        """Disable the selected pump."""
        await self._async_write(False)

    async def _async_write(self, enabled: bool) -> None:
        if self.coordinator.nmt_state != "OPERATIONAL":
            raise HomeAssistantError("Pool node 9 is not Operational")
        index, subindex = POOL_CONTROL_OBJECTS[self._key]
        try:
            async with self._session.post(
                f"{self.coordinator.api_base}/sdo",
                params={
                    "node": str(POOL_NODE_ID),
                    "index": index,
                    "subindex": subindex,
                },
                data="01" if enabled else "00",
                headers={"Content-Type": "text/plain"},
                timeout=aiohttp.ClientTimeout(total=3),
            ) as response:
                response.raise_for_status()
        except (aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.error("SDO write %s:%s failed: %s", index, subindex, err)
            raise HomeAssistantError(
                f"CANopen SDO write to 0x{index}:{subindex} failed: {err}"
            ) from err
        self.coordinator.async_request_fast_refresh(self._key)


class WaterDistributorSensorSwitch(
    CoordinatorEntity[WaterValveCoordinator], SwitchEntity
):
    """Enable/disable Hall sensor measurements through CANopen SDO."""

    _attr_has_entity_name = True
    _attr_name = "Sensor measurements"
    _attr_icon = "mdi:magnet"

    def __init__(self, entry_id: str, coordinator: WaterValveCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = entity_unique_id(
            entry_id, "node_14_sensor_measurements_enabled"
        )
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry_id}_node-14")},
            name="Water distributor",
            manufacturer="Jaster Products",
            model="Gartennode water distributor",
        )

    @property
    def is_on(self) -> bool | None:
        return self.coordinator.data.get("sensor_measurements_enabled")

    @property
    def available(self) -> bool:
        return (
            super().available
            and self.coordinator.nmt_state == "OPERATIONAL"
            and self.is_on is not None
        )

    async def async_turn_on(self, **kwargs: object) -> None:
        await self.coordinator.async_set_sensor_measurements(True)

    async def async_turn_off(self, **kwargs: object) -> None:
        await self.coordinator.async_set_sensor_measurements(False)


class GardenaValveSwitch(CoordinatorEntity[GardenaValveCoordinator], SwitchEntity):
    """Per-output SDO control for one of the relay module's zone valves."""

    _attr_has_entity_name = True

    def __init__(
        self,
        entry_id: str,
        coordinator: GardenaValveCoordinator,
        key: str,
        name: str,
    ) -> None:
        super().__init__(coordinator)
        self._key = key
        self._attr_unique_id = entity_unique_id(entry_id, f"node_11_{key}")
        self._attr_name = name
        self._attr_icon = "mdi:valve"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry_id}_node-11")},
            name="Relais module",
            manufacturer="Jaster Products",
            model="Gartennode relay module",
        )

    @property
    def is_on(self) -> bool | None:
        """Return the latest relay output read from the module."""
        return self.coordinator.data.get(self._key)

    @property
    def available(self) -> bool:
        """Only show a usable control while node 11 reports Operational."""
        return (
            super().available
            and self.coordinator.heartbeat_available
            and self.is_on is not None
        )

    async def async_turn_on(self, **kwargs: object) -> None:
        await self.coordinator.async_set_valve(self._key, True)

    async def async_turn_off(self, **kwargs: object) -> None:
        await self.coordinator.async_set_valve(self._key, False)


class IOModuleOutputSwitch(CoordinatorEntity[IOModuleCoordinator], SwitchEntity):
    """Control one active-low output on the I/O module."""

    _attr_has_entity_name = True

    def __init__(
        self,
        entry_id: str,
        coordinator: IOModuleCoordinator,
        key: str,
        name: str,
        icon: str,
    ) -> None:
        super().__init__(coordinator)
        self._key = key
        self._attr_unique_id = entity_unique_id(entry_id, f"node_13_{key}")
        self._attr_name = name
        self._attr_icon = icon
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry_id}_node-13")},
            name="I/O module",
            manufacturer="Jaster Products",
            model="Gartennode I/O module",
        )

    @property
    def is_on(self) -> bool | None:
        return self.coordinator.data.get(self._key)

    @property
    def available(self) -> bool:
        return (
            super().available
            and self.coordinator.heartbeat_available
            and self.is_on is not None
        )

    async def async_turn_on(self, **kwargs: object) -> None:
        await self.coordinator.async_set_output(self._key, True)

    async def async_turn_off(self, **kwargs: object) -> None:
        await self.coordinator.async_set_output(self._key, False)
