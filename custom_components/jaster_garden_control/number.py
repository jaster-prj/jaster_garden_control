"""Home Assistant control entities for cistern geometry."""

from homeassistant.components.number import NumberEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfLength
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    CISTERN_DIAMETER_MAX_MM,
    CISTERN_DIAMETER_MIN_MM,
    CISTERN_DIAMETER_STEP_MM,
    DEFAULT_CISTERN_DIAMETER_MM,
    DOMAIN,
    PH_AVERAGE_BUFFER_DEFAULT,
    PH_AVERAGE_BUFFER_MAX,
    PH_AVERAGE_BUFFER_MIN,
    PH_AVERAGE_BUFFER_OPTION,
    entity_unique_id,
)
from .irrigation import (
    SAFETY_DEFAULT_MINUTES,
    IrrigationMinimumNumber,
    IrrigationSafetyTimeoutNumber,
)

DIAMETER_OPTION = "cistern_diameter_mm"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add the editable cistern-diameter control."""
    controller = hass.data[DOMAIN][entry.entry_id]["irrigation"]
    async_add_entities(
        [
            CisternDiameterNumber(hass, entry),
            PoolPHAverageBufferNumber(hass, entry),
            IrrigationMinimumNumber(controller),
            *(
                IrrigationSafetyTimeoutNumber(controller, zone)
                for zone in SAFETY_DEFAULT_MINUTES
            ),
        ]
    )


class PoolPHAverageBufferNumber(NumberEntity):
    """Configure how many recent pH TPDO values are averaged."""

    _attr_has_entity_name = True
    _attr_name = "pH average buffer size"
    _attr_native_min_value = PH_AVERAGE_BUFFER_MIN
    _attr_native_max_value = PH_AVERAGE_BUFFER_MAX
    _attr_native_step = 1
    _attr_mode = "box"
    _attr_icon = "mdi:counter"

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self._entry = entry
        self._attr_unique_id = entity_unique_id(
            entry.entry_id, "node_9_pool_ph_average_buffer"
        )
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.entry_id}_node-9")},
            name="Pool module",
            manufacturer="Jaster Products",
            model="Gartennode pool",
        )
        self._attr_native_value = self._buffer_count()

    def _buffer_count(self) -> int:
        try:
            count = int(
                self._entry.options.get(
                    PH_AVERAGE_BUFFER_OPTION, PH_AVERAGE_BUFFER_DEFAULT
                )
            )
        except (TypeError, ValueError):
            return PH_AVERAGE_BUFFER_DEFAULT
        return min(PH_AVERAGE_BUFFER_MAX, max(PH_AVERAGE_BUFFER_MIN, count))

    async def async_set_native_value(self, value: float) -> None:
        """Store the pH averaging window in this integration entry's options."""
        count = int(value)
        if not PH_AVERAGE_BUFFER_MIN <= count <= PH_AVERAGE_BUFFER_MAX:
            raise HomeAssistantError(
                "pH average buffer size must be between 1 and 100"
            )
        self.hass.config_entries.async_update_entry(
            self._entry,
            options={
                **self._entry.options,
                PH_AVERAGE_BUFFER_OPTION: count,
            },
        )
        self._attr_native_value = count
        self.async_write_ha_state()


class CisternDiameterNumber(NumberEntity):
    """Persist the cistern diameter used by both volume estimates."""

    _attr_has_entity_name = True
    _attr_name = "Cistern diameter"
    _attr_native_unit_of_measurement = UnitOfLength.MILLIMETERS
    _attr_native_min_value = CISTERN_DIAMETER_MIN_MM
    _attr_native_max_value = CISTERN_DIAMETER_MAX_MM
    _attr_native_step = CISTERN_DIAMETER_STEP_MM
    _attr_mode = "box"
    _attr_icon = "mdi:diameter-outline"

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self._entry = entry
        self._attr_unique_id = entity_unique_id(entry.entry_id, "cistern_diameter")
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.entry_id}_node-12")},
            name="Cistern module",
            manufacturer="Jaster Products",
            model="Gartennode cistern",
        )
        self._attr_native_value = self._diameter_from_options(entry)

    @staticmethod
    def _diameter_from_options(entry: ConfigEntry) -> float:
        try:
            diameter = float(entry.options.get(DIAMETER_OPTION, DEFAULT_CISTERN_DIAMETER_MM))
        except (TypeError, ValueError):
            return DEFAULT_CISTERN_DIAMETER_MM
        if not CISTERN_DIAMETER_MIN_MM <= diameter <= CISTERN_DIAMETER_MAX_MM:
            return DEFAULT_CISTERN_DIAMETER_MM
        return diameter

    async def async_set_native_value(self, value: float) -> None:
        """Store the diameter in integration options, without writing CANopen."""
        diameter = float(value)
        if not CISTERN_DIAMETER_MIN_MM <= diameter <= CISTERN_DIAMETER_MAX_MM:
            raise HomeAssistantError("Cistern diameter must be between 100 and 10000 mm")
        options = {**self._entry.options, DIAMETER_OPTION: diameter}
        self.hass.config_entries.async_update_entry(self._entry, options=options)
        self._attr_native_value = diameter
        self.async_write_ha_state()
