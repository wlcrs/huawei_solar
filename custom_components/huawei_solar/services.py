"""The Huawei Solar services."""

from __future__ import annotations

import functools
import logging
import re
from calendar import monthrange
from collections.abc import Callable, Coroutine
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Literal, TypedDict, TypeVar

import homeassistant.helpers.config_validation as cv
import probatio as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_DATE, ATTR_DEVICE_ID, UnitOfEnergy
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import Undefined
from homeassistant.util.json import JsonObjectType
from tmodbus.exceptions import IllegalDataValueError, IllegalFunctionError

from huawei_solar import (
    ActiveAlarm,
    EMMADevice,
    FileNotReadyError,
    HistoryAlarm,
    HuaweiSolarDevice,
    PerformanceRequestType,
    ReadException,
    RegisterName,
    SUN2000Device,
    register_names as rn,
    register_values as rv,
)
from huawei_solar.modbus_client import FILE_BUSY_EXCEPTION_CODES, MAX_U32
from huawei_solar.register_definitions.periods import (
    ChargeDischargePeriod,
    ChargeFlag,
    HUAWEI_LUNA2000_TimeOfUsePeriod,
    LG_RESU_TimeOfUsePeriod,
    PeakSettingPeriod,
)

from .const import (
    CONF_ENABLE_PARAMETER_CONFIGURATION,
    DOMAIN,
    SERVICE_FORCIBLE_CHARGE,
    SERVICE_FORCIBLE_CHARGE_SOC,
    SERVICE_FORCIBLE_DISCHARGE,
    SERVICE_FORCIBLE_DISCHARGE_SOC,
    SERVICE_GET_ALARMS,
    SERVICE_GET_PERFORMANCE_HISTORY,
    SERVICE_RESET_MAXIMUM_FEED_GRID_POWER,
    SERVICE_SET_CAPACITY_CONTROL_PERIODS,
    SERVICE_SET_DI_ACTIVE_POWER_SCHEDULING,
    SERVICE_SET_FIXED_CHARGE_PERIODS,
    SERVICE_SET_MAXIMUM_FEED_GRID_POWER,
    SERVICE_SET_MAXIMUM_FEED_GRID_POWER_PERCENT,
    SERVICE_SET_TOU_PERIODS,
    SERVICE_SET_ZERO_POWER_GRID_CONNECTION,
    SERVICE_STOP_FORCIBLE_CHARGE,
    SERVICES,
    TOU_CHARGE_FLAG_TOKENS,
)
from .types import (
    HuaweiSolarConfigEntry,
    HuaweiSolarDeviceData,
    HuaweiSolarInverterData,
    async_call_with_device_error_handling,
)

ALL_SERVICES = list(SERVICES)

DATA_DEVICE_ID = "device_id"
DATA_POWER = "power"
DATA_POWER_PERCENTAGE = "power_percentage"
DATA_DURATION = "duration"
DATA_TARGET_SOC = "target_soc"
DATA_PERIODS = "periods"
DATA_HISTORY_DAYS = "history_days"
DATA_SERIES = "series"

_LOGGER = logging.getLogger(__name__)


#############################################
# Device validation and retrieval functions #
#############################################

T = TypeVar("T", bound=HuaweiSolarDevice)


@callback
def _get_call_device_id(call: ServiceCall) -> str:
    """Extract a single device_id string from service call data."""
    raw_device_id = call.data[ATTR_DEVICE_ID]
    if isinstance(raw_device_id, list):
        if not raw_device_id:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_device_id",
                translation_placeholders={"device_id": ""},
            )
        return raw_device_id[0]
    return raw_device_id


@callback
def async_get_entry_id_for_service_call(
    call: ServiceCall,
    *,
    requires_write: bool = True,
) -> tuple[dr.DeviceEntry | dr.ChildDeviceEntry, HuaweiSolarConfigEntry]:
    """Get the entry ID related to a service call (by device ID)."""
    device_registry = dr.async_get(call.hass)
    device_id = _get_call_device_id(call)
    if (device_entry := device_registry.async_get(device_id)) is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_device_id",
            translation_placeholders={"device_id": device_id},
        )

    if (
        device_entry.config_entry_id is None
        or (
            entry := call.hass.config_entries.async_get_entry(
                device_entry.config_entry_id
            )
        )
        is None
        or entry.domain != DOMAIN
    ):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="config_entry_not_found",
            translation_placeholders={"device_id": device_id},
        )

    if entry.state is not ConfigEntryState.LOADED:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="entry_not_loaded",
            translation_placeholders={"entry": entry.title},
        )

    if requires_write and not entry.data.get(
        CONF_ENABLE_PARAMETER_CONFIGURATION, False
    ):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="parameter_configuration_not_enabled",
            translation_placeholders={"entry": entry.title},
        )

    return (device_entry, entry)


@callback
def _get_device_data(
    call: ServiceCall,
    *,
    requires_write: bool = True,
) -> HuaweiSolarDeviceData:
    """Return the HuaweiSolarDeviceData associated with the device_id in the service call."""
    device_entry, entry = async_get_entry_id_for_service_call(
        call, requires_write=requires_write
    )

    device_datas: list[HuaweiSolarDeviceData] = entry.runtime_data
    for dd in device_datas:
        assert dd.device_info.identifiers is not Undefined
        for identifier in dd.device_info.identifiers:
            for device_identifier in device_entry.identifiers:
                if identifier == device_identifier:
                    return dd
        if dd.ha_device_id == device_entry.id:
            return dd

    raise ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="ha_device_not_found",
        translation_placeholders={"device_id": device_entry.id},
    )


@callback
def _get_device_of_type_data[T](
    call: ServiceCall, device_type: type[T], *, requires_write: bool = True
) -> HuaweiSolarDeviceData:
    dd = _get_device_data(call, requires_write=requires_write)
    if not isinstance(dd.device, device_type):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="wrong_device_type",
            translation_placeholders={
                "device_id": _get_call_device_id(call),
                "expected_type": device_type.__name__,
                "actual_type": type(dd.device).__name__,
            },
        )
    return dd


@callback
def get_emma_device(call: ServiceCall) -> HuaweiSolarDeviceData:
    """Return the HuaweiEMMABridge associated with the emma device_id in the service call."""
    return _get_device_of_type_data(call, EMMADevice)


DEVICE_SCHEMA = vol.Schema(
    {
        DATA_DEVICE_ID: vol.Any(cv.string, vol.All(cv.ensure_list, [cv.string])),
    }
)


def _whole_number(value: Any) -> int:
    """Accept whole numbers, including the integral floats of a number selector."""
    if isinstance(value, bool):
        raise vol.Invalid("expected a whole number")
    if isinstance(value, float):
        if not value.is_integer():
            raise vol.Invalid("expected a whole number")
        return int(value)
    if not isinstance(value, (int, str)):
        raise vol.Invalid("expected a whole number")
    return vol.Coerce(int)(value)


GET_ALARMS_SCHEMA = DEVICE_SCHEMA.extend(
    {
        vol.Optional(DATA_HISTORY_DAYS, default=0): vol.All(
            _whole_number, vol.Range(min=0, max=30)
        ),
    },
    required=True,
)


@callback
def _get_battery_device_data(call: ServiceCall) -> HuaweiSolarInverterData:
    """Return the HuaweiSolarDeviceData associated with the device_id in the service call."""
    device_entry, entry = async_get_entry_id_for_service_call(call)

    device_datas: list[HuaweiSolarDeviceData] = entry.runtime_data
    for dd in device_datas:
        if not isinstance(dd, HuaweiSolarInverterData):
            continue
        if not dd.connected_energy_storage:
            continue
        assert dd.connected_energy_storage.identifiers is not Undefined
        if not dd.connected_energy_storage.identifiers.isdisjoint(
            device_entry.identifiers
        ):
            if isinstance(dd.device.primary_device, EMMADevice) and (
                call.service
                not in (SERVICE_FORCIBLE_CHARGE_SOC, SERVICE_STOP_FORCIBLE_CHARGE)
            ):
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="emma_no_direct_battery_control",
                    translation_placeholders={
                        "device_id": _get_call_device_id(call),
                    },
                )
            if dd.device.battery_type == rv.StorageProductModel.NONE:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="no_battery_connected",
                    translation_placeholders={
                        "device_id": _get_call_device_id(call),
                    },
                )
            return dd

    # If the device ID belongs to a known non-battery device (inverter or EMMA), give a specific error
    for dd in device_datas:
        assert dd.device_info.identifiers is not Undefined
        for identifier in dd.device_info.identifiers:
            for device_identifier in device_entry.identifiers:
                if identifier == device_identifier:
                    raise ServiceValidationError(
                        translation_domain=DOMAIN,
                        translation_key="wrong_device_type",
                        translation_placeholders={
                            "device_id": _get_call_device_id(call),
                            "expected_type": "Batteries",
                            "actual_type": type(dd.device).__name__,
                        },
                    )
        if dd.ha_device_id == device_entry.id:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="wrong_device_type",
                translation_placeholders={
                    "device_id": _get_call_device_id(call),
                    "expected_type": "Batteries",
                    "actual_type": type(dd.device).__name__,
                },
            )

    raise ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="ha_device_not_found",
        translation_placeholders={"device_id": device_entry.id},
    )


@callback
def get_battery_device_data(call: ServiceCall) -> HuaweiSolarInverterData:
    """Return the HuaweiSolarInverterData associated with the battery device_id in the service call."""
    return _get_battery_device_data(call)


BATTERY_DEVICE_SCHEMA = DEVICE_SCHEMA


@callback
def get_inverter_data(
    call: ServiceCall, *, requires_write: bool = True
) -> HuaweiSolarInverterData:
    """Return the HuaweiSolarBridge associated with the inverter device_id in the service call."""
    dd = _get_device_of_type_data(call, SUN2000Device, requires_write=requires_write)
    assert isinstance(dd, HuaweiSolarInverterData)
    return dd


###################################################
# Service schemas and schema validation functions #
###################################################

INVERTER_DEVICE_SCHEMA = DEVICE_SCHEMA


PERFORMANCE_HISTORY_PERIODS = {
    PerformanceRequestType.HOUR_POWER: "day",
    PerformanceRequestType.DAY_POWER: "month",
    PerformanceRequestType.MONTH_POWER: "year",
    PerformanceRequestType.BATTERY_CHARGE_DAY_POWER: "month",
    PerformanceRequestType.BATTERY_DISCHARGE_DAY_POWER: "month",
}

PERFORMANCE_HISTORY_SCHEMA = DEVICE_SCHEMA.extend(
    {
        vol.Required(DATA_SERIES): vol.In(
            [series.name.lower() for series in PERFORMANCE_HISTORY_PERIODS]
        ),
        vol.Required(ATTR_DATE): cv.date,
    },
    required=True,
)


FORCIBLE_CHARGE_BASE_SCHEMA = DEVICE_SCHEMA.extend(
    {
        vol.Required(DATA_POWER): cv.positive_int,
    }
)

DURATION_SCHEMA = FORCIBLE_CHARGE_BASE_SCHEMA.extend(
    {vol.Required(DATA_DURATION): vol.All(vol.Coerce(int), vol.Range(min=1, max=1440))}
)

SOC_SCHEMA = FORCIBLE_CHARGE_BASE_SCHEMA.extend(
    {
        vol.Required(DATA_TARGET_SOC): vol.All(
            vol.Coerce(float), vol.Range(min=0, max=100)
        )
    }
)

MAXIMUM_FEED_GRID_POWER_SCHEMA = {
    vol.Required(DATA_POWER): vol.All(vol.Coerce(int), vol.Range(min=-1000)),
}


MAXIMUM_FEED_GRID_POWER_PERCENTAGE_SCHEMA = {
    vol.Required(DATA_POWER_PERCENTAGE): vol.All(
        vol.Coerce(int), vol.Range(min=0, max=100)
    ),
}


PERIODS_FORMAT_MESSAGE = (
    "expected one period per line, in the format from the action's description"
)

# The parsers read one period per line, so every period must end with a line break
# or be the last one.
HUAWEI_LUNA2000_TOU_PATTERN = (
    r"([0-2]\d:\d\d-[0-2]\d:\d\d/[1-7]{0,7}/[+&-](?:\n|\Z)){0,14}"
)
# The decimals are only matched after a dot. With \d+\.?\d* a long run of digits can
# be split in many ways, which makes a failing match very slow.
LG_RESU_TOU_PATTERN = r"([0-2]\d:\d\d-[0-2]\d:\d\d/\d+(?:\.\d*)?(?:\n|\Z)){0,14}"
TOU_CHARGE_FLAGS_BY_TOKEN = {
    token: flag for flag, token in TOU_CHARGE_FLAG_TOKENS.items()
}

SET_TOU_PERIODS_SCHEMA = DEVICE_SCHEMA.extend(
    {
        vol.Required(DATA_PERIODS): vol.All(
            cv.string,
            vol.Match(
                rf"\A({HUAWEI_LUNA2000_TOU_PATTERN}|{LG_RESU_TOU_PATTERN})\Z",
                msg=PERIODS_FORMAT_MESSAGE,
            ),
        )
    }
)

BATTERY_TOU_PERIODS_SCHEMA = SET_TOU_PERIODS_SCHEMA
EMMA_TOU_PERIODS_SCHEMA = SET_TOU_PERIODS_SCHEMA

CAPACITY_CONTROL_PERIODS_PATTERN = (
    r"([0-2]\d:\d\d-[0-2]\d:\d\d/[1-7]{1,7}/\d+W(?:\n|\Z)){0,14}"
)

CAPACITY_CONTROL_PERIODS_SCHEMA = BATTERY_DEVICE_SCHEMA.extend(
    {
        vol.Required(DATA_PERIODS): vol.All(
            cv.string,
            vol.Match(
                rf"\A{CAPACITY_CONTROL_PERIODS_PATTERN}\Z", msg=PERIODS_FORMAT_MESSAGE
            ),
        )
    }
)

FIXED_CHARGE_PERIODS_PATTERN = r"([0-2]\d:\d\d-[0-2]\d:\d\d/\d+W(?:\n|\Z)){0,10}"

FIXED_CHARGE_PERIODS_SCHEMA = BATTERY_DEVICE_SCHEMA.extend(
    {
        vol.Required(DATA_PERIODS): vol.All(
            cv.string,
            vol.Match(
                rf"\A{FIXED_CHARGE_PERIODS_PATTERN}\Z", msg=PERIODS_FORMAT_MESSAGE
            ),
        )
    }
)


def _parse_days_effective(
    days_text: str,
) -> tuple[bool, bool, bool, bool, bool, bool, bool]:
    days = [False, False, False, False, False, False, False]
    for day in days_text:
        days[int(day) % 7] = True

    return (
        days[0],
        days[1],
        days[2],
        days[3],
        days[4],
        days[5],
        days[6],
    )


def _parse_time(value: str) -> int:
    hours_str, minutes_str = value.split(":")
    hours = int(hours_str)
    minutes = int(minutes_str)

    if not (
        (0 <= hours <= 23 and 0 <= minutes <= 59) or (hours == 24 and minutes == 0)
    ):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_time",
            translation_placeholders={"time": value},
        )
    return hours * 60 + minutes


async def _validate_power_value(
    power: Any, dd: HuaweiSolarDeviceData, max_value_key: rn.RegisterName
) -> int:
    # this already checked by voluptuous:
    assert isinstance(power, int)

    maximum_active_power = (await dd.device.get(max_value_key)).value

    if not power <= maximum_active_power:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="power_exceeds_maximum",
            translation_placeholders={"max_power": str(maximum_active_power)},
        )

    return power


def _parse_huawei_luna2000_periods(
    text: str, *, allow_discharge_to_grid_and_load: bool = False
) -> list[HUAWEI_LUNA2000_TimeOfUsePeriod]:
    result = []
    for line in text.splitlines():
        start_end_time_str, days_effective_str, charge_flag_str = line.split("/")
        start_time_str, end_time_str = start_end_time_str.split("-")
        charge_flag = TOU_CHARGE_FLAGS_BY_TOKEN[charge_flag_str]
        if (
            charge_flag == ChargeFlag.DISCHARGE_TO_GRID_AND_LOAD
            and not allow_discharge_to_grid_and_load
        ):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="tou_discharge_to_grid_and_load_not_supported",
            )

        result.append(
            HUAWEI_LUNA2000_TimeOfUsePeriod(
                _parse_time(start_time_str),
                _parse_time(end_time_str),
                charge_flag,
                _parse_days_effective(days_effective_str),
            )
        )

    return result


def _parse_lg_resu_periods(text: str) -> list[LG_RESU_TimeOfUsePeriod]:
    result = []
    for line in text.splitlines():
        start_end_time_str, energy_price = line.split("/")
        start_time_str, end_time_str = start_end_time_str.split("-")

        result.append(
            LG_RESU_TimeOfUsePeriod(
                _parse_time(start_time_str),
                _parse_time(end_time_str),
                float(energy_price),
            )
        )

    return result


###################################
# Service handler implementations #
###################################


def _alarm_response(alarm: ActiveAlarm | HistoryAlarm) -> JsonObjectType:
    """Return the JSON representation shared by active and historical alarms."""
    return {
        "equip_id": alarm.equip_id,
        "alarm_id": alarm.alarm_id,
        "name": alarm.name,
        "level": alarm.effective_level.name.lower(),
        "reason_id": alarm.reason_id,
        "alarm_param": alarm.alarm_param,
        "slot": alarm.slot,
        "cabinet": alarm.cabinet,
        "occur_time": alarm.occur_time.isoformat(),
        "recover_time": (
            alarm.recover_time.isoformat() if isinstance(alarm, HistoryAlarm) else None
        ),
        "manual_clear": alarm.manual_clear,
    }


async def get_alarms(service_call: ServiceCall) -> ServiceResponse:
    """Read active alarms and optional history for one device."""
    device = _get_device_data(service_call, requires_write=False).device
    history_days = service_call.data[DATA_HISTORY_DAYS]
    history: list[HistoryAlarm] = []
    try:
        active = await device.get_active_alarms()
        if history_days:
            end = datetime.now(UTC)
            history = await device.get_history_alarms(
                end - timedelta(days=history_days), end
            )
    except ReadException as err:
        if (
            isinstance(err, FileNotReadyError)
            or err.modbus_exception_code in FILE_BUSY_EXCEPTION_CODES
        ):
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="alarm_file_busy"
            ) from err
        if err.modbus_exception_code == IllegalFunctionError.error_code:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="alarm_file_unsupported"
            ) from err
        raise

    return {
        "active": [_alarm_response(alarm) for alarm in active],
        "history": [_alarm_response(alarm) for alarm in history],
    }


def _performance_history_window(day: date, period: str) -> tuple[int, int]:
    """Return one inclusive calendar period in device-local wall-clock seconds."""
    first = last = day
    if period == "month":
        first = day.replace(day=1)
        last = day.replace(day=monthrange(day.year, day.month)[1])
    elif period == "year":
        first = day.replace(month=1, day=1)
        last = day.replace(month=12, day=31)

    # The wire format encodes the inverter's wall clock as if it were UTC.
    # Passing these integers keeps the window independent of HA's time zone.
    start = int(datetime.combine(first, time.min, UTC).timestamp())
    end = int(datetime.combine(last, time(23, 59, 59), UTC).timestamp())
    if start < 0 or end > MAX_U32:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="performance_history_date_out_of_range",
        )
    return start, end


async def get_performance_history(service_call: ServiceCall) -> ServiceResponse:
    """Read one period of the selected energy series from an inverter."""
    inverter = get_inverter_data(service_call, requires_write=False).device
    series = PerformanceRequestType[service_call.data[DATA_SERIES].upper()]
    start, end = _performance_history_window(
        service_call.data[ATTR_DATE], PERFORMANCE_HISTORY_PERIODS[series]
    )
    try:
        points = await inverter.get_performance_data(series, start, end)
    except ReadException as err:
        if err.modbus_exception_code != IllegalDataValueError.error_code:
            raise
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="performance_history_rejected",
        ) from err

    return {
        "points": [
            {
                "timestamp": point.time.isoformat(),
                "value": point.value,
                "unit": UnitOfEnergy.KILO_WATT_HOUR,
            }
            for point in points
        ]
    }


@callback
def _request_configuration_refresh(
    service_call: ServiceCall, dd: HuaweiSolarDeviceData
) -> None:
    """Schedule a configuration refresh without blocking the service call."""
    if not dd.configuration_update_coordinator:
        return
    _, entry = async_get_entry_id_for_service_call(service_call)
    entry.async_create_background_task(
        service_call.hass,
        dd.configuration_update_coordinator.async_request_refresh(),
        "Refresh Huawei Solar configuration",
    )


async def _async_start_forcible_charge_discharge(
    service_call: ServiceCall,
    *,
    power_register: rn.RegisterName,
    max_power_register: rn.RegisterName,
    action: rv.StorageForcibleChargeDischarge,
    target_mode: rv.StorageForcibleChargeDischargeTargetMode,
    target_register: rn.RegisterName,
    target_value_key: str,
) -> None:
    """Start a forcible charge or discharge on the battery."""
    dd = get_battery_device_data(service_call)
    power = await _validate_power_value(
        service_call.data[DATA_POWER], dd, max_power_register
    )

    await dd.device.set(power_register, power)
    await dd.device.set(target_register, service_call.data[target_value_key])
    await dd.device.set(
        rn.STORAGE_FORCIBLE_CHARGE_DISCHARGE_SETTING_MODE,
        target_mode,
    )
    await dd.device.set(
        rn.STORAGE_FORCIBLE_CHARGE_DISCHARGE_WRITE,
        action,
    )

    # Request a refresh without awaiting to avoid deadlocks between the
    # transport communication lock and the device update lock. The
    # coordinator will perform the refresh in the background.
    _request_configuration_refresh(service_call, dd)


async def forcible_charge(service_call: ServiceCall) -> None:
    """Start a forcible charge on the battery."""
    await _async_start_forcible_charge_discharge(
        service_call,
        power_register=rn.STORAGE_FORCIBLE_CHARGE_POWER,
        max_power_register=rn.STORAGE_MAXIMUM_CHARGE_POWER,
        action=rv.StorageForcibleChargeDischarge.CHARGE,
        target_mode=rv.StorageForcibleChargeDischargeTargetMode.TIME,
        target_register=rn.STORAGE_FORCED_CHARGING_AND_DISCHARGING_PERIOD,
        target_value_key=DATA_DURATION,
    )


async def forcible_discharge(service_call: ServiceCall) -> None:
    """Start a forcible discharge on the battery."""
    await _async_start_forcible_charge_discharge(
        service_call,
        power_register=rn.STORAGE_FORCIBLE_DISCHARGE_POWER,
        max_power_register=rn.STORAGE_MAXIMUM_DISCHARGE_POWER,
        action=rv.StorageForcibleChargeDischarge.DISCHARGE,
        target_mode=rv.StorageForcibleChargeDischargeTargetMode.TIME,
        target_register=rn.STORAGE_FORCED_CHARGING_AND_DISCHARGING_PERIOD,
        target_value_key=DATA_DURATION,
    )


async def forcible_charge_soc(service_call: ServiceCall) -> None:
    """Start a forcible charge on the battery until the target SOC is hit."""
    await _async_start_forcible_charge_discharge(
        service_call,
        power_register=rn.STORAGE_FORCIBLE_CHARGE_POWER,
        max_power_register=rn.STORAGE_MAXIMUM_CHARGE_POWER,
        action=rv.StorageForcibleChargeDischarge.CHARGE,
        target_mode=rv.StorageForcibleChargeDischargeTargetMode.SOC,
        target_register=rn.STORAGE_FORCIBLE_CHARGE_DISCHARGE_SOC,
        target_value_key=DATA_TARGET_SOC,
    )


async def forcible_discharge_soc(service_call: ServiceCall) -> None:
    """Start a forcible discharge on the battery until the target SOC is hit."""
    await _async_start_forcible_charge_discharge(
        service_call,
        power_register=rn.STORAGE_FORCIBLE_DISCHARGE_POWER,
        max_power_register=rn.STORAGE_MAXIMUM_DISCHARGE_POWER,
        action=rv.StorageForcibleChargeDischarge.DISCHARGE,
        target_mode=rv.StorageForcibleChargeDischargeTargetMode.SOC,
        target_register=rn.STORAGE_FORCIBLE_CHARGE_DISCHARGE_SOC,
        target_value_key=DATA_TARGET_SOC,
    )


async def async_stop_forcible_charge(device: HuaweiSolarDevice) -> None:
    """Stop a forcible charge or discharge on the given device."""
    await device.set(
        rn.STORAGE_FORCIBLE_CHARGE_DISCHARGE_WRITE,
        rv.StorageForcibleChargeDischarge.STOP,
    )
    await device.set(rn.STORAGE_FORCIBLE_CHARGE_POWER, 0)
    await device.set(rn.STORAGE_FORCIBLE_DISCHARGE_POWER, 0)
    await device.set(
        rn.STORAGE_FORCED_CHARGING_AND_DISCHARGING_PERIOD,
        0,
    )
    await device.set(
        rn.STORAGE_FORCIBLE_CHARGE_DISCHARGE_SETTING_MODE,
        rv.StorageForcibleChargeDischargeTargetMode.TIME,
    )


async def stop_forcible_charge(service_call: ServiceCall) -> None:
    """Stop a forcible charge or discharge."""
    dd = get_battery_device_data(service_call)
    await async_stop_forcible_charge(dd.device)

    _request_configuration_refresh(service_call, dd)


class _PowerControlRegisters(TypedDict):
    MODE_REGISTER: RegisterName
    POWER_WATT_REGISTER: RegisterName
    POWER_PERCENT_REGISTER: RegisterName


PowerControlManagerType = Literal["inverter", "emma"]

POWER_CONTROL_REGISTERS: dict[PowerControlManagerType, _PowerControlRegisters] = {
    "inverter": {
        "MODE_REGISTER": rn.ACTIVE_POWER_CONTROL_MODE,
        "POWER_WATT_REGISTER": rn.MAXIMUM_FEED_GRID_POWER_WATT,
        "POWER_PERCENT_REGISTER": rn.MAXIMUM_FEED_GRID_POWER_PERCENT,
    },
    "emma": {
        "MODE_REGISTER": rn.EMMA_POWER_CONTROL_MODE_AT_GRID_CONNECTION_POINT,
        "POWER_WATT_REGISTER": rn.EMMA_MAXIMUM_FEED_GRID_POWER_WATT,
        "POWER_PERCENT_REGISTER": rn.EMMA_MAXIMUM_FEED_GRID_POWER_PERCENT,
    },
}


def _get_power_control_device_data(
    service_call: ServiceCall,
) -> tuple[HuaweiSolarDeviceData, PowerControlManagerType]:
    dd = _get_device_data(service_call)
    if isinstance(dd.device, EMMADevice):
        return dd, "emma"
    if isinstance(dd.device, SUN2000Device):
        return dd, "inverter"

    raise ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="wrong_device_type",
        translation_placeholders={
            "device_id": _get_call_device_id(service_call),
            "expected_type": "SUN2000Device or EMMADevice",
            "actual_type": type(dd.device).__name__,
        },
    )


async def _async_set_power_control_zero(
    service_call: ServiceCall, mode: rv.ActivePowerControlMode
) -> None:
    """Set Active Power Control mode and reset power limits to 0."""
    dd, manager_type = _get_power_control_device_data(service_call)

    await dd.device.set(POWER_CONTROL_REGISTERS[manager_type]["MODE_REGISTER"], mode)
    await dd.device.set(POWER_CONTROL_REGISTERS[manager_type]["POWER_WATT_REGISTER"], 0)
    await dd.device.set(
        POWER_CONTROL_REGISTERS[manager_type]["POWER_PERCENT_REGISTER"], 0
    )

    _request_configuration_refresh(service_call, dd)


async def reset_maximum_feed_grid_power(
    service_call: ServiceCall,
) -> None:
    """Set Active Power Control to 'Unlimited'."""
    await _async_set_power_control_zero(
        service_call, rv.ActivePowerControlMode.UNLIMITED
    )


# only available for inverters
async def set_di_active_power_scheduling(service_call: ServiceCall) -> None:
    """Set Active Power Control to 'DI active scheduling'."""
    dd = get_inverter_data(service_call)
    await dd.device.set(
        rn.ACTIVE_POWER_CONTROL_MODE,
        rv.ActivePowerControlMode.DI_ACTIVE_SCHEDULING,
    )
    await dd.device.set(rn.MAXIMUM_FEED_GRID_POWER_WATT, 0)
    await dd.device.set(
        rn.MAXIMUM_FEED_GRID_POWER_PERCENT,
        0,
    )

    _request_configuration_refresh(service_call, dd)


async def set_zero_power_grid_connection(
    service_call: ServiceCall,
) -> None:
    """Set Active Power Control to 'Zero-Power Grid Connection'."""
    await _async_set_power_control_zero(
        service_call, rv.ActivePowerControlMode.ZERO_POWER_GRID_CONNECTION
    )


async def set_maximum_feed_grid_power(
    service_call: ServiceCall,
) -> None:
    """Set Active Power Control to 'Power-limited grid connection' with the given wattage."""
    dd, manager_type = _get_power_control_device_data(service_call)
    if manager_type == "emma":
        # The EMMA has no P_MAX register (it is an inverter register), so there
        # is nothing to validate against. The schema already enforces the minimum.
        power = service_call.data[DATA_POWER]
    else:
        power = await _validate_power_value(service_call.data[DATA_POWER], dd, rn.P_MAX)

    await dd.device.set(
        POWER_CONTROL_REGISTERS[manager_type]["POWER_WATT_REGISTER"], power
    )
    await dd.device.set(
        POWER_CONTROL_REGISTERS[manager_type]["MODE_REGISTER"],
        rv.ActivePowerControlMode.POWER_LIMITED_GRID_CONNECTION_WATT,
    )

    _request_configuration_refresh(service_call, dd)


async def set_maximum_feed_grid_power_percentage(
    service_call: ServiceCall,
) -> None:
    """Set Active Power Control to 'Power-limited grid connection' with the given percentage."""
    dd, manager_type = _get_power_control_device_data(service_call)
    power_percentage = service_call.data[DATA_POWER_PERCENTAGE]

    await dd.device.set(
        POWER_CONTROL_REGISTERS[manager_type]["POWER_PERCENT_REGISTER"],
        power_percentage,
    )
    await dd.device.set(
        POWER_CONTROL_REGISTERS[manager_type]["MODE_REGISTER"],
        rv.ActivePowerControlMode.POWER_LIMITED_GRID_CONNECTION_PERCENT,
    )

    _request_configuration_refresh(service_call, dd)


@callback
def _is_emma_device(call: ServiceCall) -> bool:
    """Check if the service call targets an EMMA device."""
    device_entry, entry = async_get_entry_id_for_service_call(call)
    device_datas: list[HuaweiSolarDeviceData] = entry.runtime_data
    return any(
        isinstance(dd.device, EMMADevice) and dd.ha_device_id == device_entry.id
        for dd in device_datas
    )


async def set_tou_periods(service_call: ServiceCall) -> None:
    """Set the TOU periods."""
    if _is_emma_device(service_call):
        await set_emma_tou_periods(service_call)
        return

    await set_battery_tou_periods(service_call)


async def set_battery_tou_periods(
    service_call: ServiceCall,
) -> None:
    """Set the TOU periods of the battery."""

    dd = get_battery_device_data(service_call)

    if dd.device.battery_type == rv.StorageProductModel.HUAWEI_LUNA2000:
        if not re.fullmatch(
            HUAWEI_LUNA2000_TOU_PATTERN, service_call.data[DATA_PERIODS]
        ):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_periods_format",
                translation_placeholders={
                    "periods": str(service_call.data[DATA_PERIODS]),
                },
            )
        await dd.device.set(
            rn.STORAGE_HUAWEI_LUNA2000_TIME_OF_USE_CHARGING_AND_DISCHARGING_PERIODS,
            _parse_huawei_luna2000_periods(
                service_call.data[DATA_PERIODS],
                allow_discharge_to_grid_and_load=dd.device.supports_tou_discharge_to_grid_and_load,
            ),
        )
    elif dd.device.battery_type == rv.StorageProductModel.LG_RESU:
        if not re.fullmatch(LG_RESU_TOU_PATTERN, service_call.data[DATA_PERIODS]):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_periods_format",
                translation_placeholders={
                    "periods": str(service_call.data[DATA_PERIODS]),
                },
            )
        await dd.device.set(
            rn.STORAGE_LG_RESU_TIME_OF_USE_PRICE_PERIODS,
            _parse_lg_resu_periods(service_call.data[DATA_PERIODS]),
        )
    else:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="unsupported_battery_type",
            translation_placeholders={
                "device_id": _get_call_device_id(service_call),
            },
        )

    _request_configuration_refresh(service_call, dd)


async def set_emma_tou_periods(
    service_call: ServiceCall,
) -> None:
    """Set the TOU periods of a battery controlled by an EMMA."""

    dd = get_emma_device(service_call)

    if not re.fullmatch(HUAWEI_LUNA2000_TOU_PATTERN, service_call.data[DATA_PERIODS]):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_periods_format",
            translation_placeholders={
                "periods": str(service_call.data[DATA_PERIODS]),
            },
        )
    await dd.device.set(
        rn.EMMA_TOU_PERIODS,
        _parse_huawei_luna2000_periods(service_call.data[DATA_PERIODS]),
    )

    _request_configuration_refresh(service_call, dd)


def _parse_capacity_control_periods(text: str) -> list[PeakSettingPeriod]:
    result = []
    for line in text.splitlines():
        start_end_time_str, days_str, wattage_str = line.split("/")
        start_time_str, end_time_str = start_end_time_str.split("-")

        result.append(
            PeakSettingPeriod(
                _parse_time(start_time_str),
                _parse_time(end_time_str),
                int(wattage_str[:-1]),
                _parse_days_effective(days_str),
            )
        )
    return result


async def set_capacity_control_periods(service_call: ServiceCall) -> None:
    """Set the Capacity Control Periods of the battery or EMMA."""
    is_emma = _is_emma_device(service_call)
    dd = (
        get_emma_device(service_call)
        if is_emma
        else get_battery_device_data(service_call)
    )
    assert isinstance(dd.device, EMMADevice | SUN2000Device)

    if not dd.device.supports_capacity_control:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="capacity_control_not_supported",
            translation_placeholders={
                "device_id": _get_call_device_id(service_call),
            },
        )

    if not re.fullmatch(
        CAPACITY_CONTROL_PERIODS_PATTERN, service_call.data[DATA_PERIODS]
    ):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_periods_format",
            translation_placeholders={
                "periods": str(service_call.data[DATA_PERIODS]),
            },
        )

    register_name = (
        rn.EMMA_CAPACITY_CONTROL_PERIODS
        if is_emma
        else rn.STORAGE_CAPACITY_CONTROL_PERIODS
    )
    await dd.device.set(
        register_name,
        _parse_capacity_control_periods(service_call.data[DATA_PERIODS]),
    )

    _request_configuration_refresh(service_call, dd)


def _parse_fixed_charge_periods(text: str) -> list[ChargeDischargePeriod]:
    result = []
    for line in text.splitlines():
        start_end_time_str, wattage_str = line.split("/")
        start_time_str, end_time_str = start_end_time_str.split("-")

        result.append(
            ChargeDischargePeriod(
                _parse_time(start_time_str),
                _parse_time(end_time_str),
                int(wattage_str[:-1]),
            )
        )
    return result


async def set_fixed_charge_periods(service_call: ServiceCall) -> None:
    """Set the fixed charging periods of the battery."""
    dd = get_battery_device_data(service_call)

    if dd.device.battery_type != rv.StorageProductModel.LG_RESU:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="battery_not_lg_resu",
            translation_placeholders={
                "device_id": _get_call_device_id(service_call),
            },
        )

    if not re.fullmatch(FIXED_CHARGE_PERIODS_PATTERN, service_call.data[DATA_PERIODS]):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_periods_format",
            translation_placeholders={
                "periods": str(service_call.data[DATA_PERIODS]),
            },
        )

    await dd.device.set(
        rn.STORAGE_FIXED_CHARGING_AND_DISCHARGING_PERIODS,
        _parse_fixed_charge_periods(service_call.data[DATA_PERIODS]),
    )

    _request_configuration_refresh(service_call, dd)


def _wrap_device_errors[T](
    func: Callable[[ServiceCall], Coroutine[Any, Any, T]],
) -> Callable[[ServiceCall], Coroutine[Any, Any, T]]:
    """Translate device communication errors to HomeAssistantError."""

    @functools.wraps(func)
    async def _wrapper(service_call: ServiceCall) -> T:
        return await async_call_with_device_error_handling(func(service_call))

    return _wrapper


def async_setup_services(
    hass: HomeAssistant,
) -> None:
    """Huawei Solar Services Setup."""
    if hass.services.has_service(DOMAIN, SERVICE_RESET_MAXIMUM_FEED_GRID_POWER):
        return

    service_registrations: tuple[
        tuple[str, Callable[[ServiceCall], Coroutine[Any, Any, None]], vol.Schema], ...
    ] = (
        (
            SERVICE_RESET_MAXIMUM_FEED_GRID_POWER,
            reset_maximum_feed_grid_power,
            DEVICE_SCHEMA,
        ),
        (
            SERVICE_SET_ZERO_POWER_GRID_CONNECTION,
            set_zero_power_grid_connection,
            DEVICE_SCHEMA,
        ),
        (
            SERVICE_SET_MAXIMUM_FEED_GRID_POWER,
            set_maximum_feed_grid_power,
            DEVICE_SCHEMA.extend(MAXIMUM_FEED_GRID_POWER_SCHEMA),
        ),
        (
            SERVICE_SET_MAXIMUM_FEED_GRID_POWER_PERCENT,
            set_maximum_feed_grid_power_percentage,
            DEVICE_SCHEMA.extend(MAXIMUM_FEED_GRID_POWER_PERCENTAGE_SCHEMA),
        ),
        (
            SERVICE_SET_DI_ACTIVE_POWER_SCHEDULING,
            set_di_active_power_scheduling,
            DEVICE_SCHEMA,
        ),
        (SERVICE_SET_TOU_PERIODS, set_tou_periods, SET_TOU_PERIODS_SCHEMA),
        (SERVICE_FORCIBLE_CHARGE, forcible_charge, DURATION_SCHEMA),
        (SERVICE_FORCIBLE_DISCHARGE, forcible_discharge, DURATION_SCHEMA),
        (SERVICE_FORCIBLE_CHARGE_SOC, forcible_charge_soc, SOC_SCHEMA),
        (SERVICE_FORCIBLE_DISCHARGE_SOC, forcible_discharge_soc, SOC_SCHEMA),
        (SERVICE_STOP_FORCIBLE_CHARGE, stop_forcible_charge, DEVICE_SCHEMA),
        (
            SERVICE_SET_FIXED_CHARGE_PERIODS,
            set_fixed_charge_periods,
            FIXED_CHARGE_PERIODS_SCHEMA,
        ),
        (
            SERVICE_SET_CAPACITY_CONTROL_PERIODS,
            set_capacity_control_periods,
            CAPACITY_CONTROL_PERIODS_SCHEMA,
        ),
    )

    for service_name, handler, schema in service_registrations:
        hass.services.async_register(
            DOMAIN,
            service_name,
            _wrap_device_errors(handler),
            schema=schema,
        )

    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_ALARMS,
        _wrap_device_errors(get_alarms),
        schema=GET_ALARMS_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )

    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_PERFORMANCE_HISTORY,
        _wrap_device_errors(get_performance_history),
        schema=PERFORMANCE_HISTORY_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
