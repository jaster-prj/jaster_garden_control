"""Open/close controls for the wasserverteiler motorized valves."""

from homeassistant.components.cover import (
    CoverEntity,
    CoverEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, entity_unique_id
from .coordinator import WATER_VALVES, WaterValveCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create one cover entity for each water distributor valve."""
    coordinator: WaterValveCoordinator = hass.data[DOMAIN][entry.entry_id][
        "valve_coordinator"
    ]
    async_add_entities(
        WaterDistributorValve(entry.entry_id, coordinator, key, name)
        for key, (name, _) in WATER_VALVES.items()
    )


class WaterDistributorValve(CoordinatorEntity[WaterValveCoordinator], CoverEntity):
    """Cover-style open/close control backed by CANopen SDOs via canopenrest."""

    _attr_has_entity_name = True
    _attr_supported_features = CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE
    _attr_icon = "mdi:valve"

    def __init__(
        self,
        entry_id: str,
        coordinator: WaterValveCoordinator,
        key: str,
        name: str,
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
    def available(self) -> bool:
        """Only enable controls while node 14 reports Operational."""
        return (
            super().available
            and self.coordinator.nmt_state == "OPERATIONAL"
        )

    @property
    def is_closed(self) -> bool | None:
        """Expose the reported valve position; unknown stays unknown."""
        opened = self.coordinator.data.get(self._key)
        return None if opened is None else not opened

    async def async_open_cover(self, **kwargs: object) -> None:
        """Open this valve."""
        await self.coordinator.async_set_valve(self._key, True)

    async def async_close_cover(self, **kwargs: object) -> None:
        """Close this valve."""
        await self.coordinator.async_set_valve(self._key, False)
