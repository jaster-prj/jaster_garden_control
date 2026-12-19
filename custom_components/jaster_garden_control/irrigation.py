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
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_change,
)
from homeassistant.helpers.storage import Store

from .const import (
    CISTERN_WATERING_MIN_LITERS,
    CISTERN_WATERING_MIN_LITERS_MAX,
    CISTERN_WATERING_MIN_LITERS_MIN,
    DOMAIN,
    entity_unique_id,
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
SAFETY_DEFAULT_MINUTES = {
    "flowerbed_1_watering": 30,
    "flowerbed_2_watering": 30,
    "lawn_watering": 20,
}
SAFETY_MINUTES_MIN = 1
SAFETY_MINUTES_MAX = 180
SAFETY_NAMES = {
    "flowerbed_1_watering": "Flowerbed 1 safety timeout",
    "flowerbed_2_watering": "Flowerbed 2 safety timeout",
    "lawn_watering": "Lawn safety timeout",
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
        self._zone_safety_started: dict[str, float] = {}
        self._zone_safety_expired: set[str] = set()
        self._relay_unsubscribe = None
        self.minimum_liters = self._read_minimum()
        self.night_enabled = bool(entry.options.get(NIGHT_OPTION, True))
        self.safety_minutes = {
            zone: self._read_safety_minutes(zone) for zone in SAFETY_DEFAULT_MINUTES
        }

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
        self._zone_safety_started.clear()
        self._zone_safety_expired.clear()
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
                self._zone_safety_started.pop(zone, None)
                self._zone_safety_expired.discard(zone)
                continue
            if zone in self.safety_minutes and zone not in self._zone_safety_expired:
                loop = asyncio.get_running_loop()
                started = self._zone_safety_started.setdefault(zone, loop.time())
                if zone not in self._zone_safety:
                    remaining = max(
                        0,
                        self.safety_minutes[zone] * 60 - (loop.time() - started),
                    )
                    self._zone_safety[zone] = async_call_later(
                        self.hass,
                        remaining,
                        lambda _now, key=zone: self.hass.async_create_task(
                            self._safety_shutdown(key)
                        ),
                    )

    async def _safety_shutdown(self, zone: str) -> None:
        self._zone_safety.pop(zone, None)
        self._zone_safety_started.pop(zone, None)
        self._zone_safety_expired.add(zone)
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
                await self.io_module.async_set_output("cistern_pump", False)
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

    def _read_safety_minutes(self, zone: str) -> int:
        option = f"irrigation_safety_minutes_{zone}"
        try:
            value = int(self.entry.options.get(option, SAFETY_DEFAULT_MINUTES[zone]))
        except (TypeError, ValueError):
            return SAFETY_DEFAULT_MINUTES[zone]
        return min(SAFETY_MINUTES_MAX, max(SAFETY_MINUTES_MIN, value))

    async def async_set_safety_minutes(self, zone: str, value: int) -> None:
        if zone not in SAFETY_DEFAULT_MINUTES:
            raise HomeAssistantError(f"Unknown irrigation safety zone: {zone}")
        if not SAFETY_MINUTES_MIN <= value <= SAFETY_MINUTES_MAX:
            raise HomeAssistantError(
                f"Irrigation safety timeout must be between "
                f"{SAFETY_MINUTES_MIN} and {SAFETY_MINUTES_MAX} minutes"
            )
        self.safety_minutes[zone] = int(value)
        option = f"irrigation_safety_minutes_{zone}"
        self.hass.config_entries.async_update_entry(
            self.entry, options={**self.entry.options, option: int(value)}
        )
        if zone in self._zone_safety:
            self._zone_safety.pop(zone)()
            started = self._zone_safety_started.get(zone, asyncio.get_running_loop().time())
            remaining = max(0, int(value) * 60 - (asyncio.get_running_loop().time() - started))
            self._zone_safety[zone] = async_call_later(
                self.hass,
                remaining,
                lambda _now, key=zone: self.hass.async_create_task(
                    self._safety_shutdown(key)
                ),
            )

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
        entity_id = self._cistern_volume_entity_id()
        state = self.hass.states.get(entity_id) if entity_id else None
        try:
            return state is not None and float(state.state) > self.minimum_liters
        except (TypeError, ValueError):
            return False

    def _cistern_volume_entity_id(self) -> str | None:
        unique_id = entity_unique_id(
            self.entry.entry_id, "node_12_cistern_ultrasonic_volume"
        )
        return er.async_get(self.hass).async_get_entity_id("sensor", DOMAIN, unique_id)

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
        await self.io_module.async_set_output("cistern_pump", True)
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
            if zone == "lawn_watering":
                return await self._wait_for_lawn_or_low_cistern(duration)
            await asyncio.sleep(duration)
            return True
        finally:
            await self.relay.async_set_valve(zone, False)

    async def _wait_for_lawn_or_low_cistern(self, duration: int) -> bool:
        """Finish lawn watering early when cistern volume reaches its reserve."""
        entity_id = self._cistern_volume_entity_id()
        if entity_id is None or not self._cistern_is_sufficient():
            _LOGGER.info("Stopping lawn watering because cistern volume is below minimum")
            return False

        low_cistern = asyncio.Event()

        @callback
        def _volume_changed(_event) -> None:
            if not self._cistern_is_sufficient():
                low_cistern.set()

        unsubscribe = async_track_state_change_event(
            self.hass, [entity_id], _volume_changed
        )
        try:
            # Recheck after registering the listener to avoid missing a sensor
            # update between the initial check and listener installation.
            if not self._cistern_is_sufficient():
                return False
            try:
                await asyncio.wait_for(low_cistern.wait(), timeout=duration)
            except TimeoutError:
                return True
            _LOGGER.info(
                "Stopping lawn watering because cistern volume fell below %.0f L",
                self.minimum_liters,
            )
            return False
        finally:
            unsubscribe()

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
            await self.io_module.async_set_output("cistern_pump", False)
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
        self._attr_unique_id = entity_unique_id(
            controller.entry.entry_id, "night_watering"
        )
        self._attr_device_info = _device_info(controller.entry.entry_id)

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
        self._attr_unique_id = entity_unique_id(
            controller.entry.entry_id, "irrigation_minimum_liters"
        )
        self._attr_native_value = controller.minimum_liters
        self._attr_device_info = _device_info(controller.entry.entry_id)

    async def async_set_native_value(self, value: float) -> None:
        await self.controller.async_set_minimum(float(value))
        self._attr_native_value = float(value)
        self.async_write_ha_state()


class IrrigationSafetyTimeoutNumber(NumberEntity):
    """Editable maximum on-time for an irrigation zone."""

    _attr_has_entity_name = True
    _attr_native_unit_of_measurement = "min"
    _attr_native_min_value = SAFETY_MINUTES_MIN
    _attr_native_max_value = SAFETY_MINUTES_MAX
    _attr_native_step = 1
    _attr_mode = "box"
    _attr_icon = "mdi:timer-alert"

    def __init__(self, controller: IrrigationController, zone: str) -> None:
        self.controller = controller
        self.zone = zone
        self._attr_name = SAFETY_NAMES[zone]
        self._attr_unique_id = entity_unique_id(
            controller.entry.entry_id, f"{zone}_safety_timeout"
        )
        self._attr_native_value = controller.safety_minutes[zone]
        self._attr_device_info = _device_info(controller.entry.entry_id)

    async def async_set_native_value(self, value: float) -> None:
        minutes = int(value)
        await self.controller.async_set_safety_minutes(self.zone, minutes)
        self._attr_native_value = minutes
        self.async_write_ha_state()


class IrrigationStaleSensor(SensorEntity):
    """Days remaining until the next lawn-watering opportunity."""

    _attr_has_entity_name = True
    _attr_name = "Lawn watering days remaining"
    _attr_icon = "mdi:calendar-clock"

    def __init__(self, controller: IrrigationController) -> None:
        self.controller = controller
        self._attr_unique_id = entity_unique_id(
            controller.entry.entry_id, "lawn_watering_days_remaining"
        )
        self._attr_native_value = controller.stale_days
        self._attr_native_unit_of_measurement = "d"
        self._attr_device_info = _device_info(controller.entry.entry_id)

    @property
    def native_value(self) -> int:
        return self.controller.stale_days


def _device_info(entry_id: str) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, f"{entry_id}_irrigation")},
        name="Garden irrigation",
        manufacturer="Jaster Products",
        model="Irrigation controller",
    )
