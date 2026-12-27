"""Tests for Huawei Solar number entities."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.number import (
    ATTR_MAX,
    ATTR_MIN,
    ATTR_VALUE,
    DOMAIN as NUMBER_DOMAIN,
    SERVICE_SET_VALUE,
)
from homeassistant.const import ATTR_ENTITY_ID, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from huawei_solar import (
    EncodeError,
    Result,
    register_names as rn,
    register_values as rv,
)
from huawei_solar.modbus_pdu import PermissionDeniedError
from pytest_homeassistant.common import snapshot_platform
from syrupy.assertion import SnapshotAssertion

from custom_components.huawei_solar.const import DOMAIN
from custom_components.huawei_solar.number import get_number_registers

from .conftest import (
    as_mock,
    make_config_entry,
    make_emma_device,
    make_scharger_device,
    make_smart_ac_gun_device,
    make_smartload_device,
    make_sun2000_device,
    setup_integration,
)


async def test_number_skipped_when_parameter_configuration_disabled(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """Test no number entities are created without parameter configuration enabled."""
    device = make_sun2000_device(
        battery_1_type=rv.StorageProductModel.HUAWEI_LUNA2000,
    )
    entry = make_config_entry(enable_parameter_configuration=False)

    with patch("custom_components.huawei_solar.PLATFORMS", [Platform.NUMBER]):
        await setup_integration(hass, entry, device)

    assert er.async_entries_for_config_entry(entity_registry, entry.entry_id) == []


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_number_sun2000_snapshot(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    snapshot: SnapshotAssertion,
) -> None:
    """Snapshot all number entities for a feature-complete SUN2000 + LUNA2000."""
    device = make_sun2000_device(
        battery_1_type=rv.StorageProductModel.HUAWEI_LUNA2000,
        supports_capacity_control=True,
        supports_charge_from_grid_power=True,
        supports_dongle_charge_power_limit=True,
        supports_discharge_power_adjustment=True,
        supports_active_power_fail_safe=True,
        registers={
            rn.ACTIVE_POWER_PERCENTAGE_DERATING: Result(100.0, "%"),
            rn.ACTIVE_POWER_FIXED_VALUE_DERATING: Result(10000.0, "W"),
            rn.P_MAX: Result(11000.0, "W"),
            rn.MPPT_SCANNING_INTERVAL: Result(10, "min"),
            rn.ACTIVE_POWER_FAIL_SAFE_THRESHOLD: Result(50.0, "%"),
            rn.STORAGE_MAXIMUM_CHARGING_POWER: Result(5000.0, "W"),
            rn.STORAGE_MAXIMUM_CHARGE_POWER: Result(5000.0, "W"),
            rn.STORAGE_MAXIMUM_DISCHARGING_POWER: Result(5000.0, "W"),
            rn.STORAGE_MAXIMUM_DISCHARGE_POWER: Result(5000.0, "W"),
            rn.STORAGE_CHARGING_CUTOFF_CAPACITY: Result(100.0, "%"),
            rn.STORAGE_DISCHARGING_CUTOFF_CAPACITY: Result(10.0, "%"),
            rn.STORAGE_BACKUP_POWER_STATE_OF_CHARGE: Result(15.0, "%"),
            rn.STORAGE_GRID_CHARGE_CUTOFF_STATE_OF_CHARGE: Result(80.0, "%"),
            rn.STORAGE_POWER_OF_CHARGE_FROM_GRID: Result(2500.0, "W"),
            rn.STORAGE_MAXIMUM_POWER_OF_CHARGE_FROM_GRID: Result(5000.0, "W"),
            rn.DONGLE_PLANT_MAXIMUM_CHARGE_FROM_GRID_POWER: Result(3000.0, "W"),
            rn.STORAGE_MAXIMUM_GRID_POWER_DURING_DISCHARGE: Result(200.0, "W"),
            rn.STORAGE_ADJUSTMENT_DEADBAND: Result(50.0, "W"),
            rn.STORAGE_CAPACITY_CONTROL_SOC_PEAK_SHAVING: Result(20.0, "%"),
        },
    )
    entry = make_config_entry(enable_parameter_configuration=True)

    with patch("custom_components.huawei_solar.PLATFORMS", [Platform.NUMBER]):
        await setup_integration(hass, entry, device)

    await snapshot_platform(hass, entity_registry, snapshot, entry.entry_id)


async def test_number_set_value_and_error_translation(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """Test setting a number entity writes the register and translates device errors."""
    device = make_sun2000_device(
        battery_1_type=rv.StorageProductModel.HUAWEI_LUNA2000,
        registers={
            rn.STORAGE_CHARGING_CUTOFF_CAPACITY: Result(95.0, "%"),
            rn.P_MAX: Result(10000.0, "W"),
            rn.ACTIVE_POWER_FIXED_VALUE_DERATING: Result(8000.0, "W"),
        },
    )
    entry = make_config_entry(enable_parameter_configuration=True)
    with patch("custom_components.huawei_solar.PLATFORMS", [Platform.NUMBER]):
        await setup_integration(hass, entry, device)

    entity_id = entity_registry.async_get_entity_id(
        NUMBER_DOMAIN,
        DOMAIN,
        f"{device.serial_number}_{rn.STORAGE_CHARGING_CUTOFF_CAPACITY}",
    )
    assert entity_id is not None

    await hass.services.async_call(
        NUMBER_DOMAIN,
        SERVICE_SET_VALUE,
        {ATTR_ENTITY_ID: entity_id, ATTR_VALUE: 98.0},
        blocking=True,
    )
    as_mock(device.set).assert_awaited_once_with(
        rn.STORAGE_CHARGING_CUTOFF_CAPACITY, 98.0
    )

    # PermissionDeniedError -> HomeAssistantError
    device.__dict__["set"] = AsyncMock(side_effect=PermissionDeniedError(0x06))
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            NUMBER_DOMAIN,
            SERVICE_SET_VALUE,
            {ATTR_ENTITY_ID: entity_id, ATTR_VALUE: 92.0},
            blocking=True,
        )

    # EncodeError -> ServiceValidationError
    device.__dict__["set"] = AsyncMock(side_effect=EncodeError("out of range"))
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            NUMBER_DOMAIN,
            SERVICE_SET_VALUE,
            {ATTR_ENTITY_ID: entity_id, ATTR_VALUE: 92.0},
            blocking=True,
        )


async def test_number_dynamic_bounds_lg_resu_and_energy_manager_lock(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """Test dynamic min/max bounds, LG RESU discharging cutoff min=12, and EMMA parameter lock."""
    # LG RESU has min_value=12 for discharging cutoff, and END_OF_CHARGE_SOC held by EMMA is skipped
    inverter = make_sun2000_device(
        battery_1_type=rv.StorageProductModel.LG_RESU,
        parameters_held_by_energy_manager=rv.ParameterLockFlags.END_OF_CHARGE_SOC,
        registers={
            rn.STORAGE_DISCHARGING_CUTOFF_CAPACITY: Result(15.0, "%"),
            rn.ACTIVE_POWER_FIXED_VALUE_DERATING: Result(6000.0, "W"),
            rn.P_MAX: Result(8500.0, "W"),
        },
    )
    entry = make_config_entry(enable_parameter_configuration=True)
    with patch("custom_components.huawei_solar.PLATFORMS", [Platform.NUMBER]):
        await setup_integration(hass, entry, inverter)

    # Held parameter must not be exposed as a writable number entity
    assert (
        entity_registry.async_get_entity_id(
            NUMBER_DOMAIN,
            DOMAIN,
            f"{inverter.serial_number}_{rn.STORAGE_CHARGING_CUTOFF_CAPACITY}",
        )
        is None
    )

    discharge_entity_id = entity_registry.async_get_entity_id(
        NUMBER_DOMAIN,
        DOMAIN,
        f"{inverter.serial_number}_{rn.STORAGE_DISCHARGING_CUTOFF_CAPACITY}",
    )
    assert discharge_entity_id is not None
    discharge_state = hass.states.get(discharge_entity_id)
    assert discharge_state is not None
    assert discharge_state.attributes[ATTR_MIN] == 12

    derating_entity_id = entity_registry.async_get_entity_id(
        NUMBER_DOMAIN,
        DOMAIN,
        f"{inverter.serial_number}_{rn.ACTIVE_POWER_FIXED_VALUE_DERATING}",
    )
    assert derating_entity_id is not None
    derating_state = hass.states.get(derating_entity_id)
    assert derating_state is not None
    assert derating_state.attributes[ATTR_MAX] == 8500.0


async def test_number_emma_charger_gun_and_smartload_dynamic_max(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """Test number entities on EMMA, SCharger, SmartAcGun (cable current=0 fallback), and SmartLoad."""
    emma = make_emma_device(
        unit_id=0,
        registers={
            rn.EMMA_MAXIMUM_FEED_GRID_POWER_WATT: Result(5000.0, "W"),
            rn.EMMA_TOU_MAXIMUM_POWER_FOR_CHARGING_BATTERIES_FROM_GRID: Result(
                3000.0, "W"
            ),
            rn.EMMA_CAPACITY_CONTROL_SOC_PEAK_SHAVING: Result(20.0, "%"),
        },
    )
    charger = make_scharger_device(
        unit_id=2,
        primary_device=emma,
        registers={
            rn.CHARGER_DYNAMIC_POWER_THRESHOLD: Result(4.2, "kW"),
            rn.CHARGER_MIN_CHARGING_POWER: Result(1.4, "kW"),
            rn.CHARGER_MAX_FIXED_POWER: Result(11.0, "kW"),
        },
    )
    gun = make_smart_ac_gun_device(
        unit_id=3,
        primary_device=emma,
        registers={
            rn.CHARGER_GUN_MAX_CURRENT: Result(16.0, "A"),
            rn.CHARGER_CABLE_MAX_CURRENT: Result(
                0.0, "A"
            ),  # unplugged -> falls back to 32.0
        },
    )
    smartload = make_smartload_device(
        unit_id=5,
        primary_device=emma,
        registers={
            rn.SMARTLOAD_RATED_POWER: Result(2000.0, "W"),
            rn.SMARTLOAD_OFF_GRID_RESUME_SOC: Result(50.0, "%"),
            rn.SMARTLOAD_OFF_GRID_STOP_SOC: Result(20.0, "%"),
        },
    )

    entry = make_config_entry(
        unique_id=emma.serial_number,
        title=emma.model_name,
        slave_ids=[0, 2, 3, 5],
        enable_parameter_configuration=True,
    )
    with patch("custom_components.huawei_solar.PLATFORMS", [Platform.NUMBER]):
        await setup_integration(
            hass,
            entry,
            emma,
            sub_devices={2: charger, 3: gun, 5: smartload},
        )

    gun_current_id = entity_registry.async_get_entity_id(
        NUMBER_DOMAIN,
        DOMAIN,
        f"{gun.serial_number}_{rn.CHARGER_GUN_MAX_CURRENT}",
    )
    assert gun_current_id is not None
    gun_state = hass.states.get(gun_current_id)
    assert gun_state is not None
    # Cable current 0 -> fallback to native_max_value=32.0
    assert gun_state.attributes[ATTR_MAX] == 32.0

    # SmartLoad resume SOC min is dynamically bounded by stop SOC (20.0)
    resume_id = entity_registry.async_get_entity_id(
        NUMBER_DOMAIN,
        DOMAIN,
        f"{smartload.serial_number}_{rn.SMARTLOAD_OFF_GRID_RESUME_SOC}",
    )
    assert resume_id is not None
    resume_state = hass.states.get(resume_id)
    assert resume_state is not None
    assert resume_state.attributes[ATTR_MIN] == 20.0


async def test_emma_without_battery_skips_battery_config_registers_on_setup(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """Test a battery-less EMMA does not poll battery config registers during initial setup."""
    emma = make_emma_device(
        unit_id=0,
        has_battery=False,
        battery_type=rv.StorageProductModel.NONE,
        supports_capacity_control=False,
    )
    entry = make_config_entry(
        unique_id=emma.serial_number,
        title=emma.model_name,
        slave_ids=[0],
        enable_parameter_configuration=True,
    )
    await setup_integration(hass, entry, emma)

    polled_registers = {
        reg
        for call_args in as_mock(emma.batch_update).await_args_list
        for reg in call_args.args[0]
    }
    assert (
        rn.EMMA_TOU_MAXIMUM_POWER_FOR_CHARGING_BATTERIES_FROM_GRID
        not in polled_registers
    )
    assert rn.EMMA_ESS_CONTROL_MODE not in polled_registers
    assert (
        entity_registry.async_get_entity_id(
            NUMBER_DOMAIN,
            DOMAIN,
            f"{emma.serial_number}_{rn.EMMA_TOU_MAXIMUM_POWER_FOR_CHARGING_BATTERIES_FROM_GRID}",
        )
        is None
    )

    # SUN2000 with supports_charge_from_grid_power includes its register in initial number registers
    inverter = make_sun2000_device(
        battery_1_type=rv.StorageProductModel.HUAWEI_LUNA2000,
        supports_charge_from_grid_power=True,
    )
    assert rn.STORAGE_POWER_OF_CHARGE_FROM_GRID in get_number_registers(inverter)
    assert rn.STORAGE_MAXIMUM_POWER_OF_CHARGE_FROM_GRID in get_number_registers(
        inverter
    )


async def test_emma_has_battery_false_with_inverter_battery_refreshes_after_setup(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """Test EMMA battery entities created via a child inverter battery still get populated."""
    emma = make_emma_device(
        unit_id=0,
        has_battery=False,
        battery_type=rv.StorageProductModel.NONE,
        supports_capacity_control=False,
        registers={
            rn.EMMA_TOU_MAXIMUM_POWER_FOR_CHARGING_BATTERIES_FROM_GRID: Result(
                3500.0, "W"
            ),
            rn.EMMA_ESS_CONTROL_MODE: Result(
                rv.EmmaEssControlMode.MAXIMUM_SELF_CONSUMPTION, None
            ),
        },
    )
    inverter = make_sun2000_device(
        unit_id=1,
        primary_device=emma,
        battery_1_type=rv.StorageProductModel.HUAWEI_LUNA2000,
    )
    entry = make_config_entry(
        unique_id=emma.serial_number,
        title=emma.model_name,
        slave_ids=[0, 1],
        enable_parameter_configuration=True,
    )
    await setup_integration(hass, entry, emma, sub_devices={1: inverter})

    num_id = entity_registry.async_get_entity_id(
        NUMBER_DOMAIN,
        DOMAIN,
        f"{emma.serial_number}_{rn.EMMA_TOU_MAXIMUM_POWER_FOR_CHARGING_BATTERIES_FROM_GRID}",
    )
    assert num_id is not None
    state = hass.states.get(num_id)
    assert state is not None
    assert state.state == "3500.0"


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_negative_active_power_percentage_derating_write(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """Verify negative percentages can be written to ACTIVE_POWER_PERCENTAGE_DERATING (#1328)."""
    device = make_sun2000_device(
        registers={rn.ACTIVE_POWER_PERCENTAGE_DERATING: Result(100.0, "%")},
    )
    entry = make_config_entry(enable_parameter_configuration=True)
    with patch("custom_components.huawei_solar.PLATFORMS", [Platform.NUMBER]):
        await setup_integration(hass, entry, device)

    entity_id = entity_registry.async_get_entity_id(
        NUMBER_DOMAIN,
        DOMAIN,
        f"{device.serial_number}_{rn.ACTIVE_POWER_PERCENTAGE_DERATING}",
    )
    assert entity_id is not None

    await hass.services.async_call(
        NUMBER_DOMAIN,
        SERVICE_SET_VALUE,
        {ATTR_ENTITY_ID: entity_id, ATTR_VALUE: -51.5},
        blocking=True,
    )
    as_mock(device.set).assert_awaited_once_with(
        rn.ACTIVE_POWER_PERCENTAGE_DERATING, -51.5
    )


@pytest.mark.parametrize(
    ("cable_current", "expected_max"),
    [
        (0.0, 32.0),  # no cable plugged in -> fallback to native_max_value
        (16.0, 16.0),  # 16A cable caps max current to 16A
        (64.0, 32.0),  # higher cable rating clamped by native_max_value=32A
    ],
)
async def test_charger_gun_max_current_clamping(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    cable_current: float,
    expected_max: float,
) -> None:
    """Verify SmartAcGun max current clamps to cable rating when plugged in (#1505)."""
    emma = make_emma_device(unit_id=0)
    gun = make_smart_ac_gun_device(
        unit_id=3,
        primary_device=emma,
        registers={
            rn.CHARGER_GUN_MAX_CURRENT: Result(10.0, "A"),
            rn.CHARGER_CABLE_MAX_CURRENT: Result(cable_current, "A"),
        },
    )
    entry = make_config_entry(
        unique_id=emma.serial_number,
        title=emma.model_name,
        slave_ids=[0, 3],
        enable_parameter_configuration=True,
    )
    with patch("custom_components.huawei_solar.PLATFORMS", [Platform.NUMBER]):
        await setup_integration(hass, entry, emma, sub_devices={3: gun})

    gun_id = entity_registry.async_get_entity_id(
        NUMBER_DOMAIN, DOMAIN, f"{gun.serial_number}_{rn.CHARGER_GUN_MAX_CURRENT}"
    )
    assert gun_id is not None
    state = hass.states.get(gun_id)
    assert state is not None
    assert state.attributes[ATTR_MAX] == expected_max
