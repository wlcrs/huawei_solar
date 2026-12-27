"""Tests for Huawei Solar sensor entities."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from huawei_solar import Result, register_names as rn, register_values as rv
from huawei_solar.register_definitions.periods import (
    ChargeFlag,
    HUAWEI_LUNA2000_TimeOfUsePeriod,
    LG_RESU_TimeOfUsePeriod,
    PeakSettingPeriod,
)
from pytest_homeassistant.common import snapshot_platform
from syrupy.assertion import SnapshotAssertion

from custom_components.huawei_solar.const import DOMAIN

from .conftest import (
    make_config_entry,
    make_default_optimizer_data,
    make_emma_device,
    make_meter_device,
    make_scharger_device,
    make_sdongle_device,
    make_smart_ac_gun_device,
    make_smartguard_device,
    make_smartload_device,
    make_smartlogger_device,
    make_sun2000_device,
    setup_integration,
)


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_sensor_sun2000_full_profile_snapshot(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    snapshot: SnapshotAssertion,
) -> None:
    """Snapshot all devices and sensor entities for a full SUN2000 setup."""
    sys_info, rt_data = make_default_optimizer_data()
    device = make_sun2000_device(
        unit_id=1,
        pv_string_count=2,
        battery_1_type=rv.StorageProductModel.HUAWEI_LUNA2000,
        power_meter_type=rv.MeterType.THREE_PHASE,
        has_optimizers=True,
        supports_capacity_control=True,
        optimizer_system_infos=sys_info,
        optimizer_history_data=rt_data,
        registers={
            rn.DEVICE_STATUS: Result("On-grid", None),
            rn.INPUT_POWER: Result(4500, "W"),
            rn.ACTIVE_POWER: Result(4350, "W"),
            rn.DAILY_YIELD_ENERGY: Result(18.5, "kWh"),
            rn.ACCUMULATED_YIELD_ENERGY: Result(12345.6, "kWh"),
            rn.INTERNAL_TEMPERATURE: Result(41.2, "°C"),
            rn.EFFICIENCY: Result(97.5, "%"),
            rn.PV_01_VOLTAGE: Result(420.5, "V"),
            rn.PV_01_CURRENT: Result(5.2, "A"),
            rn.PV_02_VOLTAGE: Result(415.0, "V"),
            rn.PV_02_CURRENT: Result(5.0, "A"),
            rn.ALARM_1: Result(
                [rv.Alarm("Major", 2001, "High String Input Voltage")], None
            ),
            rn.ALARM_2: Result([], None),
            rn.ALARM_3: Result([], None),
            rn.METER_STATUS: Result(rv.MeterStatus.NORMAL, None),
            rn.POWER_METER_ACTIVE_POWER: Result(-1200, "W"),
            rn.STORAGE_STATE_OF_CAPACITY: Result(82.5, "%"),
            rn.STORAGE_CHARGE_DISCHARGE_POWER: Result(1500, "W"),
            rn.STORAGE_RUNNING_STATUS: Result(rv.StorageStatus.RUNNING, None),
            rn.STORAGE_WORKING_MODE_A: Result(rv.StorageWorkingModesA.UNLIMITED, None),
            rn.STORAGE_HUAWEI_LUNA2000_TIME_OF_USE_CHARGING_AND_DISCHARGING_PERIODS: Result(
                [
                    HUAWEI_LUNA2000_TimeOfUsePeriod(
                        0,
                        360,
                        ChargeFlag.CHARGE,
                        (True, True, True, True, True, True, True),
                    ),
                ],
                None,
            ),
            rn.STORAGE_CAPACITY_CONTROL_PERIODS: Result(
                [
                    PeakSettingPeriod(
                        1020,
                        1200,
                        2500,
                        (False, True, True, True, True, True, False),
                    ),
                ],
                None,
            ),
            rn.STORAGE_FORCIBLE_CHARGE_DISCHARGE_WRITE: Result(
                rv.StorageForcibleChargeDischarge.CHARGE, None
            ),
            rn.STORAGE_FORCIBLE_CHARGE_DISCHARGE_SETTING_MODE: Result(
                rv.StorageForcibleChargeDischargeTargetMode.SOC, None
            ),
            rn.STORAGE_FORCIBLE_CHARGE_POWER: Result(2500, "W"),
            rn.STORAGE_FORCIBLE_DISCHARGE_POWER: Result(0, "W"),
            rn.STORAGE_FORCED_CHARGING_AND_DISCHARGING_PERIOD: Result(60, "min"),
            rn.STORAGE_FORCIBLE_CHARGE_DISCHARGE_SOC: Result(95.0, "%"),
        },
    )
    entry = make_config_entry(enable_parameter_configuration=True)

    with patch("custom_components.huawei_solar.PLATFORMS", [Platform.SENSOR]):
        await setup_integration(hass, entry, device)

    devices = dr.async_entries_for_config_entry(device_registry, entry.entry_id)
    assert sorted(devices, key=lambda d: sorted(d.identifiers)) == snapshot(
        name="devices"
    )
    await snapshot_platform(hass, entity_registry, snapshot, entry.entry_id)


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_sensor_emma_hems_profile_snapshot(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    snapshot: SnapshotAssertion,
) -> None:
    """Snapshot sensor entities for EMMA + Meter + SCharger + SmartAcGun + SmartGuard + SmartLoad."""
    emma = make_emma_device(
        unit_id=0,
        registers={
            rn.EMMA_ACTIVE_ALARMS_CRITICAL: Result(0, None),
            rn.EMMA_ACTIVE_ALARMS_MAJOR: Result(1, None),
        },
    )
    meter = make_meter_device(unit_id=11, primary_device=emma)
    charger = make_scharger_device(unit_id=2, primary_device=emma)
    gun = make_smart_ac_gun_device(unit_id=3, primary_device=emma)
    guard = make_smartguard_device(
        unit_id=4,
        primary_device=emma,
        registers={rn.SMARTGUARD_STATUS: Result(rv.SmartGuardStatus.ON_GRID, None)},
    )
    load = make_smartload_device(
        unit_id=5,
        name="Heat Pump",
        primary_device=emma,
        registers={rn.SMARTLOAD_SWITCH_STATUS: Result(True, None)},
    )

    entry = make_config_entry(
        unique_id=emma.serial_number,
        title=emma.model_name,
        slave_ids=[0, 2, 3, 4, 5, 11],
        enable_parameter_configuration=True,
    )
    with patch("custom_components.huawei_solar.PLATFORMS", [Platform.SENSOR]):
        await setup_integration(
            hass,
            entry,
            emma,
            sub_devices={2: charger, 3: gun, 4: guard, 5: load, 11: meter},
        )

    await snapshot_platform(hass, entity_registry, snapshot, entry.entry_id)


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_sensor_smartlogger_meter_sdongle_snapshot(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    snapshot: SnapshotAssertion,
) -> None:
    """Snapshot sensor entities for SmartLogger + Meter + SDongle."""
    logger = make_smartlogger_device(
        unit_id=0,
        registers={
            rn.SMARTLOGGER_ALARM_1: Result([], None),
            rn.SMARTLOGGER_ALARM_2: Result([], None),
            rn.SMARTLOGGER_ALARM_3: Result([], None),
            rn.SMARTLOGGER_ALARM_4: Result([], None),
            rn.SMARTLOGGER_ALARM_5: Result([], None),
            rn.SMARTLOGGER_ALARM_6: Result([], None),
        },
    )
    meter = make_meter_device(unit_id=11, primary_device=logger)
    dongle = make_sdongle_device(unit_id=100, primary_device=logger)

    entry = make_config_entry(
        unique_id=logger.serial_number,
        title=logger.model_name,
        slave_ids=[0, 11, 100],
    )
    with patch("custom_components.huawei_solar.PLATFORMS", [Platform.SENSOR]):
        await setup_integration(
            hass,
            entry,
            logger,
            sub_devices={11: meter, 100: dongle},
        )

    await snapshot_platform(hass, entity_registry, snapshot, entry.entry_id)


async def test_sensor_alarm_forcible_charge_and_lg_resu_tou_formatting(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """Test alarm aggregation, forcible charge states, and LG RESU TOU period formatting."""
    device = make_sun2000_device(
        battery_1_type=rv.StorageProductModel.LG_RESU,
        registers={
            rn.ALARM_1: Result([], None),
            rn.ALARM_2: Result([], None),
            rn.ALARM_3: Result([], None),
            rn.STORAGE_LG_RESU_TIME_OF_USE_PRICE_PERIODS: Result(
                [LG_RESU_TimeOfUsePeriod(60, 180, 0.25)], None
            ),
            rn.STORAGE_FORCIBLE_CHARGE_DISCHARGE_WRITE: Result(
                rv.StorageForcibleChargeDischarge.DISCHARGE, None
            ),
            rn.STORAGE_FORCIBLE_CHARGE_DISCHARGE_SETTING_MODE: Result(
                rv.StorageForcibleChargeDischargeTargetMode.TIME, None
            ),
            rn.STORAGE_FORCIBLE_CHARGE_POWER: Result(0, "W"),
            rn.STORAGE_FORCIBLE_DISCHARGE_POWER: Result(1800, "W"),
            rn.STORAGE_FORCED_CHARGING_AND_DISCHARGING_PERIOD: Result(45, "min"),
            rn.STORAGE_FORCIBLE_CHARGE_DISCHARGE_SOC: Result(20.0, "%"),
        },
    )
    entry = make_config_entry(enable_parameter_configuration=True)
    with patch("custom_components.huawei_solar.PLATFORMS", [Platform.SENSOR]):
        await setup_integration(hass, entry, device)

    alarm_entity_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"{device.serial_number}_ALARMS"
    )
    assert alarm_entity_id is not None
    alarm_state = hass.states.get(alarm_entity_id)
    assert alarm_state is not None
    assert alarm_state.state == "None"

    fc_entity_id = entity_registry.async_get_entity_id(
        "sensor",
        DOMAIN,
        f"{device.serial_number}_{rn.STORAGE_FORCIBLE_CHARGE_DISCHARGE_WRITE}",
    )
    assert fc_entity_id is not None
    fc_state = hass.states.get(fc_entity_id)
    assert fc_state is not None
    assert fc_state.state == "discharging_time"
    assert fc_state.attributes["discharge_power"] == 1800
    assert fc_state.attributes["duration"] == 45

    tou_entity_id = entity_registry.async_get_entity_id(
        "sensor",
        DOMAIN,
        f"{device.serial_number}_{rn.STORAGE_LG_RESU_TIME_OF_USE_PRICE_PERIODS}",
    )
    assert tou_entity_id is not None
    tou_state = hass.states.get(tou_entity_id)
    assert tou_state is not None
    assert tou_state.state == "1"
    assert tou_state.attributes["Period 1"] == "01:00-03:00/0.25"
