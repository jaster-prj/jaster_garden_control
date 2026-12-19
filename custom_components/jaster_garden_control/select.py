"""Home Assistant NMT state controls for Garden CANopen modules."""

import logging

import aiohttp
from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, NMT_OPTIONS, decode_heartbeat, entity_unique_id
from .coordinator import PoolSDOCoordinator

_LOGGER = logging.getLogger(__name__)

MODULES = {
    9: ("pool", "Pool module"),
    11: ("relay", "Relais module"),
    12: ("cistern", "Cistern module"),
    13: ("io", "I/O module"),
    14: ("water-distributor", "Water distributor"),
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create one heartbeat-backed NMT selector per known module."""
    entry_data = hass.data[DOMAIN][entry.entry_id]
    coordinator: PoolSDOCoordinator = entry_data["coordinator"]
    async_add_entities(
        [
            ModuleNMTSelect(
                hass,
                entry_id=entry.entry_id,
                node_id=node_id,
                module_key=module_key,
                module_name=module_name,
                coordinator=coordinator if node_id == 9 else None,
                api_base=entry_data["api_base"],
            )
            for node_id, (module_key, module_name) in MODULES.items()
        ]
    )


class ModuleNMTSelect(SelectEntity):
    """Display heartbeat state and send NMT commands through canopenrest."""

    _attr_has_entity_name = True
    _attr_options = list(NMT_OPTIONS)

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        entry_id: str,
        node_id: int,
        module_key: str,
        module_name: str,
        api_base: str,
        coordinator: PoolSDOCoordinator | None = None,
    ) -> None:
        self.hass = hass
        self.node_id = node_id
        self._attr_unique_id = entity_unique_id(
            entry_id, f"node_{node_id}_nmt_select"
        )
        self._attr_name = "CANopen state"
        self._attr_current_option: str | None = None
        self._topic = f"/can/msg/{0x700 + node_id:03X}"
        self._unsub = None
        self._session = async_get_clientsession(hass)
        self._api_base = api_base
        self._coordinator = coordinator
        self._remove_coordinator_listener = None
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry_id}_node-{node_id}")},
            name=module_name,
            manufacturer="Jaster Products",
            model=f"Gartennode {module_key}",
        )

    async def async_added_to_hass(self) -> None:
        """Follow the node's actual heartbeat state."""
        await super().async_added_to_hass()
        if self._coordinator is not None:
            self._remove_coordinator_listener = self._coordinator.async_add_listener(
                self._coordinator_updated
            )
            self._coordinator_updated()
            return
        self._unsub = async_dispatcher_connect(
            self.hass,
            f"{DOMAIN}_{self._topic}",
            self._message_received,
        )

    async def async_will_remove_from_hass(self) -> None:
        """Release the heartbeat subscription."""
        if self._unsub is not None:
            self._unsub()
            self._unsub = None
        if self._remove_coordinator_listener is not None:
            self._remove_coordinator_listener()
            self._remove_coordinator_listener = None
        await super().async_will_remove_from_hass()

    @callback
    def _coordinator_updated(self) -> None:
        """Mirror the pool heartbeat tracked by its SDO coordinator."""
        if self._coordinator is None:
            return
        state = self._coordinator.nmt_state
        if state in self._attr_options and state != self._attr_current_option:
            self._attr_current_option = state
            self.async_write_ha_state()

    @callback
    def _message_received(self, payload: bytes) -> None:
        """Update the selector only from observed heartbeat frames."""
        try:
            state = decode_heartbeat(payload)
        except ValueError as err:
            _LOGGER.debug("Ignoring invalid heartbeat on %s: %s", self._topic, err)
            return
        if state in self._attr_options and state != self._attr_current_option:
            self._attr_current_option = state
            self.async_write_ha_state()

    async def async_select_option(self, option: str) -> None:
        """Send an NMT command; the displayed state waits for heartbeat confirmation."""
        if option not in self._attr_options:
            raise HomeAssistantError(f"Unsupported NMT state: {option}")

        # The canopenrest API parses node IDs as hexadecimal text.
        node = f"{self.node_id:X}"
        try:
            async with self._session.post(
                f"{self._api_base}/nmt",
                params={"node": node},
                data=option,
                headers={"Content-Type": "text/plain"},
                timeout=aiohttp.ClientTimeout(total=3),
            ) as response:
                response.raise_for_status()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise HomeAssistantError(
                f"NMT command {option} for node {node} failed: {err}"
            ) from err
