"""Entity description dataclasses for Huawei Solar sensors."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory

from ..types import HuaweiSolarEntityDescription


@dataclass(frozen=True)
class HuaweiSolarSensorEntityDescription(
    HuaweiSolarEntityDescription, SensorEntityDescription
):
    """Huawei Solar Sensor Entity."""

    value_conversion_function: Callable[[Any], str | None] | None = None


# Every list in this file describes a group of entities which are related to each other.
# The order of these lists matters, as they need to be in ascending order wrt. to their modbus-register.


@dataclass(frozen=True)
class BatteryTemplateEntityDescription:
    """Template for Huawei Solar Battery Sensor Entity Description."""

    battery_1_key: str | None
    battery_2_key: str | None

    translation_key: str
    device_class: SensorDeviceClass | None = None
    options: list[str] | None = None
    state_class: SensorStateClass | None = None
    native_unit_of_measurement: str | None = None
    icon: str | None = None
    entity_category: EntityCategory | None = None
    enabled_default_on_lg_resu: bool = False
