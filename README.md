# Jaster Garden Control

[![HACS][hacs-badge]][hacs]

Home Assistant custom integration for monitoring and controlling Jaster garden
CANopen modules through MQTT and the CANopen REST API.

## Installation

### HACS

Add [`https://github.com/jaster-prj/jaster_garden_control`](https://github.com/jaster-prj/jaster_garden_control)
to HACS as a custom repository with category **Integration**, then install
**Jaster Garden Control** and restart Home Assistant.

### Manual

Copy `custom_components/jaster_garden_control` into your Home Assistant
configuration directory:

```text
<config>/custom_components/jaster_garden_control/
```

Restart Home Assistant.

## Configuration

Add **Jaster Garden Control** from **Settings → Devices & services → Add
integration**. Configure:

- **MQTT broker URL**: URL of the broker receiving CAN telemetry. Use
  `mqtt://host:1883` or `mqtts://host:8883`. Optional credentials can be
  included, URL-encoded, for example `mqtt://user:password@host:1883`.
- **CANopen REST API base URL**: API root including the version prefix, for
  example `http://canopenrest:8080/canopenrest/api/v1`.

Both URLs can later be changed from the integration's **Configure** action.
The MQTT URL is a dedicated connection managed by this integration; it does
not use Home Assistant's MQTT integration configuration.

## Functionality

The integration subscribes to `can2mqtt` raw CAN topics such as
`/can/msg/709` and `/can/msg/18C`. It exposes sensors, switches, covers, binary
sensors, numbers, and selects for the pool, cistern, water distributor, relay,
and I/O modules. CANopen reads and controls use the configured REST API URL.

See [info.md](info.md) for the short HACS integration description.

[hacs]: https://hacs.xyz/
[hacs-badge]: https://img.shields.io/badge/HACS-Custom-orange.svg
