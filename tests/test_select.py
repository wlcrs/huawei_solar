"""Tests for Huawei Solar select entities."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from homeassistant.components.select import (
    ATTR_OPTION,
    ATTR_OPTIONS,
    DOMAIN as SELECT_DOMAIN,
    SERVICE_SELECT_OPTION,
)
from homeassistant.const import ATTR_ENTITY_ID, STATE_UNAVAILABLE, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from huawei_solar import Result, register_names as rn, register_values as rv
from pytest_homeassistant.common import snapshot_platform
from syrupy.assertion import SnapshotAssertion

from custom_components.huawei_solar.const import DOMAIN
from custom_components.huawei_solar.select import get_select_registers

from .conftest import (
    as_mock,
    make_config_entry,
    make_emma_device,
    make_smart_ac_gun_device,
    make_smartload_device,
    make_sun2000_device,
    setup_integration,
)


async def test_select_skipped_when_parameter_configuration_disabled(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """Test no select entities are created without parameter configuration enabled."""
    device = make_sun2000_device(
        battery_1_type=rv.StorageProductModel.HUAWEI_LUNA2000,
    )
    entry = make_config_entry(enable_parameter_configuration=False)

    with patch("custom_components.huawei_solar.PLATFORMS", [Platform.SELECT]):
        await setup_integration(hass, entry, device)

    assert er.async_entries_for_config_entry(entity_registry, entry.entry_id) == []


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_select_sun2000_luna2000_snapshot(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    snapshot: SnapshotAssertion,
) -> None:
    """Snapshot select entities for SUN2000 + LUNA2000 with capacity control and third-party control."""
    device = make_sun2000_device(
        battery_1_type=rv.StorageProductModel.HUAWEI_LUNA2000,
        supports_capacity_control=True,
        supports_third_party_control=True,
        supports_backup_voltage=True,
        supports_active_power_limitation_mode=True,
        registers={
            rn.STORAGE_WORKING_MODE_SETTINGS: Result(
                rv.StorageWorkingModesC.MAXIMISE_SELF_CONSUMPTION, None
            ),
            rn.STORAGE_EXCESS_PV_ENERGY_USE_IN_TOU: Result(
                rv.StorageExcessPvEnergyUseInTOU.FED_TO_GRID, None
            ),
            rn.STORAGE_CAPACITY_CONTROL_MODE: Result(
                rv.StorageCapacityControlMode.ACTIVE_CAPACITY_CONTROL, None
            ),
            rn.STORAGE_CHARGE_FROM_GRID_FUNCTION: Result(True, None),
            rn.BACKUP_VOLTAGE_INDEPENDENT_OPERATION: Result(
                rv.BackupVoltageIndependentOperation.BV_202V, None
            ),
            rn.ACTIVE_POWER_LIMITATION_MODE: Result(
                rv.ActivePowerLimitationMode.TOTAL_POWER, None
            ),
        },
    )
    entry = make_config_entry(enable_parameter_configuration=True)

    with patch("custom_components.huawei_solar.PLATFORMS", [Platform.SELECT]):
        await setup_integration(hass, entry, device)

    await snapshot_platform(hass, entity_registry, snapshot, entry.entry_id)


async def test_select_option_writes_enum_and_conditional_availability(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """Test selecting an option writes the IntEnum and conditional availability tracks dependency."""
    device = make_sun2000_device(
        battery_1_type=rv.StorageProductModel.HUAWEI_LUNA2000,
        supports_capacity_control=True,
        registers={
            rn.STORAGE_WORKING_MODE_SETTINGS: Result(
                rv.StorageWorkingModesC.MAXIMISE_SELF_CONSUMPTION, None
            ),
            rn.STORAGE_CAPACITY_CONTROL_MODE: Result(
                rv.StorageCapacityControlMode.DISABLE, None
            ),
            # Charge from grid disabled -> capacity control mode entity should be unavailable
            rn.STORAGE_CHARGE_FROM_GRID_FUNCTION: Result(False, None),
        },
    )
    entry = make_config_entry(enable_parameter_configuration=True)
    with patch("custom_components.huawei_solar.PLATFORMS", [Platform.SELECT]):
        await setup_integration(hass, entry, device)

    working_mode_id = entity_registry.async_get_entity_id(
        SELECT_DOMAIN,
        DOMAIN,
        f"{device.serial_number}_{rn.STORAGE_WORKING_MODE_SETTINGS}",
    )
    assert working_mode_id is not None

    await hass.services.async_call(
        SELECT_DOMAIN,
        SERVICE_SELECT_OPTION,
        {ATTR_ENTITY_ID: working_mode_id, ATTR_OPTION: "time_of_use_luna2000"},
        blocking=True,
    )
    as_mock(device.set).assert_awaited_once_with(
        rn.STORAGE_WORKING_MODE_SETTINGS,
        rv.StorageWorkingModesC.TIME_OF_USE_LUNA2000,
    )

    cap_mode_id = entity_registry.async_get_entity_id(
        SELECT_DOMAIN,
        DOMAIN,
        f"{device.serial_number}_{rn.STORAGE_CAPACITY_CONTROL_MODE}",
    )
    assert cap_mode_id is not None
    cap_state = hass.states.get(cap_mode_id)
    assert cap_state is not None
    assert cap_state.state == STATE_UNAVAILABLE


async def test_select_lg_resu_and_emma_gun_smartload_options(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """Test LG RESU working mode options and EMMA/SmartAcGun/SmartLoad select entities."""
    emma = make_emma_device(
        unit_id=0,
        registers={
            rn.EMMA_ESS_CONTROL_MODE: Result(
                rv.EmmaEssControlMode.FULLY_FED_TO_GRID, None
            ),
            rn.EMMA_TOU_PREFERRED_USE_OF_SURPLUS_PV_POWER: Result(
                rv.StorageExcessPvEnergyUseInTOU.FED_TO_GRID, None
            ),
            rn.EMMA_CAPACITY_CONTROL_MODE: Result(
                rv.StorageCapacityControlMode.DISABLE, None
            ),
        },
    )
    lg_inverter = make_sun2000_device(
        unit_id=1,
        battery_1_type=rv.StorageProductModel.LG_RESU,
        primary_device=emma,
        registers={
            rn.STORAGE_WORKING_MODE_SETTINGS: Result(
                rv.StorageWorkingModesC.TIME_OF_USE_LG, None
            ),
        },
    )
    gun = make_smart_ac_gun_device(
        unit_id=3,
        primary_device=emma,
        registers={
            rn.CHARGER_GUN_WORK_MODE: Result(rv.ChargerGunWorkMode.FAST_CHARGING, None),
            rn.CHARGER_GUN_LOCK_CONTROL_MODE: Result(
                rv.ChargerGunLockControlMode.LOCK_WHEN_PLUGGED, None
            ),
        },
    )
    load = make_smartload_device(
        unit_id=5,
        primary_device=emma,
        registers={
            rn.SMARTLOAD_CONTROL_MODE: Result(rv.SmartLoadControlMode.MANUAL, None),
            rn.SMARTLOAD_OFF_GRID_MODE: Result(rv.SmartLoadOffGridMode.BASIC, None),
        },
    )

    entry = make_config_entry(
        unique_id=emma.serial_number,
        title=emma.model_name,
        slave_ids=[0, 1, 3, 5],
        enable_parameter_configuration=True,
    )
    with patch("custom_components.huawei_solar.PLATFORMS", [Platform.SELECT]):
        await setup_integration(
            hass,
            entry,
            emma,
            sub_devices={1: lg_inverter, 3: gun, 5: load},
        )

    # EMMA ESS control mode excludes RESERVED_1 and RESERVED_3
    emma_ess_id = entity_registry.async_get_entity_id(
        SELECT_DOMAIN, DOMAIN, f"{emma.serial_number}_{rn.EMMA_ESS_CONTROL_MODE}"
    )
    assert emma_ess_id is not None
    emma_ess_state = hass.states.get(emma_ess_id)
    assert emma_ess_state is not None
    assert "reserved_1" not in emma_ess_state.attributes[ATTR_OPTIONS]
    assert "reserved_3" not in emma_ess_state.attributes[ATTR_OPTIONS]

    # EMMA capacity control unavailable in FULLY_FED_TO_GRID mode
    emma_cap_id = entity_registry.async_get_entity_id(
        SELECT_DOMAIN, DOMAIN, f"{emma.serial_number}_{rn.EMMA_CAPACITY_CONTROL_MODE}"
    )
    assert emma_cap_id is not None
    emma_cap_state = hass.states.get(emma_cap_id)
    assert emma_cap_state is not None
    assert emma_cap_state.state == STATE_UNAVAILABLE

    # LG RESU working mode options
    lg_mode_id = entity_registry.async_get_entity_id(
        SELECT_DOMAIN,
        DOMAIN,
        f"{lg_inverter.serial_number}_{rn.STORAGE_WORKING_MODE_SETTINGS}",
    )
    assert lg_mode_id is not None
    lg_mode_state = hass.states.get(lg_mode_id)
    assert lg_mode_state is not None
    assert lg_mode_state.attributes[ATTR_OPTIONS] == [
        "fixed_charge_discharge",
        "maximise_self_consumption",
        "time_of_use_lg",
    ]


def test_get_select_registers_gates_emma_battery_registers() -> None:
    """Test get_select_registers omits EMMA battery registers when has_battery is False."""
    emma_no_bat = make_emma_device(has_battery=False, supports_capacity_control=False)
    assert rn.EMMA_ESS_CONTROL_MODE not in get_select_registers(emma_no_bat)

    emma_with_bat = make_emma_device(has_battery=True, supports_capacity_control=False)
    assert rn.EMMA_ESS_CONTROL_MODE in get_select_registers(emma_with_bat)
