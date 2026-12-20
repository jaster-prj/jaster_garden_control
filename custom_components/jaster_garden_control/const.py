"""Constants and CAN payload decoders for Garden CAN measurements."""

import math
import struct

DOMAIN = "jaster_garden_control"
DEFAULT_CISTERN_DIAMETER_MM = 1500.0
CISTERN_WATERING_MIN_LITERS = 200.0
CISTERN_WATERING_MIN_LITERS_MIN = 0.0
CISTERN_WATERING_MIN_LITERS_MAX = 10000.0
CISTERN_DIAMETER_MIN_MM = 100.0
CISTERN_DIAMETER_MAX_MM = 10000.0
CISTERN_DIAMETER_STEP_MM = 10.0
MAX_CISTERN_FILL_MM = 2500.0
CAN_TOPIC_PREFIX = "/can/msg/"
PH_AVERAGE_BUFFER_OPTION = "ph_average_buffer_count"
PH_AVERAGE_BUFFER_DEFAULT = 5
PH_AVERAGE_BUFFER_MIN = 1
PH_AVERAGE_BUFFER_MAX = 100


def entity_unique_id(entry_id: str, object_id: str) -> str:
    """Build an entity ID unique to this integration config entry."""
    return f"{DOMAIN}_{entry_id}_{object_id}"


def cylinder_volume_liters(diameter_mm: float, water_height_mm: float) -> float:
    """Calculate cylindrical cistern volume from diameter and water height."""
    return math.pi * (diameter_mm / 2) ** 2 * water_height_mm / 1_000_000


def ultrasonic_cistern_volume_liters(
    diameter_mm: float, water_height_mm: float
) -> float:
    """Calculate volume from firmware's ultrasonic water-height TPDO."""
    water_height_mm = max(0.0, min(MAX_CISTERN_FILL_MM, water_height_mm))
    return cylinder_volume_liters(diameter_mm, water_height_mm)


NMT_STATES = {
    0x00: "INITIALISING",
    0x04: "STOPPED",
    0x05: "OPERATIONAL",
    0x50: "SLEEP",
    0x60: "STANDBY",
    0x7F: "PRE-OPERATIONAL",
}
NMT_STATE_OPTIONS = tuple(NMT_STATES.values())

NMT_OPTIONS = (
    "INITIALISING",
    "OPERATIONAL",
    "PRE-OPERATIONAL",
    "STOPPED",
    "SLEEP",
    "STANDBY",
    "RESET",
    "RESET COMMUNICATION",
)


def decode_u32(payload: bytes, offset: int = 0) -> int:
    """Decode an unsigned 32-bit CANopen value (little-endian)."""
    if len(payload) < offset + 4:
        raise ValueError("CAN frame is shorter than the mapped UNSIGNED32 value")
    return int.from_bytes(payload[offset : offset + 4], byteorder="little", signed=False)


def decode_i16(payload: bytes, offset: int = 0) -> int:
    """Decode a signed 16-bit CANopen value (little-endian)."""
    if len(payload) < offset + 2:
        raise ValueError("CAN frame is shorter than the mapped INTEGER16 value")
    return int.from_bytes(payload[offset : offset + 2], byteorder="little", signed=True)


def decode_u16(payload: bytes, offset: int = 0) -> int:
    """Decode an unsigned 16-bit CANopen value (little-endian)."""
    if len(payload) < offset + 2:
        raise ValueError("CAN frame is shorter than the mapped UNSIGNED16 value")
    return int.from_bytes(payload[offset : offset + 2], byteorder="little", signed=False)


def decode_f32(payload: bytes, offset: int = 0) -> float:
    """Decode a little-endian CANopen REAL32 value."""
    if len(payload) < offset + 4:
        raise ValueError("CAN frame is shorter than the mapped REAL32 value")
    value = struct.unpack_from("<f", payload, offset)[0]
    if not math.isfinite(value):
        raise ValueError("CAN REAL32 value is not finite")
    return value


def decode_heartbeat(payload: bytes) -> str:
    """Decode the one-byte CANopen NMT heartbeat state."""
    if not payload:
        raise ValueError("CAN heartbeat frame is empty")
    return NMT_STATES.get(payload[0], f"Unknown (0x{payload[0]:02X})")


def decode_cistern_pressure(payload: bytes) -> tuple[int, int | None]:
    """Decode cistern TPDO1: 2104 pressureMeasurement, 2109 pressureDistanceMm."""
    measurement = decode_u32(payload, 0)
    distance_mm = decode_u32(payload, 4)
    return measurement, None if distance_mm == 0xFFFFFFFF else distance_mm


def decode_cistern_ultrasonic(payload: bytes) -> tuple[int, int]:
    """Decode cistern TPDO2: 2112 measurement and 2114 distance, both in mm."""
    return decode_u32(payload, 0), decode_u32(payload, 4)


def decode_cistern_temperatures(payload: bytes) -> tuple[float, float]:
    """Decode cistern TPDO3 temperature values in legacy or current format.

    Older firmware transmits two INTEGER16 values in milli-degrees Celsius
    (4 bytes total). Current firmware maps two CANopen REAL32 values (8 bytes).
    """
    if len(payload) == 4:
        return decode_i16(payload, 0) / 1000, decode_i16(payload, 2) / 1000
    return decode_f32(payload, 0), decode_f32(payload, 4)
