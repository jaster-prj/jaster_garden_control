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

Pool pH, ORP, and water-temperature sensors are read directly from the pool
module's TPDO MQTT frames (`/can/msg/189`, `/can/msg/289`, and `/can/msg/389`).
Their raw ADC values and the compensated ORP value are also exposed as
diagnostic sensors. The **pH average** sensor averages the most recent samples;
when there are more than two samples, it excludes the highest and lowest first.
Its buffer size is adjustable from 1 to 100 (default 5) with the **pH average
buffer size** number entity. Pool control feedback continues to use CANopen SDO.

See [info.md](info.md) for the short HACS integration description.

## Irrigation

The integration also provides a built-in irrigation schedule. Enable **Night
watering** to run it daily at 04:00. The two flowerbed zones run sequentially
for 20 minutes each. Lawn watering runs for up to 5 minutes only when the
**Lawn watering days remaining** sensor is zero and the cistern volume is
above **Minimum cistern volume for lawn** (default 200 L). The stale-day
counter decrements at midnight, including when night watering is disabled,
and resets to three only after a lawn run.

Flowerbeds use cistern water when the cistern is above the configured
minimum; otherwise they use mains water. Lawn watering is skipped unless the
volume is strictly above that threshold, and an active lawn run stops early if
the volume falls to or below it. Water supply power and source valves are
sequenced automatically and shut down after the run.

Relay feedback enforces configurable safety timeouts for flowerbed 1,
flowerbed 2, and lawn watering. The defaults are 30, 30, and 20 minutes,
respectively. Each timeout is available as a number entity and can be set from
1 to 180 minutes.

The I/O module exposes output 1 as **Filter pump**, output 2 as **Water
distribution power** (required for either distribution valve to move), output
3 as **Gardenhouse left socket**, output 4 as **Cistern pump**, and output 5 as
the spare output. The irrigation controller toggles output 2. The relay module
exposes lawn (1), water sockets (2), flowerbed 1 (3), front yard (5), and
flowerbed 2 (6).

When migrating from command-line switches and YAML automations, disable the
old hardware-control automations and command-line switches after confirming
the new integration entities work. Otherwise both configurations may command
the same CANopen outputs.

[hacs]: https://hacs.xyz/
[hacs-badge]: https://img.shields.io/badge/HACS-Custom-orange.svg
