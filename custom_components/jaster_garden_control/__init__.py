"""Decode read-only CAN measurements mirrored to MQTT by can2mqtt."""

import asyncio
import logging
import ssl
from datetime import timedelta
from urllib.parse import unquote, urlsplit

import aiohttp
import aiomqtt
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers import selector
import voluptuous as vol

from .const import CAN_TOPIC_PREFIX, DOMAIN, decode_heartbeat
from .irrigation import IrrigationController
from .coordinator import (
    CISTERN_NODE_ID,
    DISTRIBUTOR_NODE_ID,
    POOL_NODE_ID,
    RELAY_NODE_ID,
    CisternControlCoordinator,
    GardenaValveCoordinator,
    IOModuleCoordinator,
    PoolSDOCoordinator,
    WaterValveCoordinator,
)

_LOGGER = logging.getLogger(__name__)
HEARTBEAT_TOPIC = "/can/msg/709"
WATER_DISTRIBUTOR_HEARTBEAT_TOPIC = f"/can/msg/{0x700 + int(DISTRIBUTOR_NODE_ID, 16):03X}"
GARDENA_RELAY_HEARTBEAT_TOPIC = f"/can/msg/{0x700 + int(RELAY_NODE_ID, 16):03X}"
GARDENA_RELAY_OUTPUT_TOPIC = "/can/msg/18B"
IO_MODULE_HEARTBEAT_TOPIC = "/can/msg/70D"
IO_MODULE_OUTPUT_TOPIC = "/can/msg/18D"
RAW_MEASUREMENT_TOPICS = tuple(
    f"{CAN_TOPIC_PREFIX}{can_id:03X}"
    for can_id in (0x189, 0x289, 0x389, 0x18C, 0x28C, 0x38C)
)
CISTERN_HEARTBEAT_TOPIC = (
    f"/can/msg/{0x700 + int(CISTERN_NODE_ID, 16):03X}"
)
CONTROL_OBJECTS = {
    "sensor_enable": "2102",
    "pool_pump_enable": "2104",
}

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.COVER,
    Platform.NUMBER,
    Platform.SENSOR,
    Platform.SELECT,
    Platform.SWITCH,
]


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register narrowly scoped SDO write services for pool controls."""
    async def async_set_pool_control(call: ServiceCall) -> None:
        entry_id = call.data["config_entry_id"]
        control = call.data["control"]
        value = call.data["value"]
        if control not in CONTROL_OBJECTS or not isinstance(value, bool):
            raise HomeAssistantError("Unsupported pool control or value")
        entry_data = hass.data.get(DOMAIN, {})
        data = entry_data.get(entry_id)
        config_entry = hass.config_entries.async_get_entry(entry_id)
        if data is None or config_entry is None or config_entry.domain != DOMAIN:
            raise HomeAssistantError(
                "The selected Jaster Garden Control entry is not loaded"
            )
        coordinator = data["coordinator"]
        if coordinator.nmt_state != "OPERATIONAL":
            raise HomeAssistantError("Pool node 9 is not Operational")

        index = CONTROL_OBJECTS[control]
        body = "01" if value else "00"
        session = async_get_clientsession(hass)
        try:
            async with session.post(
                f"{data['api_base']}/sdo",
                params={"node": str(POOL_NODE_ID), "index": index, "subindex": "0"},
                data=body,
                headers={"Content-Type": "text/plain"},
                timeout=aiohttp.ClientTimeout(total=3),
            ) as response:
                response.raise_for_status()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise HomeAssistantError(f"CANopen SDO write to 0x{index} failed: {err}") from err

        coordinator.async_request_fast_refresh(control)

    hass.services.async_register(
        DOMAIN,
        "set_pool_control",
        async_set_pool_control,
        schema=vol.Schema(
            {
                vol.Required("config_entry_id"): selector.ConfigEntrySelector(
                    selector.ConfigEntrySelectorConfig(integration=DOMAIN)
                ),
                vol.Required("control"): vol.In(CONTROL_OBJECTS),
                vol.Required("value"): bool,
            }
        ),
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up the CAN measurement sensors and a dedicated MQTT connection."""
    settings = {**entry.data, **entry.options}
    api_base = settings["canopenrest_url"].rstrip("/")
    coordinator = PoolSDOCoordinator(hass, async_get_clientsession(hass))
    cistern_coordinator = CisternControlCoordinator(
        hass, async_get_clientsession(hass)
    )
    valve_coordinator = WaterValveCoordinator(hass, async_get_clientsession(hass))
    relay_coordinator = GardenaValveCoordinator(hass, async_get_clientsession(hass))
    io_coordinator = IOModuleCoordinator(hass, async_get_clientsession(hass))
    irrigation = IrrigationController(
        hass, entry, relay_coordinator, valve_coordinator, io_coordinator
    )
    for target in (
        coordinator,
        cistern_coordinator,
        valve_coordinator,
        relay_coordinator,
        io_coordinator,
    ):
        target.api_base = api_base
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        "coordinator": coordinator,
        "cistern_coordinator": cistern_coordinator,
        "valve_coordinator": valve_coordinator,
        "relay_coordinator": relay_coordinator,
        "io_coordinator": io_coordinator,
        "irrigation": irrigation,
        "api_base": api_base,
    }
    entry_data = hass.data[DOMAIN][entry.entry_id]
    await coordinator.async_config_entry_first_refresh()
    await cistern_coordinator.async_config_entry_first_refresh()
    await valve_coordinator.async_config_entry_first_refresh()
    await relay_coordinator.async_config_entry_first_refresh()
    await io_coordinator.async_config_entry_first_refresh()
    await irrigation.async_start()
    entry.async_on_unload(irrigation.async_stop)

    @callback
    def expire_output_heartbeats(_now) -> None:
        relay_coordinator.async_expire_heartbeat()
        io_coordinator.async_expire_heartbeat()

    entry.async_on_unload(
        async_track_time_interval(hass, expire_output_heartbeats, timedelta(seconds=1))
    )

    heartbeat_targets = {
        HEARTBEAT_TOPIC: coordinator,
        CISTERN_HEARTBEAT_TOPIC: cistern_coordinator,
        WATER_DISTRIBUTOR_HEARTBEAT_TOPIC: valve_coordinator,
        GARDENA_RELAY_HEARTBEAT_TOPIC: relay_coordinator,
        IO_MODULE_HEARTBEAT_TOPIC: io_coordinator,
    }
    relay_coordinator.async_set_connection_state(False)
    io_coordinator.async_set_connection_state(False)

    async def mqtt_listener() -> None:
        """Subscribe to CAN telemetry, reconnecting if the broker is unavailable."""
        parsed = urlsplit(settings["mqtt_broker_url"])
        if parsed.scheme not in ("mqtt", "mqtts") or not parsed.hostname:
            raise ValueError("MQTT URL must use mqtt:// or mqtts:// and include a host")
        username = unquote(parsed.username) if parsed.username else None
        password = unquote(parsed.password) if parsed.password else None
        tls_context = ssl.create_default_context() if parsed.scheme == "mqtts" else None
        client_id = f"jaster-garden-control-{entry.entry_id[:8]}"
        subscriptions = (
            *heartbeat_targets,
            *RAW_MEASUREMENT_TOPICS,
            GARDENA_RELAY_OUTPUT_TOPIC,
            IO_MODULE_OUTPUT_TOPIC,
        )
        received_measurement_topics: set[str] = set()
        try:
            while True:
                try:
                    async with aiomqtt.Client(
                        hostname=parsed.hostname,
                        port=parsed.port or (8883 if tls_context else 1883),
                        username=username,
                        password=password,
                        identifier=client_id,
                        tls_context=tls_context,
                    ) as client:
                        for topic in subscriptions:
                            await client.subscribe(topic, qos=0)
                        relay_coordinator.async_set_connection_state(True)
                        io_coordinator.async_set_connection_state(True)
                        async for message in client.messages:
                            topic = str(message.topic)
                            payload = bytes(message.payload)
                            if (
                                topic in RAW_MEASUREMENT_TOPICS
                                and topic not in received_measurement_topics
                            ):
                                received_measurement_topics.add(topic)
                                _LOGGER.info("Receiving CAN measurements on %s", topic)
                            async_dispatcher_send(
                                hass, f"{DOMAIN}_{topic}", payload
                            )
                            target = heartbeat_targets.get(topic)
                            if target is not None:
                                try:
                                    state = decode_heartbeat(payload)
                                except ValueError:
                                    continue
                                await target.async_set_nmt_state(state)
                            elif topic == GARDENA_RELAY_OUTPUT_TOPIC:
                                relay_coordinator.async_set_outputs(payload)
                            elif topic == IO_MODULE_OUTPUT_TOPIC:
                                io_coordinator.async_set_outputs(payload)
                except asyncio.CancelledError:
                    raise
                except (aiomqtt.MqttError, OSError, ValueError) as err:
                    _LOGGER.warning("MQTT connection failed: %s; retrying", err)
                finally:
                    relay_coordinator.async_set_connection_state(False)
                    io_coordinator.async_set_connection_state(False)
                await asyncio.sleep(5)
        except asyncio.CancelledError:
            raise

    mqtt_task = entry.async_create_background_task(
        hass,
        mqtt_listener(),
        f"{DOMAIN} MQTT listener",
    )
    entry_data["mqtt_task"] = mqtt_task

    entry.async_on_unload(
        async_track_time_interval(hass, expire_output_heartbeats, timedelta(seconds=1))
    )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload the CAN measurement sensors."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        entry_data = hass.data.get(DOMAIN, {}).pop(entry.entry_id, {})
        mqtt_task = entry_data.get("mqtt_task")
        if mqtt_task:
            mqtt_task.cancel()
            await asyncio.gather(mqtt_task, return_exceptions=True)
    return unloaded
