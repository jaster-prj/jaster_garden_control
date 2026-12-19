"""Hall sensor inputs for the water distributor, read through CANopen SDO."""

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, entity_unique_id
from .coordinator import WaterValveCoordinator

HALL_SENSORS = {
    "hall_sensor_house": "House valve Hall sensor",
    "hall_sensor_cistern": "Cistern valve Hall sensor",
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create binary sensors for both SDO-polled Hall inputs."""
    coordinator: WaterValveCoordinator = hass.data[DOMAIN][entry.entry_id][
        "valve_coordinator"
    ]
    async_add_entities(
        WaterDistributorHallSensor(entry.entry_id, coordinator, key, name)
        for key, name in HALL_SENSORS.items()
    )


class WaterDistributorHallSensor(
    CoordinatorEntity[WaterValveCoordinator], BinarySensorEntity
):
    """A Hall input where ON means high/released and OFF means grounded."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:magnet"

    def __init__(
        self, entry_id: str, coordinator: WaterValveCoordinator, key: str, name: str
    ) -> None:
        super().__init__(coordinator)
        self._key = key
        self._attr_unique_id = entity_unique_id(entry_id, f"node_14_{key}")
        self._attr_name = name
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry_id}_node-14")},
            name="Water distributor",
            manufacturer="Jaster Products",
            model="Gartennode water distributor",
        )

    @property
    def is_on(self) -> bool | None:
        """True means the input is high/released; false means grounded."""
        return self.coordinator.data.get(self._key)

    @property
    def extra_state_attributes(self) -> dict[str, str] | None:
        """Expose the electrical level in addition to HA's on/off state."""
        value = self.is_on
        if value is None:
            return None
        return {"input_level": "high / released" if value else "low / grounded"}

    @property
    def available(self) -> bool:
        """Only report sampled values while node 14 is operational/enabled."""
        return (
            super().available
            and self.coordinator.nmt_state == "OPERATIONAL"
            and self.coordinator.data.get("sensor_measurements_enabled") is True
            and self.is_on is not None
        )
