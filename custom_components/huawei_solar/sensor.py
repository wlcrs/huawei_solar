"""Support for Huawei inverter monitoring API."""

from collections.abc import Callable, Sequence
from enum import Enum
from typing import Any, ClassVar, override

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import ChildDeviceInfo, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from huawei_solar import (
    EMMADevice,
    HuaweiSolarDevice,
    MeterDevice,
    SChargerDevice,
    SDongleDevice,
    SmartAcGunDevice,
    SmartGuardDevice,
    SmartLoadDevice,
    SmartLoggerDevice,
    SUN2000Device,
    register_names as rn,
    register_values as rv,
)
from huawei_solar.files import OptimizerRunningStatus
from huawei_solar.register_definitions.periods import (
    HUAWEI_LUNA2000_TimeOfUsePeriod,
    LG_RESU_TimeOfUsePeriod,
    PeakSettingPeriod,
)

from .const import TOU_CHARGE_FLAG_TOKENS
from .sensor_descriptions import (
    BATTERIES_ENERGY_SENSOR_DESCRIPTIONS,
    BATTERIES_SENSOR_DESCRIPTIONS,
    BATTERY_TEMPLATE_SENSOR_DESCRIPTIONS,
    CHARGER_CONFIGURATION_SENSOR_DESCRIPTIONS,
    CHARGER_SENSOR_DESCRIPTIONS,
    EMMA_ACTIVE_ALARM_COUNT_DESCRIPTIONS,
    EMMA_BATTERY_SENSOR_DESCRIPTIONS,
    EMMA_EXPORT_CONTROL_MODE_DESCRIPTION,
    EMMA_METER_SENSOR_DESCRIPTIONS,
    EMMA_SENSOR_DESCRIPTIONS,
    EMMA_SYSTEM_STATE_DESCRIPTION,
    INVERTER_SENSOR_DESCRIPTIONS,
    LG_RESU_BATTERY_1_SOH_SENSOR_DESCRIPTION,
    LUNA2000_BATTERY_TEMPLATE_SENSOR_DESCRIPTIONS,
    METER_SENSOR_DESCRIPTIONS,
    OPTIMIZER_DETAIL_SENSOR_DESCRIPTIONS,
    OPTIMIZER_SENSOR_DESCRIPTIONS,
    SDONGLE_SENSOR_DESCRIPTIONS,
    SINGLE_PHASE_METER_ENTITY_DESCRIPTIONS,
    SMART_AC_GUN_SENSOR_DESCRIPTIONS,
    SMARTGUARD_BACKUP_LOAD_VOLTAGE_SENSOR_DESCRIPTIONS,
    SMARTGUARD_GRID_VOLTAGE_SENSOR_DESCRIPTIONS,
    SMARTGUARD_STATUS_SENSOR_DESCRIPTION,
    SMARTGUARD_TEMPERATURE_SENSOR_DESCRIPTION,
    SMARTLOAD_SENSOR_DESCRIPTIONS,
    SMARTLOGGER_SENSOR_DESCRIPTIONS,
    THREE_PHASE_METER_ENTITY_DESCRIPTIONS,
    HuaweiSolarSensorEntityDescription,
    get_pv_entity_descriptions,
)
from .types import (
    HuaweiSolarConfigEntry,
    HuaweiSolarCoordinatorEntity,
    HuaweiSolarDeviceData,
    HuaweiSolarInverterData,
)
from .update_coordinator import (
    HuaweiSolarOptimizerUpdateCoordinator,
    HuaweiSolarUpdateCoordinator,
)

PARALLEL_UPDATES = 1


def _create_battery_unit_entities(
    coordinator: HuaweiSolarUpdateCoordinator,
    device_info: DeviceInfo,
    battery_type: rv.StorageProductModel,
    *,
    is_battery_1: bool,
) -> list[SensorEntity]:
    """Create sensor entities for a single battery storage unit."""
    is_lg_resu = battery_type == rv.StorageProductModel.LG_RESU
    templates = (
        BATTERY_TEMPLATE_SENSOR_DESCRIPTIONS
        if is_lg_resu
        else (
            *BATTERY_TEMPLATE_SENSOR_DESCRIPTIONS,
            *LUNA2000_BATTERY_TEMPLATE_SENSOR_DESCRIPTIONS,
        )
    )

    entities: list[SensorEntity] = []
    for template in templates:
        key = template.battery_1_key if is_battery_1 else template.battery_2_key
        if not key:
            continue
        entities.append(
            HuaweiSolarSensorEntity(
                coordinator,
                HuaweiSolarSensorEntityDescription(
                    key=key,
                    translation_key=template.translation_key,
                    device_class=template.device_class,
                    state_class=template.state_class,
                    native_unit_of_measurement=template.native_unit_of_measurement,
                    icon=template.icon,
                    entity_category=template.entity_category,
                    options=template.options,
                    entity_registry_enabled_default=(
                        template.enabled_default_on_lg_resu if is_lg_resu else False
                    ),
                ),
                device_info,
            )
        )
    return entities


def _inverter_sensor_descriptions(
    device: SUN2000Device,
) -> list[HuaweiSolarSensorEntityDescription]:
    descriptions = list(INVERTER_SENSOR_DESCRIPTIONS)
    descriptions.extend(get_pv_entity_descriptions(device.pv_string_count))
    if device.has_optimizers:
        descriptions.extend(OPTIMIZER_SENSOR_DESCRIPTIONS)
    return descriptions


def _power_meter_sensor_descriptions(
    device: SUN2000Device,
) -> tuple[HuaweiSolarSensorEntityDescription, ...]:
    if device.power_meter_type == rv.MeterType.SINGLE_PHASE:
        return SINGLE_PHASE_METER_ENTITY_DESCRIPTIONS
    if device.power_meter_type == rv.MeterType.THREE_PHASE:
        return THREE_PHASE_METER_ENTITY_DESCRIPTIONS
    return ()


def _energy_storage_sensor_descriptions(
    device: SUN2000Device,
) -> list[HuaweiSolarSensorEntityDescription]:
    descriptions = list(BATTERIES_SENSOR_DESCRIPTIONS)
    if device.battery_type != rv.StorageProductModel.LG_RESU:
        descriptions.extend(BATTERIES_ENERGY_SENSOR_DESCRIPTIONS)
    return descriptions


def create_sun2000_entities(
    ucs: HuaweiSolarInverterData, *, has_emma: bool = False
) -> list[SensorEntity]:
    """Create SUN2000 sensor entities."""
    entities_to_add: list[SensorEntity] = [
        HuaweiSolarSensorEntity(
            ucs.update_coordinator,
            entity_description,
            ucs.device_info,
        )
        for entity_description in _inverter_sensor_descriptions(ucs.device)
    ]
    entities_to_add.append(
        HuaweiSolarAlarmSensorEntity(ucs.update_coordinator, ucs.device_info)
    )

    if meter_descriptions := _power_meter_sensor_descriptions(ucs.device):
        assert ucs.power_meter_update_coordinator
        assert ucs.power_meter
        entities_to_add.extend(
            HuaweiSolarSensorEntity(
                ucs.power_meter_update_coordinator, entity_description, ucs.power_meter
            )
            for entity_description in meter_descriptions
        )

    if (
        not isinstance(ucs.device.primary_device, (EMMADevice, SmartLoggerDevice))
        and ucs.configuration_update_coordinator
        and ucs.has_write_permission
    ):
        entities_to_add.append(
            HuaweiSolarActivePowerControlModeEntity(
                ucs.configuration_update_coordinator,
                ucs.device,
                ucs.device_info,
            )
        )

    if ucs.device.battery_type != rv.StorageProductModel.NONE:
        assert ucs.energy_storage_update_coordinator
        assert ucs.connected_energy_storage

        entities_to_add.extend(
            HuaweiSolarSensorEntity(
                ucs.energy_storage_update_coordinator,
                entity_description,
                ucs.connected_energy_storage,
            )
            for entity_description in _energy_storage_sensor_descriptions(ucs.device)
        )

        if ucs.configuration_update_coordinator:
            if (
                not has_emma
                and ucs.device.battery_type == rv.StorageProductModel.HUAWEI_LUNA2000
            ):
                entities_to_add.append(
                    HuaweiSolarPeriodsSensorEntity(
                        ucs.configuration_update_coordinator,
                        ucs.device,
                        ucs.connected_energy_storage,
                        register_name=rn.STORAGE_HUAWEI_LUNA2000_TIME_OF_USE_CHARGING_AND_DISCHARGING_PERIODS,
                        format_period=_huawei_luna2000_period_to_text,
                    ),
                )
            elif (
                not has_emma
                and ucs.device.battery_type == rv.StorageProductModel.LG_RESU
            ):
                entities_to_add.append(
                    HuaweiSolarPeriodsSensorEntity(
                        ucs.configuration_update_coordinator,
                        ucs.device,
                        ucs.connected_energy_storage,
                        register_name=rn.STORAGE_LG_RESU_TIME_OF_USE_PRICE_PERIODS,
                        format_period=_lg_resu_period_to_text,
                        translation_key="storage_lg_resu_time_of_use_price_periods",
                    ),
                )
            entities_to_add.append(
                HuaweiSolarForcibleChargeEntity(
                    ucs.configuration_update_coordinator,
                    ucs.device,
                    ucs.connected_energy_storage,
                ),
            )

            if ucs.device.supports_capacity_control:
                entities_to_add.append(
                    HuaweiSolarPeriodsSensorEntity(
                        ucs.configuration_update_coordinator,
                        ucs.device,
                        ucs.connected_energy_storage,
                        register_name=rn.STORAGE_CAPACITY_CONTROL_PERIODS,
                        format_period=_capacity_control_period_to_text,
                        translation_key="storage_capacity_control_periods",
                    )
                )

        if ucs.battery_1:
            entities_to_add.extend(
                _create_battery_unit_entities(
                    ucs.energy_storage_update_coordinator,
                    ucs.battery_1,
                    ucs.device.battery_1_type,
                    is_battery_1=True,
                )
            )
            if ucs.device.battery_1_type == rv.StorageProductModel.LG_RESU:
                entities_to_add.append(
                    HuaweiSolarSensorEntity(
                        ucs.energy_storage_update_coordinator,
                        LG_RESU_BATTERY_1_SOH_SENSOR_DESCRIPTION,
                        ucs.battery_1,
                    )
                )

        if ucs.battery_2:
            entities_to_add.extend(
                _create_battery_unit_entities(
                    ucs.energy_storage_update_coordinator,
                    ucs.battery_2,
                    ucs.device.battery_2_type,
                    is_battery_1=False,
                )
            )
    if ucs.optimizer_update_coordinator:
        optimizer_device_infos = ucs.optimizer_update_coordinator.optimizer_device_infos

        entities_to_add.extend(
            HuaweiSolarOptimizerSensorEntity(
                ucs.optimizer_update_coordinator,
                entity_description,
                optimizer_id,
                device_info,
            )
            for optimizer_id, device_info in optimizer_device_infos.items()
            for entity_description in OPTIMIZER_DETAIL_SENSOR_DESCRIPTIONS
        )

    return entities_to_add


def _emma_sensor_descriptions(
    device: EMMADevice, *, has_battery: bool
) -> list[HuaweiSolarSensorEntityDescription]:
    descriptions = list(EMMA_SENSOR_DESCRIPTIONS)
    if device.supports_system_state:
        descriptions.append(EMMA_SYSTEM_STATE_DESCRIPTION)
    if device.supports_active_alarm_counts:
        descriptions.extend(EMMA_ACTIVE_ALARM_COUNT_DESCRIPTIONS)
    if has_battery:
        descriptions.extend(EMMA_BATTERY_SENSOR_DESCRIPTIONS)
    return descriptions


def create_emma_entities(
    ucs: HuaweiSolarDeviceData, *, has_battery: bool = True
) -> list[SensorEntity]:
    """Create EMMA sensor entities."""
    assert isinstance(ucs.device, EMMADevice)

    entities: list[SensorEntity] = [
        HuaweiSolarSensorEntity(
            ucs.update_coordinator, entity_description, ucs.device_info
        )
        for entity_description in _emma_sensor_descriptions(
            ucs.device, has_battery=has_battery
        )
    ]

    if ucs.configuration_update_coordinator:
        if ucs.device.supports_power_limited_grid_connection:
            entities.append(
                HuaweiSolarSensorEntity(
                    ucs.configuration_update_coordinator,
                    EMMA_EXPORT_CONTROL_MODE_DESCRIPTION,
                    ucs.device_info,
                )
            )
        if has_battery:
            entities.append(
                HuaweiSolarPeriodsSensorEntity(
                    ucs.configuration_update_coordinator,
                    ucs.device,
                    ucs.device_info,
                    register_name=rn.EMMA_TOU_PERIODS,
                    format_period=_huawei_luna2000_period_to_text,
                    entity_registry_enabled_default=False,
                    translation_key="emma_tou_periods",
                )
            )
        if ucs.device.supports_capacity_control:
            entities.append(
                HuaweiSolarPeriodsSensorEntity(
                    ucs.configuration_update_coordinator,
                    ucs.device,
                    ucs.device_info,
                    register_name=rn.EMMA_CAPACITY_CONTROL_PERIODS,
                    format_period=_capacity_control_period_to_text,
                    translation_key="emma_capacity_control_periods",
                )
            )

    return entities


# Not in the public EMMA interface definitions: only created when the EMMA answers them (see EMMADevice).


def _smartguard_sensor_descriptions(
    device: SmartGuardDevice,
) -> list[HuaweiSolarSensorEntityDescription]:
    """Return the sensor descriptions that apply to this SmartGuard."""
    three_phase = device.phase_type == rv.SmartGuardPhaseType.THREE_PHASE
    descriptions: list[HuaweiSolarSensorEntityDescription] = []
    if three_phase:
        descriptions.extend(SMARTGUARD_GRID_VOLTAGE_SENSOR_DESCRIPTIONS)
    descriptions.append(SMARTGUARD_STATUS_SENSOR_DESCRIPTION)
    if device.supports_grid_switchover:
        descriptions.append(SMARTGUARD_TEMPERATURE_SENSOR_DESCRIPTION)
        if three_phase:
            descriptions.extend(SMARTGUARD_BACKUP_LOAD_VOLTAGE_SENSOR_DESCRIPTIONS)
    return descriptions


def create_charger_entities(
    ucs: HuaweiSolarDeviceData,
) -> list[HuaweiSolarSensorEntity]:
    """Create Charger sensor entities."""
    assert isinstance(ucs.device, SChargerDevice)

    entities = [
        HuaweiSolarSensorEntity(
            ucs.update_coordinator, entity_description, ucs.device_info
        )
        for entity_description in CHARGER_SENSOR_DESCRIPTIONS
    ]
    if ucs.configuration_update_coordinator:
        entities.extend(
            HuaweiSolarSensorEntity(
                ucs.configuration_update_coordinator,
                entity_description,
                ucs.device_info,
            )
            for entity_description in CHARGER_CONFIGURATION_SENSOR_DESCRIPTIONS
        )
    return entities


def create_smart_ac_gun_entities(
    ucs: HuaweiSolarDeviceData,
) -> list[HuaweiSolarSensorEntity]:
    """Create SmartAcGun sensor entities."""
    assert isinstance(ucs.device, SmartAcGunDevice)

    return [
        HuaweiSolarSensorEntity(
            ucs.update_coordinator, entity_description, ucs.device_info
        )
        for entity_description in SMART_AC_GUN_SENSOR_DESCRIPTIONS
    ]


def create_smartguard_entities(
    ucs: HuaweiSolarDeviceData,
) -> list[HuaweiSolarSensorEntity]:
    """Create SmartGuard sensor entities."""
    assert isinstance(ucs.device, SmartGuardDevice)

    return [
        HuaweiSolarSensorEntity(
            ucs.update_coordinator, entity_description, ucs.device_info
        )
        for entity_description in _smartguard_sensor_descriptions(ucs.device)
    ]


def create_smartload_entities(
    ucs: HuaweiSolarDeviceData,
) -> list[HuaweiSolarSensorEntity]:
    """Create SmartLoad sensor entities."""
    assert isinstance(ucs.device, SmartLoadDevice)

    return [
        HuaweiSolarSensorEntity(
            ucs.update_coordinator, entity_description, ucs.device_info
        )
        for entity_description in SMARTLOAD_SENSOR_DESCRIPTIONS
    ]


def create_sdongle_entities(
    ucs: HuaweiSolarDeviceData,
) -> list[HuaweiSolarSensorEntity]:
    """Create SDongle sensor entities."""
    assert isinstance(ucs.device, SDongleDevice)

    return [
        HuaweiSolarSensorEntity(
            ucs.update_coordinator, entity_description, ucs.device_info
        )
        for entity_description in SDONGLE_SENSOR_DESCRIPTIONS
    ]


def _meter_sensor_descriptions(
    device: MeterDevice,
) -> tuple[HuaweiSolarSensorEntityDescription, ...]:
    """Return the sensor descriptions for a meter behind a SmartLogger or an EMMA."""
    if isinstance(device.primary_device, EMMADevice):
        return EMMA_METER_SENSOR_DESCRIPTIONS
    return METER_SENSOR_DESCRIPTIONS


def create_meter_entities(
    ucs: HuaweiSolarDeviceData,
) -> list[HuaweiSolarSensorEntity]:
    """Create power-meter sensor entities."""
    assert isinstance(ucs.device, MeterDevice)

    return [
        HuaweiSolarSensorEntity(
            ucs.update_coordinator, entity_description, ucs.device_info
        )
        for entity_description in _meter_sensor_descriptions(ucs.device)
    ]


def create_smartlogger_entities(
    ucs: HuaweiSolarDeviceData,
) -> list[HuaweiSolarSensorEntity]:
    """Create SmartLogger sensor entities."""
    assert isinstance(ucs.device, SmartLoggerDevice)

    entities: list[HuaweiSolarSensorEntity] = [
        HuaweiSolarSensorEntity(
            ucs.update_coordinator, entity_description, ucs.device_info
        )
        for entity_description in SMARTLOGGER_SENSOR_DESCRIPTIONS
    ]
    entities.append(
        HuaweiSolarAlarmSensorEntity(
            ucs.update_coordinator,
            ucs.device_info,
            alarm_registers=HuaweiSolarAlarmSensorEntity.SMARTLOGGER_ALARM_REGISTERS,
            description=HuaweiSolarAlarmSensorEntity.SMARTLOGGER_DESCRIPTION,
        )
    )
    return entities


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HuaweiSolarConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add Huawei Solar entry."""
    device_datas: list[HuaweiSolarDeviceData] = entry.runtime_data
    has_emma = any(
        isinstance(device_data.device, EMMADevice) for device_data in device_datas
    )
    has_inverter_battery = any(
        isinstance(device_data, HuaweiSolarInverterData)
        and device_data.device.battery_type != rv.StorageProductModel.NONE
        for device_data in device_datas
    )

    entities_to_add = []
    for ucs in device_datas:
        if isinstance(ucs, HuaweiSolarInverterData):
            entities_to_add.extend(create_sun2000_entities(ucs, has_emma=has_emma))
        elif isinstance(ucs.device, EMMADevice):
            entities_to_add.extend(
                create_emma_entities(
                    ucs,
                    has_battery=(ucs.device.has_battery or has_inverter_battery),
                )
            )
        elif isinstance(ucs.device, SChargerDevice):
            entities_to_add.extend(create_charger_entities(ucs))
        elif isinstance(ucs.device, SmartAcGunDevice):
            entities_to_add.extend(create_smart_ac_gun_entities(ucs))
        elif isinstance(ucs.device, SmartLoadDevice):
            entities_to_add.extend(create_smartload_entities(ucs))
        elif isinstance(ucs.device, SmartGuardDevice):
            entities_to_add.extend(create_smartguard_entities(ucs))
        elif isinstance(ucs.device, SDongleDevice):
            entities_to_add.extend(create_sdongle_entities(ucs))
        elif isinstance(ucs.device, MeterDevice):
            entities_to_add.extend(create_meter_entities(ucs))
        elif isinstance(ucs.device, SmartLoggerDevice):
            entities_to_add.extend(create_smartlogger_entities(ucs))

    async_add_entities(entities_to_add)


class HuaweiSolarSensorEntity(HuaweiSolarCoordinatorEntity, SensorEntity):
    """Huawei Solar Sensor which receives its data via an DataUpdateCoordinator."""

    entity_description: HuaweiSolarSensorEntityDescription

    def __init__(
        self,
        coordinator: HuaweiSolarUpdateCoordinator,
        description: HuaweiSolarSensorEntityDescription,
        device_info: DeviceInfo | ChildDeviceInfo,
        context: Any = None,
    ) -> None:
        """Batched Huawei Solar Sensor Entity constructor."""
        super().__init__(coordinator, context or description.context)

        self.entity_description = description

        self._attr_device_info = device_info
        self._attr_unique_id = f"{coordinator.device.serial_number}_{description.key}"

    @callback
    @override
    def _async_update_attrs(self) -> None:
        """Update entity attributes from coordinator data."""
        if (
            self.coordinator.data
            and self.entity_description.register_name in self.coordinator.data
        ):
            value = self.coordinator.data[self.entity_description.register_name].value

            if self.entity_description.value_conversion_function:
                value = self.entity_description.value_conversion_function(value)

            if (
                self.entity_description.device_class == SensorDeviceClass.ENUM
                and isinstance(value, Enum)
            ):
                value = value.name.lower()

            self._attr_native_value = value
            self._attr_available = True
        else:
            self._attr_available = False
            self._attr_native_value = None


class HuaweiSolarAlarmSensorEntity(HuaweiSolarSensorEntity):
    """Huawei Solar Sensor for Alarm values.

    These are spread over multiple registers that are received by the DataUpdateCoordinator.
    """

    ALARM_REGISTERS: ClassVar[list[rn.RegisterName]] = [
        rn.ALARM_1,
        rn.ALARM_2,
        rn.ALARM_3,
    ]
    SMARTLOGGER_ALARM_REGISTERS: ClassVar[list[rn.RegisterName]] = [
        rn.SMARTLOGGER_ALARM_1,
        rn.SMARTLOGGER_ALARM_2,
        rn.SMARTLOGGER_ALARM_3,
        rn.SMARTLOGGER_ALARM_4,
        rn.SMARTLOGGER_ALARM_5,
        rn.SMARTLOGGER_ALARM_6,
    ]

    DESCRIPTION = HuaweiSolarSensorEntityDescription(
        key="ALARMS",
        translation_key="alarms",
        entity_category=EntityCategory.DIAGNOSTIC,
    )
    SMARTLOGGER_DESCRIPTION = HuaweiSolarSensorEntityDescription(
        key="SMARTLOGGER_ALARMS",
        translation_key="smartlogger_alarms",
        entity_category=EntityCategory.DIAGNOSTIC,
    )

    def __init__(
        self,
        coordinator: HuaweiSolarUpdateCoordinator,
        device_info: DeviceInfo | ChildDeviceInfo,
        *,
        alarm_registers: list[rn.RegisterName] | None = None,
        description: HuaweiSolarSensorEntityDescription | None = None,
    ) -> None:
        """Huawei Solar Alarm Sensor Entity constructor."""
        self._alarm_registers = alarm_registers or self.ALARM_REGISTERS
        super().__init__(
            coordinator,
            description or self.DESCRIPTION,
            device_info,
            {"register_names": self._alarm_registers},
        )

    @callback
    @override
    def _async_update_attrs(self) -> None:
        """Update entity attributes from coordinator data."""
        available = False

        if self.coordinator.data:
            alarms: list[rv.Alarm] = []
            for alarm_register in self._alarm_registers:
                alarm_result = self.coordinator.data.get(alarm_register)
                if alarm_result:
                    available = True
                    alarms.extend(alarm_result.value)
            if len(alarms) == 0:
                self._attr_native_value = "None"
            else:
                self._attr_native_value = ", ".join(
                    [f"[{alarm.level}] {alarm.id}: {alarm.name}" for alarm in alarms]
                )
        else:
            self._attr_native_value = None

        self._attr_available = available


def _days_effective_to_str(
    days: tuple[bool, bool, bool, bool, bool, bool, bool],
) -> str:
    value = ""
    for i in range(7):  # Sunday is on index 0, but we want to name it day 7
        if days[(i + 1) % 7]:
            value += f"{i + 1}"

    return value


def _time_int_to_str(time: int) -> str:
    return f"{time // 60:02d}:{time % 60:02d}"


def _huawei_luna2000_period_to_text(period: HUAWEI_LUNA2000_TimeOfUsePeriod) -> str:
    return (
        f"{_time_int_to_str(period.start_time)}-{_time_int_to_str(period.end_time)}"
        f"/{_days_effective_to_str(period.days_effective)}"
        f"/{TOU_CHARGE_FLAG_TOKENS[period.charge_flag]}"
    )


def _lg_resu_period_to_text(period: LG_RESU_TimeOfUsePeriod) -> str:
    return (
        f"{_time_int_to_str(period.start_time)}-{_time_int_to_str(period.end_time)}"
        f"/{period.electricity_price}"
    )


def _capacity_control_period_to_text(period: PeakSettingPeriod) -> str:
    return (
        f"{_time_int_to_str(period.start_time)}"
        f"-{_time_int_to_str(period.end_time)}"
        f"/{_days_effective_to_str(period.days_effective)}"
        f"/{period.power}W"
    )


class HuaweiSolarPeriodsSensorEntity[PeriodT](
    HuaweiSolarCoordinatorEntity, SensorEntity
):
    """Huawei Solar Sensor for configured schedule periods.

    It shows the number of configured periods, and has the
    contents of them as extended attributes.
    """

    entity_description: HuaweiSolarSensorEntityDescription

    def __init__(
        self,
        coordinator: HuaweiSolarUpdateCoordinator,
        device: HuaweiSolarDevice,
        device_info: DeviceInfo | ChildDeviceInfo,
        *,
        register_name: rn.RegisterName,
        format_period: Callable[[PeriodT], str],
        entity_registry_enabled_default: bool = True,
        translation_key: str | None = None,
    ) -> None:
        """Huawei Solar Periods Sensor Entity constructor."""
        super().__init__(
            coordinator,
            {"register_names": [register_name]},
        )

        self.entity_description = HuaweiSolarSensorEntityDescription(
            key=register_name,
            translation_key=translation_key,
            entity_registry_enabled_default=entity_registry_enabled_default,
        )

        self._format_period = format_period
        self._attr_device_info = device_info
        self._attr_unique_id = f"{device.serial_number}_{self.entity_description.key}"

    @callback
    @override
    def _async_update_attrs(self) -> None:
        """Update entity attributes from coordinator data."""
        if (
            self.coordinator.data
            and self.entity_description.register_name in self.coordinator.data
        ):
            data: list[PeriodT] = self.coordinator.data[
                self.entity_description.register_name
            ].value

            self._attr_available = True
            self._attr_native_value = len(data)
            self._attr_extra_state_attributes = {
                f"Period {idx + 1}": self._format_period(period)
                for idx, period in enumerate(data)
            }
        else:
            self._attr_available = False
            self._attr_native_value = None
            self._attr_extra_state_attributes = {}


class HuaweiSolarForcibleChargeEntity(HuaweiSolarCoordinatorEntity, SensorEntity):
    """Huawei Solar Sensor for the current forcible charge status."""

    REGISTER_NAMES = (
        rn.STORAGE_FORCIBLE_CHARGE_DISCHARGE_SETTING_MODE,  # is SoC or time the target?
        rn.STORAGE_FORCIBLE_CHARGE_DISCHARGE_WRITE,  # stop/charging/discharging
        rn.STORAGE_FORCIBLE_CHARGE_POWER,
        rn.STORAGE_FORCIBLE_DISCHARGE_POWER,
        rn.STORAGE_FORCED_CHARGING_AND_DISCHARGING_PERIOD,
        rn.STORAGE_FORCIBLE_CHARGE_DISCHARGE_SOC,
    )

    def __init__(
        self,
        coordinator: HuaweiSolarUpdateCoordinator,
        device: HuaweiSolarDevice,
        device_info: DeviceInfo | ChildDeviceInfo,
    ) -> None:
        """Create HuaweiSolarForcibleChargeEntity."""
        super().__init__(
            coordinator,
            {"register_names": self.REGISTER_NAMES},
        )

        self.entity_description = HuaweiSolarSensorEntityDescription(
            key=rn.STORAGE_FORCIBLE_CHARGE_DISCHARGE_WRITE,
            translation_key="forcible_charge_summary",
            device_class=SensorDeviceClass.ENUM,
            options=[
                "stopped",
                "charging_soc",
                "charging_time",
                "discharging_soc",
                "discharging_time",
            ],
        )

        self._attr_device_info = device_info
        self._attr_unique_id = f"{device.serial_number}_{self.entity_description.key}"

    @callback
    @override
    def _async_update_attrs(self) -> None:
        """Update entity attributes from coordinator data."""
        if (
            self.coordinator.data
            and set(self.REGISTER_NAMES) <= self.coordinator.data.keys()
        ):
            mode = self.coordinator.data[
                rn.STORAGE_FORCIBLE_CHARGE_DISCHARGE_WRITE
            ].value
            setting = self.coordinator.data[
                rn.STORAGE_FORCIBLE_CHARGE_DISCHARGE_SETTING_MODE
            ].value
            charge_power = self.coordinator.data[rn.STORAGE_FORCIBLE_CHARGE_POWER].value
            discharge_power = self.coordinator.data[
                rn.STORAGE_FORCIBLE_DISCHARGE_POWER
            ].value
            target_soc = self.coordinator.data[
                rn.STORAGE_FORCIBLE_CHARGE_DISCHARGE_SOC
            ].value
            duration = self.coordinator.data[
                rn.STORAGE_FORCED_CHARGING_AND_DISCHARGING_PERIOD
            ].value

            if mode == rv.StorageForcibleChargeDischarge.STOP:
                value = "stopped"
            elif mode == rv.StorageForcibleChargeDischarge.CHARGE:
                if setting == rv.StorageForcibleChargeDischargeTargetMode.SOC:
                    value = "charging_soc"
                else:
                    value = "charging_time"
            elif mode == rv.StorageForcibleChargeDischarge.DISCHARGE:
                if setting == rv.StorageForcibleChargeDischargeTargetMode.SOC:
                    value = "discharging_soc"
                else:
                    value = "discharging_time"
            else:
                value = None

            self._attr_available = True
            self._attr_native_value = value
            self._attr_extra_state_attributes = {
                "mode": str(mode),
                "setting": str(setting),
                "charge_power": charge_power,
                "discharge_power": discharge_power,
                "target_soc": target_soc,
                "duration": duration,
            }
        else:
            self._attr_available = False
            self._attr_native_value = None
            self._attr_extra_state_attributes = {}


class HuaweiSolarActivePowerControlModeEntity(
    HuaweiSolarCoordinatorEntity, SensorEntity
):
    """Huawei Solar Sensor for the current forcible charge status."""

    REGISTER_NAMES = (
        rn.ACTIVE_POWER_CONTROL_MODE,
        rn.MAXIMUM_FEED_GRID_POWER_WATT,
        rn.MAXIMUM_FEED_GRID_POWER_PERCENT,
    )

    def __init__(
        self,
        coordinator: HuaweiSolarUpdateCoordinator,
        device: HuaweiSolarDevice,
        device_info: DeviceInfo | ChildDeviceInfo,
    ) -> None:
        """Create HuaweiSolarForcibleChargeEntity."""
        super().__init__(
            coordinator,
            {"register_names": self.REGISTER_NAMES},
        )

        self.entity_description = HuaweiSolarSensorEntityDescription(
            key=rn.ACTIVE_POWER_CONTROL_MODE,
            translation_key="active_power_control_mode",
            device_class=SensorDeviceClass.ENUM,
            options=[
                "unlimited",
                "power_limited_percent",
                "power_limited_watt",
                "zero_power",
                "di_active_scheduling",
                "remote_output_control",
            ],
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
        )

        self._attr_device_info = device_info
        self._attr_unique_id = f"{device.serial_number}_{self.entity_description.key}"

    @callback
    @override
    def _async_update_attrs(self) -> None:
        """Update entity attributes from coordinator data."""
        if (
            self.coordinator.data
            and set(self.REGISTER_NAMES) <= self.coordinator.data.keys()
        ):
            mode = self.coordinator.data[rn.ACTIVE_POWER_CONTROL_MODE].value
            maximum_power_watt = self.coordinator.data[
                rn.MAXIMUM_FEED_GRID_POWER_WATT
            ].value
            maximum_power_percent = self.coordinator.data[
                rn.MAXIMUM_FEED_GRID_POWER_PERCENT
            ].value

            value: str | None
            if mode == rv.ActivePowerControlMode.UNLIMITED:
                value = "unlimited"
            elif (
                mode == rv.ActivePowerControlMode.POWER_LIMITED_GRID_CONNECTION_PERCENT
            ):
                value = "power_limited_percent"
            elif mode == rv.ActivePowerControlMode.POWER_LIMITED_GRID_CONNECTION_WATT:
                value = "power_limited_watt"
            elif mode == rv.ActivePowerControlMode.ZERO_POWER_GRID_CONNECTION:
                value = "zero_power"
            elif mode == rv.ActivePowerControlMode.DI_ACTIVE_SCHEDULING:
                value = "di_active_scheduling"
            elif mode == rv.ActivePowerControlMode.REMOTE_OUTPUT_CONTROL:
                value = "remote_output_control"
            else:
                value = None

            self._attr_available = True
            self._attr_native_value = value
            self._attr_extra_state_attributes = {
                "mode": str(mode),
                "maximum_power_watt": maximum_power_watt,
                "maximum_power_percent": maximum_power_percent,
            }
        else:
            self._attr_available = False
            self._attr_native_value = None
            self._attr_extra_state_attributes = {}


class HuaweiSolarOptimizerSensorEntity(
    HuaweiSolarCoordinatorEntity[HuaweiSolarOptimizerUpdateCoordinator],
    SensorEntity,
):
    """Huawei Solar Optimizer Sensor which receives its data via an DataUpdateCoordinator."""

    entity_description: HuaweiSolarSensorEntityDescription

    def __init__(
        self,
        coordinator: HuaweiSolarOptimizerUpdateCoordinator,
        description: HuaweiSolarSensorEntityDescription,
        optimizer_id: int,
        device_info: DeviceInfo,
    ) -> None:
        """Batched Huawei Solar Sensor Entity constructor."""
        super().__init__(coordinator)

        self.entity_description = description
        self.optimizer_id = optimizer_id

        self._attr_device_info = device_info
        self._attr_unique_id = f"{device_info.name}_{description.key}"
        self._attr_available = False

    @callback
    @override
    def _async_update_attrs(self) -> None:
        """Update entity attributes from coordinator data."""
        self._attr_available = (
            self.coordinator.data is not None
            and self.optimizer_id in self.coordinator.data
            # Optimizer data fields only return sensible data when the
            # optimizer is not offline
            and (
                self.entity_description.key == "running_status"
                or self.coordinator.data[self.optimizer_id].running_status
                != OptimizerRunningStatus.OFFLINE
            )
        )

        if (
            self.coordinator.data is not None
            and self.optimizer_id in self.coordinator.data
        ):
            value = getattr(
                self.coordinator.data[self.optimizer_id], self.entity_description.key
            )
            if self.entity_description.value_conversion_function:
                value = self.entity_description.value_conversion_function(value)

            if (
                self.entity_description.device_class == SensorDeviceClass.ENUM
                and isinstance(value, Enum)
            ):
                value = value.name.lower()

            self._attr_native_value = value

        else:
            self._attr_native_value = None


def get_inverter_sensor_registers(device: SUN2000Device) -> set[rn.RegisterName]:
    """Get registers needed for inverter update coordinator."""
    registers = {
        desc.register_name
        for desc in _inverter_sensor_descriptions(device)
        if desc.entity_registry_enabled_default
    }
    registers.update(HuaweiSolarAlarmSensorEntity.ALARM_REGISTERS)
    return registers


def get_power_meter_sensor_registers(device: SUN2000Device) -> set[rn.RegisterName]:
    """Get registers needed for power meter update coordinator."""
    return {
        desc.register_name
        for desc in _power_meter_sensor_descriptions(device)
        if desc.entity_registry_enabled_default
    }


def get_energy_storage_sensor_registers(device: SUN2000Device) -> set[rn.RegisterName]:
    """Get registers needed for energy storage update coordinator."""
    return {
        desc.register_name
        for desc in _energy_storage_sensor_descriptions(device)
        if desc.entity_registry_enabled_default
    }


def _device_sensor_descriptions(
    device: HuaweiSolarDevice,
) -> Sequence[HuaweiSolarSensorEntityDescription]:
    """Return main-coordinator sensor descriptions for non-inverter devices."""
    if isinstance(device, EMMADevice):
        return _emma_sensor_descriptions(device, has_battery=device.has_battery)
    if isinstance(device, SChargerDevice):
        return CHARGER_SENSOR_DESCRIPTIONS
    if isinstance(device, SmartAcGunDevice):
        return SMART_AC_GUN_SENSOR_DESCRIPTIONS
    if isinstance(device, SDongleDevice):
        return SDONGLE_SENSOR_DESCRIPTIONS
    if isinstance(device, MeterDevice):
        return _meter_sensor_descriptions(device)
    if isinstance(device, SmartGuardDevice):
        return _smartguard_sensor_descriptions(device)
    if isinstance(device, SmartLoadDevice):
        return SMARTLOAD_SENSOR_DESCRIPTIONS
    if isinstance(device, SmartLoggerDevice):
        return SMARTLOGGER_SENSOR_DESCRIPTIONS
    return ()


def get_device_sensor_registers(device: HuaweiSolarDevice) -> set[rn.RegisterName]:
    """Get registers needed for non-inverter device update coordinator."""
    registers = {
        desc.register_name
        for desc in _device_sensor_descriptions(device)
        if desc.entity_registry_enabled_default
    }
    if isinstance(device, SmartLoggerDevice):
        registers.update(HuaweiSolarAlarmSensorEntity.SMARTLOGGER_ALARM_REGISTERS)
    return registers


def get_configuration_sensor_registers(
    device: HuaweiSolarDevice, *, has_write_permission: bool = False
) -> set[rn.RegisterName]:
    """Get registers for configuration sensor entities."""
    registers: set[rn.RegisterName] = set()
    if isinstance(device, SUN2000Device):
        has_emma = isinstance(device.primary_device, EMMADevice)
        if (
            not isinstance(device.primary_device, (EMMADevice, SmartLoggerDevice))
            and has_write_permission
        ):
            registers.update(HuaweiSolarActivePowerControlModeEntity.REGISTER_NAMES)
        if device.battery_type != rv.StorageProductModel.NONE:
            if (
                not has_emma
                and device.battery_type == rv.StorageProductModel.HUAWEI_LUNA2000
            ):
                registers.add(
                    rn.STORAGE_HUAWEI_LUNA2000_TIME_OF_USE_CHARGING_AND_DISCHARGING_PERIODS
                )
            elif not has_emma and device.battery_type == rv.StorageProductModel.LG_RESU:
                registers.add(rn.STORAGE_LG_RESU_TIME_OF_USE_PRICE_PERIODS)
            registers.update(HuaweiSolarForcibleChargeEntity.REGISTER_NAMES)
            if device.supports_capacity_control:
                registers.add(rn.STORAGE_CAPACITY_CONTROL_PERIODS)
    elif isinstance(device, EMMADevice):
        if device.supports_capacity_control:
            registers.add(rn.EMMA_CAPACITY_CONTROL_PERIODS)
    elif isinstance(device, SChargerDevice):
        registers.update(
            desc.register_name
            for desc in CHARGER_CONFIGURATION_SENSOR_DESCRIPTIONS
            if desc.entity_registry_enabled_default
        )
    return registers
