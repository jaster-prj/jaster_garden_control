"""Scheduled garden irrigation and its user-configurable controls."""

import asyncio
import logging
from collections.abc import Callable

from homeassistant.components.number import NumberEntity
from homeassistant.components.sensor import SensorEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.event import async_call_later, async_track_time_change
from homeassistant.helpers.storage import Store

from .const import (
    CISTERN_WATERING_MIN_LITERS,
    CISTERN_WATERING_MIN_LITERS_MAX,
    CISTERN_WATERING_MIN_LITERS_MIN,
    DOMAIN,
)
from .coordinator import (
    GARDENA_VALVES,
    GardenaValveCoordinator,
    IOModuleCoordinator,
    WaterValveCoordinator,
)

_LOGGER = logging.getLogger(__name__)
MINIMUM_OPTION = "irrigation_minimum_cistern_liters"
NIGHT_OPTION = "irrigation_night_enabled"
INITIAL_STALE_DAYS = 3
BED_RUN_SECONDS = 20 * 60
LAWN_RUN_SECONDS = 5 * 60
BED_KEYS = ("flowerbed_1_watering", "flowerbed_2_watering")
ALL_ZONES = tuple(GARDENA_VALVES)
SAFETY_LIMITS = {
    "flowerbed_1_watering": 30 * 60,
    "lawn_watering": 20 * 60,
}


class IrrigationController:
    """Run the 04:00 schedule and enforce bounded, sequential valve operation."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        relay: GardenaValveCoordinator,
        distributor: WaterValveCoordinator,
        io_module: IOModuleCoordinator,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.relay = relay
        self.distributor = distributor
        self.io_module = io_module
        self.store: Store[dict[str, int]] = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.irrigation")
        self.stale_days = INITIAL_STALE_DAYS
        self._run_lock = asyncio.Lock()
        self._unsubscribers: list = []
        self._entities: list[SensorEntity] = []
        self._zone_safety: dict[str, Callable[[], None]] = {}
        self._relay_unsubscribe = None
        self.minimum_liters = self._read_minimum()
        self.night_enabled = bool(entry.options.get(NIGHT_OPTION, True))

    async def async_start(self) -> None:
        stored = await self.store.async_load()
        if stored and isinstance(stored.get("stale_days"), int):
            self.stale_days = max(0, min(INITIAL_STALE_DAYS, stored["stale_days"]))
        self._relay_unsubscribe = self.relay.async_add_listener(self._relay_updated)
        self._relay_updated()
        self._unsubscribers.append(
            async_track_time_change(
                self.hass, self._midnight, hour=0, minute=0, second=0
            )
        )
        self._unsubscribers.append(
            async_track_time_change(
                self.hass, self._scheduled_run, hour=4, minute=0, second=0
            )
        )

    async def async_stop(self) -> None:
        for unsubscribe in self._unsubscribers:
            unsubscribe()
        self._unsubscribers.clear()
        if self._relay_unsubscribe is not None:
            self._relay_unsubscribe()
            self._relay_unsubscribe = None
        for cancel in self._zone_safety.values():
            cancel()
        self._zone_safety.clear()
        if self._run_lock.locked():
            await self.async_stop_all()

    @callback
    def _relay_updated(self) -> None:
        for zone in ALL_ZONES:
            active = self.relay.data.get(zone) is True
            if not active:
                cancel = self._zone_safety.pop(zone, None)
                if cancel:
                    cancel()
                continue
            if zone in SAFETY_LIMITS and zone not in self._zone_safety:
                self._zone_safety[zone] = async_call_later(
                    self.hass,
                    SAFETY_LIMITS[zone],
                    lambda _now, key=zone: self.hass.async_create_task(
                        self._safety_shutdown(key)
                    ),
                )

    async def _safety_shutdown(self, zone: str) -> None:
        self._zone_safety.pop(zone, None)
        _LOGGER.error("Irrigation safety limit reached; turning off %s", zone)
        try:
            await self.relay.async_set_valve(zone, False)
        except HomeAssistantError as err:
            _LOGGER.error("Could not enforce irrigation safety limit for %s: %s", zone, err)
        if not any(self.relay.data.get(key) is True for key in ALL_ZONES if key != zone):
            for source in ("cistern_water", "home_supplied_water"):
                try:
                    await self.distributor.async_set_valve(source, False)
                except HomeAssistantError:
                    pass
            try:
                await self.io_module.async_set_output("water_distribution_power", False)
            except HomeAssistantError:
                pass

    @callback
    def add_entity(self, entity: SensorEntity) -> None:
        self._entities.append(entity)

    @callback
    def _notify(self) -> None:
        for entity in self._entities:
            entity.async_write_ha_state()

    def _read_minimum(self) -> float:
        try:
            value = float(self.entry.options.get(MINIMUM_OPTION, CISTERN_WATERING_MIN_LITERS))
        except (TypeError, ValueError):
            return CISTERN_WATERING_MIN_LITERS
        return min(CISTERN_WATERING_MIN_LITERS_MAX, max(CISTERN_WATERING_MIN_LITERS_MIN, value))

    async def async_set_minimum(self, value: float) -> None:
        if not CISTERN_WATERING_MIN_LITERS_MIN <= value <= CISTERN_WATERING_MIN_LITERS_MAX:
            raise HomeAssistantError("Cistern watering minimum must be between 0 and 10000 L")
        self.minimum_liters = float(value)
        self.hass.config_entries.async_update_entry(
            self.entry, options={**self.entry.options, MINIMUM_OPTION: self.minimum_liters}
        )

    async def async_set_night_enabled(self, enabled: bool) -> None:
        self.night_enabled = enabled
        self.hass.config_entries.async_update_entry(
            self.entry, options={**self.entry.options, NIGHT_OPTION: enabled}
        )

    async def _midnight(self, _now) -> None:
        if self.stale_days > 0:
            self.stale_days -= 1
            await self._save_stale_days()

    async def _scheduled_run(self, _now) -> None:
        if not self.night_enabled:
            return
        if any(self.relay.data.get(zone) is True for zone in ALL_ZONES):
            _LOGGER.warning("Skipping scheduled watering: a relay zone is already active")
            return
        if self._run_lock.locked():
            _LOGGER.warning("Skipping scheduled watering: a watering run is already active")
            return
        async with self._run_lock:
            try:
                for zone in BED_KEYS:
                    await self._water(zone, BED_RUN_SECONDS)
                if self.stale_days == 0 and self._cistern_is_sufficient():
                    if await self._water("lawn_watering", LAWN_RUN_SECONDS):
                        self.stale_days = INITIAL_STALE_DAYS
                        await self._save_stale_days()
            except (HomeAssistantError, asyncio.TimeoutError) as err:
                _LOGGER.error("Scheduled watering stopped safely: %s", err)
            finally:
                await self.async_stop_all()

    def _cistern_is_sufficient(self) -> bool:
        unique_id = f"jaster_garden_control_12_cistern_ultrasonic_volume"
        entity_id = er.async_get(self.hass).async_get_entity_id("sensor", DOMAIN, unique_id)
        state = self.hass.states.get(entity_id) if entity_id else None
        try:
            return state is not None and float(state.state) > self.minimum_liters
        except (TypeError, ValueError):
            return False

    async def _water(self, zone: str, duration: int) -> bool:
        if self.relay.nmt_state != "OPERATIONAL" or not self.relay.heartbeat_available:
            raise HomeAssistantError("Relay module is unavailable")
        if self.distributor.nmt_state != "OPERATIONAL":
            raise HomeAssistantError("Water distributor is unavailable")
        if self.io_module.nmt_state != "OPERATIONAL" or not self.io_module.heartbeat_available:
            raise HomeAssistantError("I/O module is unavailable")

        # Cistern water is preferred when it is above the configured reserve;
        # otherwise the flowerbeds can use mains water. Lawn watering is skipped.
        use_cistern = self._cistern_is_sufficient()
        if zone == "lawn_watering" and not use_cistern:
            return False
        await self.io_module.async_set_output("water_distribution_power", True)
        await asyncio.sleep(10)
        if not self.io_module.heartbeat_available:
            raise HomeAssistantError("I/O module heartbeat expired while enabling water supply")
        await self.distributor.async_set_valve("cistern_water", False)
        await self.distributor.async_set_valve("home_supplied_water", False)
        await self.distributor.async_set_valve(
            "cistern_water" if use_cistern else "home_supplied_water", True
        )
        await self.relay.async_set_valve(zone, True)
        try:
            await asyncio.sleep(duration)
        finally:
            await self.relay.async_set_valve(zone, False)
        return True

    async def async_stop_all(self) -> None:
        """Best-effort fail-safe shutoff for all irrigation outputs and supplies."""
        for zone in ALL_ZONES:
            try:
                await self.relay.async_set_valve(zone, False)
            except HomeAssistantError:
                _LOGGER.warning("Could not close irrigation zone %s", zone)
        for source in ("cistern_water", "home_supplied_water"):
            try:
                await self.distributor.async_set_valve(source, False)
            except HomeAssistantError:
                _LOGGER.warning("Could not close water source %s", source)
        try:
            await self.io_module.async_set_output("water_distribution_power", False)
        except HomeAssistantError:
            _LOGGER.warning("Could not disable water supply power")

    async def _save_stale_days(self) -> None:
        await self.store.async_save({"stale_days": self.stale_days})
        self._notify()


class IrrigationNightSwitch(SwitchEntity):
    """Enable or disable the automatic 04:00 irrigation sequence."""

    _attr_has_entity_name = True
    _attr_name = "Night watering"
    _attr_icon = "mdi:water-clock"

    def __init__(self, controller: IrrigationController) -> None:
        self.controller = controller
        self._attr_unique_id = f"{DOMAIN}_{controller.entry.entry_id}_night_watering"
        self._attr_device_info = _device_info()

    @property
    def is_on(self) -> bool:
        return self.controller.night_enabled

    async def async_turn_on(self, **kwargs) -> None:
        await self.controller.async_set_night_enabled(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self.controller.async_set_night_enabled(False)


class IrrigationMinimumNumber(NumberEntity):
    """Minimum cistern volume required for lawn watering."""

    _attr_has_entity_name = True
    _attr_name = "Minimum cistern volume for lawn"
    _attr_native_unit_of_measurement = "L"
    _attr_native_min_value = CISTERN_WATERING_MIN_LITERS_MIN
    _attr_native_max_value = CISTERN_WATERING_MIN_LITERS_MAX
    _attr_native_step = 10
    _attr_mode = "box"
    _attr_icon = "mdi:water-check"

    def __init__(self, controller: IrrigationController) -> None:
        self.controller = controller
        self._attr_unique_id = f"{DOMAIN}_{controller.entry.entry_id}_irrigation_minimum_liters"
        self._attr_native_value = controller.minimum_liters
        self._attr_device_info = _device_info()

    async def async_set_native_value(self, value: float) -> None:
        await self.controller.async_set_minimum(float(value))
        self._attr_native_value = float(value)
        self.async_write_ha_state()


class IrrigationStaleSensor(SensorEntity):
    """Days remaining until the next lawn-watering opportunity."""

    _attr_has_entity_name = True
    _attr_name = "Lawn watering days remaining"
    _attr_icon = "mdi:calendar-clock"

    def __init__(self, controller: IrrigationController) -> None:
        self.controller = controller
        self._attr_unique_id = f"{DOMAIN}_{controller.entry.entry_id}_lawn_watering_days_remaining"
        self._attr_native_value = controller.stale_days
        self._attr_native_unit_of_measurement = "d"
        self._attr_device_info = _device_info()

    @property
    def native_value(self) -> int:
        return self.controller.stale_days


def _device_info() -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, "irrigation")},
        name="Garden irrigation",
        manufacturer="Jaster Products",
        model="Irrigation controller",
    )
