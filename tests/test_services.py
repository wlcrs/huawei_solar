"""Tests for Huawei Solar services."""

from __future__ import annotations

import re
import time
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, call

import pytest
import voluptuous as vol
from homeassistant.const import ATTR_DATE, ATTR_DEVICE_ID, UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from huawei_solar import (
    ActiveAlarm,
    ConnectionInterruptedException,
    FileNotReadyError,
    HistoryAlarm,
    PerformanceDataPoint,
    PerformanceRequestType,
    ReadException,
    Result,
    TimeOfUsePeriodsException,
    register_names as rn,
    register_values as rv,
)
from huawei_solar.register_definitions.periods import (
    ChargeDischargePeriod,
    ChargeFlag,
    HUAWEI_LUNA2000_TimeOfUsePeriod,
    LG_RESU_TimeOfUsePeriod,
    PeakSettingPeriod,
)
from tmodbus.exceptions import IllegalDataValueError, IllegalFunctionError

from custom_components.huawei_solar.const import (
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
)
from custom_components.huawei_solar.services import (
    LG_RESU_TOU_PATTERN,
    SET_TOU_PERIODS_SCHEMA,
)

from .conftest import (
    as_mock,
    make_config_entry,
    make_emma_device,
    make_sdongle_device,
    make_sun2000_device,
    setup_integration,
)


def _device_id(
    device_registry: dr.DeviceRegistry, identifier: str, entry_id: str
) -> str:
    dev = device_registry.async_get_device_by_identifier((DOMAIN, identifier), entry_id)
    assert dev is not None
    return dev.id


async def test_service_device_validation_and_write_permission_gate(
    hass: HomeAssistant, device_registry: dr.DeviceRegistry
) -> None:
    """Test invalid device_id, disabled parameter configuration, and wrong device type errors."""
    device = make_sun2000_device(
        battery_1_type=rv.StorageProductModel.HUAWEI_LUNA2000,
    )
    entry = make_config_entry(enable_parameter_configuration=False)
    await setup_integration(hass, entry, device)

    inv_id = _device_id(device_registry, device.serial_number, entry.entry_id)

    # Unknown device_id
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_RESET_MAXIMUM_FEED_GRID_POWER,
            {ATTR_DEVICE_ID: "nonexistent-device-id"},
            blocking=True,
        )

    # Write service blocked when parameter configuration is disabled
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_RESET_MAXIMUM_FEED_GRID_POWER,
            {ATTR_DEVICE_ID: inv_id},
            blocking=True,
        )

    # Read-only get_alarms succeeds even when parameter configuration is disabled
    response = await hass.services.async_call(
        DOMAIN,
        SERVICE_GET_ALARMS,
        {ATTR_DEVICE_ID: inv_id},
        blocking=True,
        return_response=True,
    )
    assert response == {"active": [], "history": []}


async def test_forcible_charge_discharge_and_stop_services(
    hass: HomeAssistant, device_registry: dr.DeviceRegistry
) -> None:
    """Test forcible_charge, forcible_discharge, SOC variants, power limit check, and stop."""
    device = make_sun2000_device(
        battery_1_type=rv.StorageProductModel.HUAWEI_LUNA2000,
        registers={
            rn.STORAGE_MAXIMUM_CHARGE_POWER: Result(5000, "W"),
            rn.STORAGE_MAXIMUM_DISCHARGE_POWER: Result(4000, "W"),
        },
    )
    entry = make_config_entry(enable_parameter_configuration=True)
    await setup_integration(hass, entry, device)

    inv_id = _device_id(device_registry, device.serial_number, entry.entry_id)
    bat_id = _device_id(
        device_registry,
        f"{device.serial_number}/connected_energy_storage",
        entry.entry_id,
    )

    # Passing inverter device_id instead of battery device_id raises wrong_device_type
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_FORCIBLE_CHARGE,
            {ATTR_DEVICE_ID: inv_id, "power": 2000, "duration": 30},
            blocking=True,
        )

    # Exceeding max charge power raises ServiceValidationError
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_FORCIBLE_CHARGE,
            {ATTR_DEVICE_ID: bat_id, "power": 6000, "duration": 30},
            blocking=True,
        )

    # forcible_charge
    as_mock(device.set).reset_mock()
    await hass.services.async_call(
        DOMAIN,
        SERVICE_FORCIBLE_CHARGE,
        {ATTR_DEVICE_ID: bat_id, "power": 2500, "duration": 60},
        blocking=True,
    )
    assert as_mock(device.set).await_args_list == [
        call(rn.STORAGE_FORCIBLE_CHARGE_POWER, 2500),
        call(rn.STORAGE_FORCED_CHARGING_AND_DISCHARGING_PERIOD, 60),
        call(
            rn.STORAGE_FORCIBLE_CHARGE_DISCHARGE_SETTING_MODE,
            rv.StorageForcibleChargeDischargeTargetMode.TIME,
        ),
        call(
            rn.STORAGE_FORCIBLE_CHARGE_DISCHARGE_WRITE,
            rv.StorageForcibleChargeDischarge.CHARGE,
        ),
    ]

    # forcible_discharge
    as_mock(device.set).reset_mock()
    await hass.services.async_call(
        DOMAIN,
        SERVICE_FORCIBLE_DISCHARGE,
        {ATTR_DEVICE_ID: bat_id, "power": 3000, "duration": 45},
        blocking=True,
    )
    assert as_mock(device.set).await_args_list == [
        call(rn.STORAGE_FORCIBLE_DISCHARGE_POWER, 3000),
        call(rn.STORAGE_FORCED_CHARGING_AND_DISCHARGING_PERIOD, 45),
        call(
            rn.STORAGE_FORCIBLE_CHARGE_DISCHARGE_SETTING_MODE,
            rv.StorageForcibleChargeDischargeTargetMode.TIME,
        ),
        call(
            rn.STORAGE_FORCIBLE_CHARGE_DISCHARGE_WRITE,
            rv.StorageForcibleChargeDischarge.DISCHARGE,
        ),
    ]

    # forcible_charge_soc
    as_mock(device.set).reset_mock()
    await hass.services.async_call(
        DOMAIN,
        SERVICE_FORCIBLE_CHARGE_SOC,
        {ATTR_DEVICE_ID: bat_id, "power": 2000, "target_soc": 90.0},
        blocking=True,
    )
    assert as_mock(device.set).await_args_list == [
        call(rn.STORAGE_FORCIBLE_CHARGE_POWER, 2000),
        call(rn.STORAGE_FORCIBLE_CHARGE_DISCHARGE_SOC, 90.0),
        call(
            rn.STORAGE_FORCIBLE_CHARGE_DISCHARGE_SETTING_MODE,
            rv.StorageForcibleChargeDischargeTargetMode.SOC,
        ),
        call(
            rn.STORAGE_FORCIBLE_CHARGE_DISCHARGE_WRITE,
            rv.StorageForcibleChargeDischarge.CHARGE,
        ),
    ]

    # forcible_discharge_soc
    as_mock(device.set).reset_mock()
    await hass.services.async_call(
        DOMAIN,
        SERVICE_FORCIBLE_DISCHARGE_SOC,
        {ATTR_DEVICE_ID: bat_id, "power": 2000, "target_soc": 20.0},
        blocking=True,
    )
    assert as_mock(device.set).await_args_list == [
        call(rn.STORAGE_FORCIBLE_DISCHARGE_POWER, 2000),
        call(rn.STORAGE_FORCIBLE_CHARGE_DISCHARGE_SOC, 20.0),
        call(
            rn.STORAGE_FORCIBLE_CHARGE_DISCHARGE_SETTING_MODE,
            rv.StorageForcibleChargeDischargeTargetMode.SOC,
        ),
        call(
            rn.STORAGE_FORCIBLE_CHARGE_DISCHARGE_WRITE,
            rv.StorageForcibleChargeDischarge.DISCHARGE,
        ),
    ]

    # stop_forcible_charge
    as_mock(device.set).reset_mock()
    await hass.services.async_call(
        DOMAIN,
        SERVICE_STOP_FORCIBLE_CHARGE,
        {ATTR_DEVICE_ID: bat_id},
        blocking=True,
    )
    assert as_mock(device.set).await_args_list == [
        call(
            rn.STORAGE_FORCIBLE_CHARGE_DISCHARGE_WRITE,
            rv.StorageForcibleChargeDischarge.STOP,
        ),
        call(rn.STORAGE_FORCIBLE_CHARGE_POWER, 0),
        call(rn.STORAGE_FORCIBLE_DISCHARGE_POWER, 0),
        call(rn.STORAGE_FORCED_CHARGING_AND_DISCHARGING_PERIOD, 0),
        call(
            rn.STORAGE_FORCIBLE_CHARGE_DISCHARGE_SETTING_MODE,
            rv.StorageForcibleChargeDischargeTargetMode.TIME,
        ),
    ]


async def test_battery_behind_emma_service_restrictions(
    hass: HomeAssistant, device_registry: dr.DeviceRegistry
) -> None:
    """Test battery behind EMMA blocks direct forcible_charge but allows forcible_charge_soc & stop."""
    emma = make_emma_device(unit_id=0)
    inverter = make_sun2000_device(
        unit_id=1,
        primary_device=emma,
        battery_1_type=rv.StorageProductModel.HUAWEI_LUNA2000,
        registers={rn.STORAGE_MAXIMUM_CHARGE_POWER: Result(5000, "W")},
    )
    entry = make_config_entry(
        unique_id=emma.serial_number,
        title=emma.model_name,
        slave_ids=[0, 1],
        enable_parameter_configuration=True,
    )
    await setup_integration(hass, entry, emma, sub_devices={1: inverter})

    bat_id = _device_id(
        device_registry,
        f"{inverter.serial_number}/connected_energy_storage",
        entry.entry_id,
    )

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_FORCIBLE_CHARGE,
            {ATTR_DEVICE_ID: bat_id, "power": 2000, "duration": 30},
            blocking=True,
        )

    await hass.services.async_call(
        DOMAIN,
        SERVICE_FORCIBLE_CHARGE_SOC,
        {ATTR_DEVICE_ID: bat_id, "power": 2000, "target_soc": 80.0},
        blocking=True,
    )
    await hass.services.async_call(
        DOMAIN,
        SERVICE_STOP_FORCIBLE_CHARGE,
        {ATTR_DEVICE_ID: bat_id},
        blocking=True,
    )


async def test_active_power_control_services_inverter_and_emma(
    hass: HomeAssistant, device_registry: dr.DeviceRegistry
) -> None:
    """Test active power feed-in services on SUN2000, EMMA, and unsupported SDongle."""
    emma = make_emma_device(unit_id=0)
    inverter = make_sun2000_device(
        unit_id=1,
        primary_device=emma,
        registers={rn.P_MAX: Result(10000, "W")},
    )
    dongle = make_sdongle_device(unit_id=100, primary_device=emma)
    entry = make_config_entry(
        unique_id=emma.serial_number,
        title=emma.model_name,
        slave_ids=[0, 1, 100],
        enable_parameter_configuration=True,
    )
    await setup_integration(hass, entry, emma, sub_devices={1: inverter, 100: dongle})

    emma_id = _device_id(device_registry, emma.serial_number, entry.entry_id)
    inv_id = _device_id(device_registry, inverter.serial_number, entry.entry_id)
    dongle_id = _device_id(device_registry, dongle.serial_number, entry.entry_id)

    # Unsupported device type
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_RESET_MAXIMUM_FEED_GRID_POWER,
            {ATTR_DEVICE_ID: dongle_id},
            blocking=True,
        )

    # Inverter: reset, zero power, watt limit (+ P_MAX check), percent limit, DI scheduling
    await hass.services.async_call(
        DOMAIN,
        SERVICE_RESET_MAXIMUM_FEED_GRID_POWER,
        {ATTR_DEVICE_ID: inv_id},
        blocking=True,
    )
    assert as_mock(inverter.set).await_args_list == [
        call(rn.ACTIVE_POWER_CONTROL_MODE, rv.ActivePowerControlMode.UNLIMITED),
        call(rn.MAXIMUM_FEED_GRID_POWER_WATT, 0),
        call(rn.MAXIMUM_FEED_GRID_POWER_PERCENT, 0),
    ]

    as_mock(inverter.set).reset_mock()
    await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_ZERO_POWER_GRID_CONNECTION,
        {ATTR_DEVICE_ID: inv_id},
        blocking=True,
    )
    assert as_mock(inverter.set).await_args_list == [
        call(
            rn.ACTIVE_POWER_CONTROL_MODE,
            rv.ActivePowerControlMode.ZERO_POWER_GRID_CONNECTION,
        ),
        call(rn.MAXIMUM_FEED_GRID_POWER_WATT, 0),
        call(rn.MAXIMUM_FEED_GRID_POWER_PERCENT, 0),
    ]

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_MAXIMUM_FEED_GRID_POWER,
            {ATTR_DEVICE_ID: inv_id, "power": 15000},
            blocking=True,
        )

    as_mock(inverter.set).reset_mock()
    await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_MAXIMUM_FEED_GRID_POWER,
        {ATTR_DEVICE_ID: inv_id, "power": 5000},
        blocking=True,
    )
    assert as_mock(inverter.set).await_args_list == [
        call(rn.MAXIMUM_FEED_GRID_POWER_WATT, 5000),
        call(
            rn.ACTIVE_POWER_CONTROL_MODE,
            rv.ActivePowerControlMode.POWER_LIMITED_GRID_CONNECTION_WATT,
        ),
    ]

    as_mock(inverter.set).reset_mock()
    await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_MAXIMUM_FEED_GRID_POWER_PERCENT,
        {ATTR_DEVICE_ID: inv_id, "power_percentage": 60},
        blocking=True,
    )
    assert as_mock(inverter.set).await_args_list == [
        call(rn.MAXIMUM_FEED_GRID_POWER_PERCENT, 60),
        call(
            rn.ACTIVE_POWER_CONTROL_MODE,
            rv.ActivePowerControlMode.POWER_LIMITED_GRID_CONNECTION_PERCENT,
        ),
    ]

    as_mock(inverter.set).reset_mock()
    await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_DI_ACTIVE_POWER_SCHEDULING,
        {ATTR_DEVICE_ID: inv_id},
        blocking=True,
    )
    assert as_mock(inverter.set).await_args_list == [
        call(
            rn.ACTIVE_POWER_CONTROL_MODE,
            rv.ActivePowerControlMode.DI_ACTIVE_SCHEDULING,
        ),
        call(rn.MAXIMUM_FEED_GRID_POWER_WATT, 0),
        call(rn.MAXIMUM_FEED_GRID_POWER_PERCENT, 0),
    ]

    # EMMA: watt & percent limits use EMMA registers, DI scheduling rejected
    await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_MAXIMUM_FEED_GRID_POWER,
        {ATTR_DEVICE_ID: emma_id, "power": 12000},
        blocking=True,
    )
    assert as_mock(emma.set).await_args_list == [
        call(rn.EMMA_MAXIMUM_FEED_GRID_POWER_WATT, 12000),
        call(
            rn.EMMA_POWER_CONTROL_MODE_AT_GRID_CONNECTION_POINT,
            rv.ActivePowerControlMode.POWER_LIMITED_GRID_CONNECTION_WATT,
        ),
    ]

    as_mock(emma.set).reset_mock()
    await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_MAXIMUM_FEED_GRID_POWER_PERCENT,
        {ATTR_DEVICE_ID: emma_id, "power_percentage": 75},
        blocking=True,
    )
    assert as_mock(emma.set).await_args_list == [
        call(rn.EMMA_MAXIMUM_FEED_GRID_POWER_PERCENT, 75),
        call(
            rn.EMMA_POWER_CONTROL_MODE_AT_GRID_CONNECTION_POINT,
            rv.ActivePowerControlMode.POWER_LIMITED_GRID_CONNECTION_PERCENT,
        ),
    ]

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_DI_ACTIVE_POWER_SCHEDULING,
            {ATTR_DEVICE_ID: emma_id},
            blocking=True,
        )


async def test_tou_capacity_control_and_fixed_charge_period_services(
    hass: HomeAssistant, device_registry: dr.DeviceRegistry
) -> None:
    """Test TOU, capacity control, and fixed charge period parsing, writes, and validation."""
    luna_inv = make_sun2000_device(
        unit_id=1,
        serial_number="LUNA_INV",
        battery_1_type=rv.StorageProductModel.HUAWEI_LUNA2000,
        supports_capacity_control=True,
        supports_tou_discharge_to_grid_and_load=False,
    )
    lg_inv = make_sun2000_device(
        unit_id=2,
        serial_number="LG_INV",
        battery_1_type=rv.StorageProductModel.LG_RESU,
        supports_capacity_control=False,
        primary_device=luna_inv,
    )
    entry = make_config_entry(
        unique_id=luna_inv.serial_number,
        slave_ids=[1, 2],
        enable_parameter_configuration=True,
    )
    await setup_integration(hass, entry, luna_inv, sub_devices={2: lg_inv})

    luna_bat_id = _device_id(
        device_registry,
        f"{luna_inv.serial_number}/connected_energy_storage",
        entry.entry_id,
    )
    lg_bat_id = _device_id(
        device_registry,
        f"{lg_inv.serial_number}/connected_energy_storage",
        entry.entry_id,
    )

    # LUNA2000 TOU periods
    await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_TOU_PERIODS,
        {
            ATTR_DEVICE_ID: luna_bat_id,
            "periods": "00:00-06:00/1234567/+\n17:00-21:00/12345/-",
        },
        blocking=True,
    )
    as_mock(luna_inv.set).assert_awaited_once_with(
        rn.STORAGE_HUAWEI_LUNA2000_TIME_OF_USE_CHARGING_AND_DISCHARGING_PERIODS,
        [
            HUAWEI_LUNA2000_TimeOfUsePeriod(
                0,
                360,
                ChargeFlag.CHARGE,
                (True, True, True, True, True, True, True),
            ),
            HUAWEI_LUNA2000_TimeOfUsePeriod(
                1020,
                1260,
                ChargeFlag.DISCHARGE,
                (False, True, True, True, True, True, False),
            ),
        ],
    )

    # '&' rejected when supports_tou_discharge_to_grid_and_load is False
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_TOU_PERIODS,
            {ATTR_DEVICE_ID: luna_bat_id, "periods": "17:00-21:00/12345/&"},
            blocking=True,
        )

    # '&' accepted when supported
    luna_inv.__dict__["supports_tou_discharge_to_grid_and_load"] = True
    as_mock(luna_inv.set).reset_mock()
    await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_TOU_PERIODS,
        {ATTR_DEVICE_ID: luna_bat_id, "periods": "17:00-21:00/12345/&"},
        blocking=True,
    )
    as_mock(luna_inv.set).assert_awaited_once()

    # Invalid time (25:00) and wrong format (LG format on LUNA2000)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_TOU_PERIODS,
            {ATTR_DEVICE_ID: luna_bat_id, "periods": "25:00-26:00/1/+"},
            blocking=True,
        )
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_TOU_PERIODS,
            {ATTR_DEVICE_ID: luna_bat_id, "periods": "00:00-06:00/0.25"},
            blocking=True,
        )

    # LG RESU TOU periods
    await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_TOU_PERIODS,
        {ATTR_DEVICE_ID: lg_bat_id, "periods": "00:00-06:00/0.15\n17:00-21:00/0.35"},
        blocking=True,
    )
    as_mock(lg_inv.set).assert_awaited_once_with(
        rn.STORAGE_LG_RESU_TIME_OF_USE_PRICE_PERIODS,
        [
            LG_RESU_TimeOfUsePeriod(0, 360, 0.15),
            LG_RESU_TimeOfUsePeriod(1020, 1260, 0.35),
        ],
    )

    # Capacity control periods: supported on LUNA, unsupported on LG
    as_mock(luna_inv.set).reset_mock()
    await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_CAPACITY_CONTROL_PERIODS,
        {ATTR_DEVICE_ID: luna_bat_id, "periods": "17:00-20:00/12345/2500W"},
        blocking=True,
    )
    as_mock(luna_inv.set).assert_awaited_once_with(
        rn.STORAGE_CAPACITY_CONTROL_PERIODS,
        [
            PeakSettingPeriod(
                1020,
                1200,
                2500,
                (False, True, True, True, True, True, False),
            )
        ],
    )
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_CAPACITY_CONTROL_PERIODS,
            {ATTR_DEVICE_ID: lg_bat_id, "periods": "17:00-20:00/12345/2500W"},
            blocking=True,
        )

    # Fixed charge periods: LG succeeds, LUNA rejected
    as_mock(lg_inv.set).reset_mock()
    await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_FIXED_CHARGE_PERIODS,
        {ATTR_DEVICE_ID: lg_bat_id, "periods": "01:00-04:00/3000W"},
        blocking=True,
    )
    as_mock(lg_inv.set).assert_awaited_once_with(
        rn.STORAGE_FIXED_CHARGING_AND_DISCHARGING_PERIODS,
        [ChargeDischargePeriod(60, 240, 3000)],
    )
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_FIXED_CHARGE_PERIODS,
            {ATTR_DEVICE_ID: luna_bat_id, "periods": "01:00-04:00/3000W"},
            blocking=True,
        )


@pytest.mark.parametrize(
    ("battery_type", "service", "periods"),
    [
        (
            rv.StorageProductModel.HUAWEI_LUNA2000,
            SERVICE_SET_TOU_PERIODS,
            ["00:00-06:00/1234567/+", "06:00-12:00/1234567/-"],
        ),
        (
            rv.StorageProductModel.LG_RESU,
            SERVICE_SET_TOU_PERIODS,
            ["00:00-06:00/0.10", "06:00-12:00/0.20"],
        ),
        (
            rv.StorageProductModel.HUAWEI_LUNA2000,
            SERVICE_SET_CAPACITY_CONTROL_PERIODS,
            ["00:00-06:00/1234567/5000W", "06:00-12:00/1234567/0W"],
        ),
        (
            rv.StorageProductModel.LG_RESU,
            SERVICE_SET_FIXED_CHARGE_PERIODS,
            ["00:00-06:00/1000W", "06:00-12:00/500W"],
        ),
    ],
)
async def test_periods_must_be_on_separate_lines(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    battery_type: rv.StorageProductModel,
    service: str,
    periods: list[str],
) -> None:
    """Periods on one line are rejected with a clear message; a final line break is fine."""
    device = make_sun2000_device(
        unit_id=1, battery_1_type=battery_type, supports_capacity_control=True
    )
    entry = make_config_entry(enable_parameter_configuration=True)
    await setup_integration(hass, entry, device)
    battery_id = _device_id(
        device_registry,
        f"{device.serial_number}/connected_energy_storage",
        entry.entry_id,
    )

    with pytest.raises(vol.Invalid, match="one period per line"):
        await hass.services.async_call(
            DOMAIN,
            service,
            {ATTR_DEVICE_ID: battery_id, "periods": "".join(periods)},
            blocking=True,
        )
    as_mock(device.set).assert_not_awaited()

    for text in ("\n".join(periods), "\n".join(periods) + "\n"):
        as_mock(device.set).reset_mock()
        await hass.services.async_call(
            DOMAIN,
            service,
            {ATTR_DEVICE_ID: battery_id, "periods": text},
            blocking=True,
        )
        as_mock(device.set).assert_awaited_once()
        assert len(as_mock(device.set).await_args_list[0].args[1]) == 2


@pytest.mark.parametrize(
    ("price", "valid"),
    [
        ("0", True),
        ("12", True),
        ("12.", True),
        ("0.25", True),
        ("", False),
        (".25", False),
        ("1.2.3", False),
        ("0.25x", False),
    ],
)
def test_lg_resu_tou_price_format(price: str, valid: bool) -> None:
    """The price is a number with optional decimals."""
    match = re.fullmatch(LG_RESU_TOU_PATTERN, f"00:00-06:00/{price}")
    assert (match is not None) is valid


def test_long_tou_price_is_rejected_quickly() -> None:
    """A long run of digits must not block the event loop."""
    data = {ATTR_DEVICE_ID: "device", "periods": f"00:00-06:00/{'1' * 20_000}x"}

    start = time.perf_counter()
    with pytest.raises(vol.Invalid, match="one period per line"):
        SET_TOU_PERIODS_SCHEMA(data)
    assert time.perf_counter() - start < 1


async def test_emma_tou_and_capacity_control_periods(
    hass: HomeAssistant, device_registry: dr.DeviceRegistry
) -> None:
    """Test TOU and capacity control period services routed to an EMMA device."""
    emma = make_emma_device(unit_id=0, supports_capacity_control=True)
    entry = make_config_entry(
        unique_id=emma.serial_number,
        title=emma.model_name,
        slave_ids=[0],
        enable_parameter_configuration=True,
    )
    await setup_integration(hass, entry, emma)

    emma_id = _device_id(device_registry, emma.serial_number, entry.entry_id)

    await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_TOU_PERIODS,
        {ATTR_DEVICE_ID: emma_id, "periods": "00:00-05:00/1234567/+"},
        blocking=True,
    )
    as_mock(emma.set).assert_awaited_once_with(
        rn.EMMA_TOU_PERIODS,
        [
            HUAWEI_LUNA2000_TimeOfUsePeriod(
                0,
                300,
                ChargeFlag.CHARGE,
                (True, True, True, True, True, True, True),
            )
        ],
    )

    as_mock(emma.set).reset_mock()
    await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_CAPACITY_CONTROL_PERIODS,
        {ATTR_DEVICE_ID: emma_id, "periods": "18:00-21:00/12345/3000W"},
        blocking=True,
    )
    as_mock(emma.set).assert_awaited_once_with(
        rn.EMMA_CAPACITY_CONTROL_PERIODS,
        [
            PeakSettingPeriod(
                1080,
                1260,
                3000,
                (False, True, True, True, True, True, False),
            )
        ],
    )


async def test_get_alarms_service_and_errors(
    hass: HomeAssistant, device_registry: dr.DeviceRegistry
) -> None:
    """Test get_alarms returns formatted active & history alarms and maps errors."""
    device = make_sun2000_device()
    occur = datetime(2026, 12, 20, 10, 30, 0, tzinfo=UTC)
    recover = datetime(2026, 12, 20, 11, 0, 0, tzinfo=UTC)
    device.__dict__["get_active_alarms"] = AsyncMock(
        return_value=[
            ActiveAlarm(
                serial_no=1,
                equip_id=1,
                alarm_id=2001,
                occur_time=occur,
                alarm_param=0,
                control_word=0,
                reason_id=1,
                topn=False,
                location=False,
                slot=None,
                cabinet=None,
                reason_raw=1,
            )
        ]
    )
    device.__dict__["get_history_alarms"] = AsyncMock(
        return_value=[
            HistoryAlarm(
                serial_no=2,
                equip_id=1,
                alarm_id=2002,
                occur_time=occur,
                recover_time=recover,
                alarm_param=0,
                control_word=0,
                reason_id=2,
                topn=False,
                location=False,
                slot=1,
                cabinet=0,
                reason_raw=2,
            )
        ]
    )
    entry = make_config_entry(enable_parameter_configuration=False)
    await setup_integration(hass, entry, device)
    inv_id = _device_id(device_registry, device.serial_number, entry.entry_id)

    raw_response = await hass.services.async_call(
        DOMAIN,
        SERVICE_GET_ALARMS,
        {ATTR_DEVICE_ID: inv_id, "history_days": 7},
        blocking=True,
        return_response=True,
    )
    assert isinstance(raw_response, dict)
    response: dict[str, Any] = raw_response
    assert len(response["active"]) == 1
    assert response["active"][0]["alarm_id"] == 2001
    assert response["active"][0]["recover_time"] is None
    assert len(response["history"]) == 1
    assert response["history"][0]["alarm_id"] == 2002
    assert response["history"][0]["recover_time"] == recover.isoformat()

    # FileNotReadyError -> HomeAssistantError
    device.__dict__["get_active_alarms"] = AsyncMock(
        side_effect=FileNotReadyError("busy")
    )
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_GET_ALARMS,
            {ATTR_DEVICE_ID: inv_id},
            blocking=True,
            return_response=True,
        )

    # IllegalFunctionError -> ServiceValidationError
    device.__dict__["get_active_alarms"] = AsyncMock(
        side_effect=ReadException(
            "unsupported", modbus_exception_code=IllegalFunctionError.error_code
        )
    )
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_GET_ALARMS,
            {ATTR_DEVICE_ID: inv_id},
            blocking=True,
            return_response=True,
        )


async def test_get_performance_history_service_and_errors(
    hass: HomeAssistant, device_registry: dr.DeviceRegistry
) -> None:
    """Test get_performance_history window calculation, response formatting, and errors."""
    device = make_sun2000_device()
    ts = datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)
    device.__dict__["get_performance_data"] = AsyncMock(
        return_value=[
            PerformanceDataPoint(
                time=ts,
                request_type=PerformanceRequestType.HOUR_POWER,
                value=3.45,
            )
        ]
    )
    entry = make_config_entry(enable_parameter_configuration=False)
    await setup_integration(hass, entry, device)
    inv_id = _device_id(device_registry, device.serial_number, entry.entry_id)

    # Hourly series -> single day window
    response = await hass.services.async_call(
        DOMAIN,
        SERVICE_GET_PERFORMANCE_HISTORY,
        {ATTR_DEVICE_ID: inv_id, "series": "hour_power", ATTR_DATE: "2026-06-15"},
        blocking=True,
        return_response=True,
    )
    assert response == {
        "points": [
            {
                "timestamp": ts.isoformat(),
                "value": 3.45,
                "unit": UnitOfEnergy.KILO_WATT_HOUR,
            }
        ]
    }
    as_mock(device.get_performance_data).assert_awaited_once_with(
        PerformanceRequestType.HOUR_POWER,
        int(datetime(2026, 6, 15, 0, 0, 0, tzinfo=UTC).timestamp()),
        int(datetime(2026, 6, 15, 23, 59, 59, tzinfo=UTC).timestamp()),
    )

    # Monthly series -> full year window
    as_mock(device.get_performance_data).reset_mock()
    await hass.services.async_call(
        DOMAIN,
        SERVICE_GET_PERFORMANCE_HISTORY,
        {ATTR_DEVICE_ID: inv_id, "series": "month_power", ATTR_DATE: "2026-06-15"},
        blocking=True,
        return_response=True,
    )
    as_mock(device.get_performance_data).assert_awaited_once_with(
        PerformanceRequestType.MONTH_POWER,
        int(datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC).timestamp()),
        int(datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC).timestamp()),
    )

    # Date before Unix epoch -> out of range
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_GET_PERFORMANCE_HISTORY,
            {ATTR_DEVICE_ID: inv_id, "series": "day_power", ATTR_DATE: "1969-12-31"},
            blocking=True,
            return_response=True,
        )

    # IllegalDataValueError -> ServiceValidationError
    device.__dict__["get_performance_data"] = AsyncMock(
        side_effect=ReadException(
            "rejected", modbus_exception_code=IllegalDataValueError.error_code
        )
    )
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_GET_PERFORMANCE_HISTORY,
            {ATTR_DEVICE_ID: inv_id, "series": "day_power", ATTR_DATE: "2026-06-15"},
            blocking=True,
            return_response=True,
        )


async def test_service_device_error_wrapping(
    hass: HomeAssistant, device_registry: dr.DeviceRegistry
) -> None:
    """Test library validation and transport errors are wrapped by _wrap_device_errors."""
    device = make_sun2000_device(
        battery_1_type=rv.StorageProductModel.HUAWEI_LUNA2000,
    )
    entry = make_config_entry(enable_parameter_configuration=True)
    await setup_integration(hass, entry, device)
    bat_id = _device_id(
        device_registry,
        f"{device.serial_number}/connected_energy_storage",
        entry.entry_id,
    )

    device.__dict__["set"] = AsyncMock(
        side_effect=TimeOfUsePeriodsException("overlapping periods")
    )
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_TOU_PERIODS,
            {ATTR_DEVICE_ID: bat_id, "periods": "00:00-06:00/1/+"},
            blocking=True,
        )

    device.__dict__["set"] = AsyncMock(
        side_effect=ConnectionInterruptedException("dropped")
    )
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_STOP_FORCIBLE_CHARGE,
            {ATTR_DEVICE_ID: bat_id},
            blocking=True,
        )


async def test_tou_period_edge_cases_24_00_trailing_newline_and_empty_clear(
    hass: HomeAssistant, device_registry: dr.DeviceRegistry
) -> None:
    """Verify TOU schedules accept 24:00 end time, trailing newlines, and empty string clear (#1403, #1507)."""
    device = make_sun2000_device(
        battery_1_type=rv.StorageProductModel.HUAWEI_LUNA2000,
    )
    entry = make_config_entry(enable_parameter_configuration=True)
    await setup_integration(hass, entry, device)
    bat_id = _device_id(
        device_registry,
        f"{device.serial_number}/connected_energy_storage",
        entry.entry_id,
    )

    # 24:00 end time + trailing newline
    await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_TOU_PERIODS,
        {ATTR_DEVICE_ID: bat_id, "periods": "00:00-24:00/1234567/+\n"},
        blocking=True,
    )
    as_mock(device.set).assert_awaited_once_with(
        rn.STORAGE_HUAWEI_LUNA2000_TIME_OF_USE_CHARGING_AND_DISCHARGING_PERIODS,
        [
            HUAWEI_LUNA2000_TimeOfUsePeriod(
                0,
                1440,
                ChargeFlag.CHARGE,
                (True, True, True, True, True, True, True),
            )
        ],
    )

    # Empty string clears TOU periods
    as_mock(device.set).reset_mock()
    await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_TOU_PERIODS,
        {ATTR_DEVICE_ID: bat_id, "periods": ""},
        blocking=True,
    )
    as_mock(device.set).assert_awaited_once_with(
        rn.STORAGE_HUAWEI_LUNA2000_TIME_OF_USE_CHARGING_AND_DISCHARGING_PERIODS,
        [],
    )
