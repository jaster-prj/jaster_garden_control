"""Read-only sensors decoded from raw CAN frames mirrored to MQTT."""

from collections.abc import Callable
from collections import deque
import logging

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfLength, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    CAN_TOPIC_PREFIX,
    CISTERN_DIAMETER_MAX_MM,
    CISTERN_DIAMETER_MIN_MM,
    DEFAULT_CISTERN_DIAMETER_MM,
    DOMAIN,
    MAX_CISTERN_FILL_MM,
    cylinder_volume_liters,
    NMT_STATE_OPTIONS,
    decode_cistern_pressure,
    decode_cistern_temperatures,
    decode_cistern_ultrasonic,
    decode_f32,
    decode_heartbeat,
    decode_i16,
    decode_u16,
    entity_unique_id,
    PH_AVERAGE_BUFFER_DEFAULT,
    PH_AVERAGE_BUFFER_MAX,
    PH_AVERAGE_BUFFER_OPTION,
    ultrasonic_cistern_volume_liters,
)
from .coordinator import PoolSDOCoordinator
from .irrigation import IrrigationStaleSensor

_LOGGER = logging.getLogger(__name__)

MODULES = {
    9: ("pool", "Pool module"),
    11: ("relay", "Relay module"),
    12: ("cistern", "Cistern module"),
    13: ("io", "I/O module"),
    14: ("water-distributor", "Water distributor"),
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up read-only entities for routes in the configured raw CAN mirror."""
    sensors: list[SensorEntity] = []
    coordinator: PoolSDOCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]

    for node_id, (module_key, module_name) in MODULES.items():
        if node_id == 9:
            sensors.append(PoolNMTStateSensor(entry.entry_id, coordinator))
            continue
        sensors.append(
            CanValueSensor(
                node_id=node_id,
                entry_id=entry.entry_id,
                module_key=module_key,
                module_name=module_name,
                can_id=0x700 + node_id,
                description=SensorEntityDescription(
                    key=f"{module_key}_nmt",
                    name="CANopen state",
                    device_class=SensorDeviceClass.ENUM,
                    entity_registry_visible_default=True,
                    icon="mdi:lan-connect",
                ),
                decoder=decode_heartbeat,
            )
        )

    sensors.extend(
        [
            CanValueSensor(
                node_id=9,
                entry_id=entry.entry_id,
                module_key="pool",
                module_name="Pool module",
                can_id=0x189,
                description=SensorEntityDescription(
                    key="pool_ph",
                    name="pH",
                    native_unit_of_measurement="pH",
                    suggested_display_precision=2,
                    state_class=SensorStateClass.MEASUREMENT,
                ),
                decoder=decode_f32,
            ),
            PoolPHAverageSensor(entry),
            CanValueSensor(
                node_id=9,
                entry_id=entry.entry_id,
                module_key="pool",
                module_name="Pool module",
                can_id=0x289,
                description=SensorEntityDescription(
                    key="pool_orp",
                    name="ORP",
                    native_unit_of_measurement="mV",
                    suggested_display_precision=0,
                    state_class=SensorStateClass.MEASUREMENT,
                ),
                decoder=decode_i16,
            ),
            CanValueSensor(
                node_id=9,
                entry_id=entry.entry_id,
                module_key="pool",
                module_name="Pool module",
                can_id=0x389,
                description=SensorEntityDescription(
                    key="pool_temperature",
                    name="Water temperature",
                    device_class=SensorDeviceClass.TEMPERATURE,
                    native_unit_of_measurement=UnitOfTemperature.CELSIUS,
                    suggested_display_precision=2,
                    state_class=SensorStateClass.MEASUREMENT,
                ),
                decoder=decode_f32,
            ),
            CanValueSensor(
                node_id=9,
                entry_id=entry.entry_id,
                module_key="pool",
                module_name="Pool module",
                can_id=0x189,
                description=SensorEntityDescription(
                    key="pool_ph_raw",
                    name="pH sensor raw measurement",
                    native_unit_of_measurement="counts",
                    state_class=SensorStateClass.MEASUREMENT,
                    entity_category=EntityCategory.DIAGNOSTIC,
                    icon="mdi:chart-bell-curve",
                ),
                decoder=lambda payload: decode_u16(payload, 4),
            ),
            CanValueSensor(
                node_id=9,
                entry_id=entry.entry_id,
                module_key="pool",
                module_name="Pool module",
                can_id=0x289,
                description=SensorEntityDescription(
                    key="pool_orp_compensated",
                    name="ORP compensated",
                    native_unit_of_measurement="mV",
                    state_class=SensorStateClass.MEASUREMENT,
                    entity_category=EntityCategory.DIAGNOSTIC,
                    icon="mdi:chart-bell-curve",
                ),
                decoder=lambda payload: decode_i16(payload, 2),
            ),
            CanValueSensor(
                node_id=9,
                entry_id=entry.entry_id,
                module_key="pool",
                module_name="Pool module",
                can_id=0x289,
                description=SensorEntityDescription(
                    key="pool_orp_raw",
                    name="ORP sensor raw measurement",
                    native_unit_of_measurement="counts",
                    state_class=SensorStateClass.MEASUREMENT,
                    entity_category=EntityCategory.DIAGNOSTIC,
                    icon="mdi:chart-bell-curve",
                ),
                decoder=lambda payload: decode_u16(payload, 4),
            ),
        ]
    )

    pressure = (
        (
            SensorEntityDescription(
                key="cistern_pressure_adc",
                name="Pressure sensor raw measurement",
                native_unit_of_measurement="counts",
                state_class=SensorStateClass.MEASUREMENT,
                entity_category=EntityCategory.DIAGNOSTIC,
                icon="mdi:gauge",
            ),
            lambda payload: decode_cistern_pressure(payload)[0],
        ),
        (
            SensorEntityDescription(
                key="cistern_pressure_distance_raw",
                name="Pressure-derived distance",
                native_unit_of_measurement=UnitOfLength.MILLIMETERS,
                suggested_display_precision=0,
                state_class=SensorStateClass.MEASUREMENT,
                entity_category=EntityCategory.DIAGNOSTIC,
                icon="mdi:ruler",
            ),
            lambda payload: decode_cistern_pressure(payload)[1],
        ),
    )
    for description, decoder in pressure:
        sensors.append(
            CanValueSensor(
                node_id=12,
                entry_id=entry.entry_id,
                module_key="cistern",
                module_name="Cistern module",
                can_id=0x18C,
                description=description,
                decoder=decoder,
            )
        )

    for description, decoder in (
        (
            SensorEntityDescription(
                key="cistern_ultrasonic_measurement",
                name="Ultrasonic sensor raw measurement",
                native_unit_of_measurement=UnitOfLength.MILLIMETERS,
                suggested_display_precision=0,
                state_class=SensorStateClass.MEASUREMENT,
                entity_category=EntityCategory.DIAGNOSTIC,
                icon="mdi:arrow-expand-vertical",
            ),
            lambda payload: decode_cistern_ultrasonic(payload)[0],
        ),
        (
            SensorEntityDescription(
                key="cistern_ultrasonic_distance",
                name="Ultrasonic distance",
                native_unit_of_measurement=UnitOfLength.MILLIMETERS,
                suggested_display_precision=0,
                state_class=SensorStateClass.MEASUREMENT,
                entity_category=EntityCategory.DIAGNOSTIC,
                icon="mdi:arrow-expand-vertical",
            ),
            lambda payload: decode_cistern_ultrasonic(payload)[1],
        ),
    ):
        sensors.append(
            CanValueSensor(
                node_id=12,
                entry_id=entry.entry_id,
                module_key="cistern",
                module_name="Cistern module",
                can_id=0x28C,
                description=description,
                decoder=decoder,
            )
        )

    sensors.extend(
        [
            CisternVolumeSensor("pressure", entry),
            CisternVolumeSensor("ultrasonic", entry),
        ]
    )
    stale_sensor = IrrigationStaleSensor(
        hass.data[DOMAIN][entry.entry_id]["irrigation"]
    )
    stale_sensor.controller.add_entity(stale_sensor)
    sensors.append(stale_sensor)

    for sensor_index in range(2):
        sensors.append(
            CanValueSensor(
                node_id=12,
                entry_id=entry.entry_id,
                module_key="cistern",
                module_name="Cistern module",
                can_id=0x38C,
                description=SensorEntityDescription(
                    key=f"cistern_temperature_{sensor_index + 1}",
                    name=("Water temperature" if sensor_index == 0 else "Cistern air temperature"),
                    device_class=SensorDeviceClass.TEMPERATURE,
                    native_unit_of_measurement=UnitOfTemperature.CELSIUS,
                    suggested_display_precision=3,
                    state_class=SensorStateClass.MEASUREMENT,
                ),
                decoder=lambda payload, index=sensor_index: (
                    decode_cistern_temperatures(payload)[index]
                ),
            )
        )

    async_add_entities(sensors)


class CanValueSensor(SensorEntity):
    """One read-only value decoded from a specific raw CAN MQTT topic."""

    _attr_has_entity_name = True

    def __init__(
        self,
        *,
        node_id: int,
        entry_id: str,
        module_key: str,
        module_name: str,
        can_id: int,
        description: SensorEntityDescription,
        decoder: Callable[[bytes], int | float | str | None],
    ) -> None:
        self.entity_description = description
        self._attr_unique_id = entity_unique_id(
            entry_id, f"node_{node_id}_{description.key}"
        )
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry_id}_node-{node_id}")},
            name=module_name,
            manufacturer="Jaster Products",
            model=f"Gartennode {module_key}",
        )
        self._topic = f"{CAN_TOPIC_PREFIX}{can_id:03X}"
        self._decoder = decoder
        self._attr_native_value: int | float | str | None = None
        if description.key.endswith("_nmt"):
            self._attr_options = list(NMT_STATE_OPTIONS)
        self._unsub: Callable[[], None] | None = None

    async def async_added_to_hass(self) -> None:
        """Listen for this route's raw frame topic."""
        await super().async_added_to_hass()
        self._unsub = async_dispatcher_connect(
            self.hass,
            f"{DOMAIN}_{self._topic}",
            self._message_received,
        )

    async def async_will_remove_from_hass(self) -> None:
        """Release the topic listener."""
        if self._unsub is not None:
            self._unsub()
            self._unsub = None
        await super().async_will_remove_from_hass()

    @callback
    def _message_received(self, payload: bytes) -> None:
        """Decode a raw CAN frame without changing or republishing it."""
        try:
            value = self._decoder(payload)
        except (ValueError, IndexError) as err:
            _LOGGER.debug("Ignoring invalid CAN payload on %s: %s", self._topic, err)
            return
        self._attr_native_value = value
        self.async_write_ha_state()


class PoolPHAverageSensor(SensorEntity):
    """Rolling average of recent pH TPDO measurements."""

    _attr_has_entity_name = True
    _attr_name = "pH average"
    _attr_native_unit_of_measurement = "pH"
    _attr_suggested_display_precision = 2
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, entry: ConfigEntry) -> None:
        self._entry = entry
        self._samples: deque[float] = deque()
        self._attr_native_value: float | None = None
        self._attr_unique_id = entity_unique_id(
            entry.entry_id, "node_9_pool_ph_average"
        )
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.entry_id}_node-9")},
            name="Pool module",
            manufacturer="Jaster Products",
            model="Gartennode pool",
        )
        self._topic = f"{CAN_TOPIC_PREFIX}189"
        self._unsub: Callable[[], None] | None = None

    async def async_added_to_hass(self) -> None:
        """Listen for incoming pool pH TPDO frames."""
        await super().async_added_to_hass()
        self._unsub = async_dispatcher_connect(
            self.hass,
            f"{DOMAIN}_{self._topic}",
            self._message_received,
        )

    async def async_will_remove_from_hass(self) -> None:
        """Release the pH TPDO listener."""
        if self._unsub is not None:
            self._unsub()
            self._unsub = None
        await super().async_will_remove_from_hass()

    @callback
    def _message_received(self, payload: bytes) -> None:
        """Update the average from the mapped REAL32 pH value."""
        try:
            sample = decode_f32(payload)
        except ValueError as err:
            _LOGGER.debug("Ignoring invalid pH TPDO on %s: %s", self._topic, err)
            return

        try:
            count = int(
                self._entry.options.get(
                    PH_AVERAGE_BUFFER_OPTION, PH_AVERAGE_BUFFER_DEFAULT
                )
            )
        except (TypeError, ValueError):
            count = PH_AVERAGE_BUFFER_DEFAULT
        count = min(PH_AVERAGE_BUFFER_MAX, max(1, count))
        while len(self._samples) >= count:
            self._samples.popleft()
        self._samples.append(sample)
        samples = sorted(self._samples)
        if len(samples) > 2:
            samples = samples[1:-1]
        self._attr_native_value = sum(samples) / len(samples)
        self.async_write_ha_state()


class CisternVolumeSensor(SensorEntity):
    """Calculate cistern volume from firmware/ultrasonic CAN measurements."""

    _attr_has_entity_name = True
    _attr_native_unit_of_measurement = "L"
    _attr_suggested_display_precision = 0
    _attr_icon = "mdi:water"

    def __init__(self, method: str, entry: ConfigEntry) -> None:
        self._method = method
        self._entry = entry
        self._attr_unique_id = entity_unique_id(
            entry.entry_id, f"node_12_cistern_{method}_volume"
        )
        self._attr_name = f"{method.title()}-derived water volume"
        self._attr_device_class = SensorDeviceClass.VOLUME
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.entry_id}_node-12")},
            name="Cistern module",
            manufacturer="Jaster Products",
            model="Gartennode cistern",
        )
        self._values: dict[str, float | None] = {}
        self._attr_native_value: float | None = None
        self._unsubs: list[Callable[[], None]] = []
        self._topics = {
            "/can/msg/18C": "pressure_frame",
            "/can/msg/28C": "ultrasonic_distance_mm",
            "garden/garden-1/modules/cistern-1/input/ultrasonic_height": "ultrasonic_height",
        }

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        for topic, key in self._topics.items():
            @callback
            def message_received(payload: bytes, field: str = key) -> None:
                self._message_received(field, payload)

            self._unsubs.append(
                async_dispatcher_connect(
                    self.hass, f"{DOMAIN}_{topic}", message_received
                )
            )

    async def async_will_remove_from_hass(self) -> None:
        for unsubscribe in self._unsubs:
            unsubscribe()
        self._unsubs.clear()
        await super().async_will_remove_from_hass()

    @callback
    def _message_received(self, key: str, payload: bytes) -> None:
        try:
            if key == "pressure_frame":
                measurement, distance_mm = decode_cistern_pressure(payload)
                self._values["pressure_adc"] = float(measurement)
                self._values["pressure_level_mm"] = (
                    None if distance_mm is None else float(distance_mm)
                )
            elif key == "ultrasonic_distance_mm":
                # TPDO2 carries raw measurement at 0x2112 first, then the
                # firmware-calculated ultrasonic distance at 0x2114.
                self._values[key] = float(decode_cistern_ultrasonic(payload)[1])
            else:
                self._values[key] = float(payload)
        except (ValueError, TypeError, UnicodeDecodeError):
            return
        self._update_volume()

    @callback
    def _update_volume(self) -> None:
        if self._method == "pressure":
            water_height = self._values.get("pressure_level_mm")
            if water_height is None:
                self._attr_native_value = None
                self.async_write_ha_state()
                return
        else:
            water_height = self._values.get("ultrasonic_distance_mm")
            if water_height is None:
                return
            diameter_mm = self._diameter_mm()
            self._attr_native_value = ultrasonic_cistern_volume_liters(
                diameter_mm, water_height
            )
            self.async_write_ha_state()
            return
        water_height = max(0.0, min(MAX_CISTERN_FILL_MM, water_height))
        diameter_mm = self._diameter_mm()
        self._attr_native_value = cylinder_volume_liters(diameter_mm, water_height)
        self.async_write_ha_state()

    def _diameter_mm(self) -> float:
        try:
            diameter = float(
                self._entry.options.get(
                    "cistern_diameter_mm", DEFAULT_CISTERN_DIAMETER_MM
                )
            )
        except (TypeError, ValueError):
            return DEFAULT_CISTERN_DIAMETER_MM
        if CISTERN_DIAMETER_MIN_MM <= diameter <= CISTERN_DIAMETER_MAX_MM:
            return diameter
        return DEFAULT_CISTERN_DIAMETER_MM


class PoolNMTStateSensor(CoordinatorEntity[PoolSDOCoordinator], SensorEntity):
    """Enum sensor backed by the pool coordinator's observed heartbeat."""

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(NMT_STATE_OPTIONS)
    _attr_icon = "mdi:lan-connect"

    def __init__(self, entry_id: str, coordinator: PoolSDOCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = entity_unique_id(entry_id, "node_9_pool_nmt")
        self._attr_name = "CANopen state"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry_id}_node-9")},
            name="Pool module",
            manufacturer="Jaster Products",
            model="Gartennode pool",
        )

    @property
    def native_value(self) -> str | None:
        """Return the latest heartbeat state observed by the coordinator."""
        return self.coordinator.nmt_state
