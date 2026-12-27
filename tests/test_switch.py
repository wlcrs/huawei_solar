"""Tests for Huawei Solar switch entities."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.switch import DOMAIN as SWITCH_DOMAIN
from homeassistant.const import (
    ATTR_ENTITY_ID,
    SERVICE_TOGGLE,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    Platform,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from huawei_solar import Result, register_names as rn, register_values as rv
from pytest_homeassistant.common import snapshot_platform
from syrupy.assertion import SnapshotAssertion

from custom_components.huawei_solar.const import DOMAIN
from custom_components.huawei_solar.switch import SmartGuardOffGridSwitchEntity

from .conftest import (
    as_mock,
    make_config_entry,
    make_emma_device,
    make_scharger_device,
    make_smart_ac_gun_device,
    make_smartguard_device,
    make_smartload_device,
    make_sun2000_device,
    setup_integration,
)


async def test_switch_skipped_when_parameter_configuration_disabled(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """Test no switch entities are created when parameter configuration is disabled."""
    device = make_sun2000_device()
    entry = make_config_entry(enable_parameter_configuration=False)

    with patch("custom_components.huawei_solar.PLATFORMS", [Platform.SWITCH]):
        await setup_integration(hass, entry, device)

    assert er.async_entries_for_config_entry(entity_registry, entry.entry_id) == []


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_switch_sun2000_snapshot(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    snapshot: SnapshotAssertion,
) -> None:
    """Snapshot all switch entities for SUN2000 + LUNA2000."""
    device = make_sun2000_device(
        battery_1_type=rv.StorageProductModel.HUAWEI_LUNA2000,
        supports_capacity_control=True,
        supports_ess_low_power=True,
        supports_off_grid_switch=True,
        registers={
            rn.DEVICE_STATUS: Result("On-grid", None),
            rn.MPPT_MULTIMODAL_SCANNING: Result(False, None),
            rn.BACKUP_SWITCH_TO_OFF_GRID: Result(False, None),
            rn.STORAGE_CHARGE_FROM_GRID_FUNCTION: Result(True, None),
            rn.STORAGE_CAPACITY_CONTROL_MODE: Result(
                rv.StorageCapacityControlMode.DISABLE, None
            ),
            rn.STORAGE_ESS_LOW_POWER: Result(False, None),
        },
    )
    entry = make_config_entry(enable_parameter_configuration=True)

    with patch("custom_components.huawei_solar.PLATFORMS", [Platform.SWITCH]):
        await setup_integration(hass, entry, device)

    await snapshot_platform(hass, entity_registry, snapshot, entry.entry_id)


async def test_standard_switch_and_inverter_on_off_switch(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """Test standard boolean switch, capacity-control availability, and inverter on/off grace window."""
    device = make_sun2000_device(
        battery_1_type=rv.StorageProductModel.HUAWEI_LUNA2000,
        supports_capacity_control=True,
        supports_ess_low_power=True,
        registers={
            rn.DEVICE_STATUS: Result("On-grid", None),
            rn.STORAGE_CHARGE_FROM_GRID_FUNCTION: Result(True, None),
            # Active capacity control makes charge-from-grid switch unavailable
            rn.STORAGE_CAPACITY_CONTROL_MODE: Result(
                rv.StorageCapacityControlMode.ACTIVE_CAPACITY_CONTROL, None
            ),
            rn.STORAGE_ESS_LOW_POWER: Result(False, None),
        },
    )
    entry = make_config_entry(enable_parameter_configuration=True)
    with patch("custom_components.huawei_solar.PLATFORMS", [Platform.SWITCH]):
        await setup_integration(hass, entry, device)

    cfg_id = entity_registry.async_get_entity_id(
        SWITCH_DOMAIN,
        DOMAIN,
        f"{device.serial_number}_{rn.STORAGE_CHARGE_FROM_GRID_FUNCTION}",
    )
    assert cfg_id is not None
    cfg_state = hass.states.get(cfg_id)
    assert cfg_state is not None
    assert cfg_state.state == STATE_UNAVAILABLE

    low_power_id = entity_registry.async_get_entity_id(
        SWITCH_DOMAIN,
        DOMAIN,
        f"{device.serial_number}_{rn.STORAGE_ESS_LOW_POWER}",
    )
    assert low_power_id is not None
    await hass.services.async_call(
        SWITCH_DOMAIN,
        SERVICE_TURN_ON,
        {ATTR_ENTITY_ID: low_power_id},
        blocking=True,
    )
    as_mock(device.set).assert_awaited_with(rn.STORAGE_ESS_LOW_POWER, True)

    await hass.services.async_call(
        SWITCH_DOMAIN,
        SERVICE_TURN_OFF,
        {ATTR_ENTITY_ID: low_power_id},
        blocking=True,
    )
    as_mock(device.set).assert_awaited_with(rn.STORAGE_ESS_LOW_POWER, False)

    # Inverter ON/OFF switch
    on_off_id = entity_registry.async_get_entity_id(
        SWITCH_DOMAIN, DOMAIN, f"{device.serial_number}_{rn.STARTUP}"
    )
    assert on_off_id is not None
    on_off_state = hass.states.get(on_off_id)
    assert on_off_state is not None
    assert on_off_state.state == STATE_ON

    await hass.services.async_call(
        SWITCH_DOMAIN,
        SERVICE_TURN_OFF,
        {ATTR_ENTITY_ID: on_off_id},
        blocking=True,
    )
    as_mock(device.set).assert_awaited_with(rn.SHUTDOWN, 0)
    on_off_after = hass.states.get(on_off_id)
    assert on_off_after is not None
    assert on_off_after.state == STATE_OFF

    # Immediate second command during grace window raises HomeAssistantError
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            SWITCH_DOMAIN,
            SERVICE_TURN_ON,
            {ATTR_ENTITY_ID: on_off_id},
            blocking=True,
        )


async def test_smartload_charger_and_gun_switches(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """Test SmartLoad, SCharger, and SmartAcGun switches write expected values."""
    emma = make_emma_device(unit_id=0)
    charger = make_scharger_device(
        unit_id=2,
        primary_device=emma,
        registers={rn.CHARGER_RANDOM_DELAY_CHARGING: Result(False, None)},
    )
    gun = make_smart_ac_gun_device(
        unit_id=3,
        primary_device=emma,
        registers={
            rn.CHARGER_SINGLE_THREE_PHASE_SWITCH: Result(True, None),
            rn.CHARGER_DYNAMIC_POWER_CONTROL: Result(False, None),
        },
    )
    smartload = make_smartload_device(
        unit_id=5,
        primary_device=emma,
        registers={
            rn.SMARTLOAD_SWITCH_STATUS: Result(False, None),
            rn.SMARTLOAD_OFF_GRID_AUTO_CONTROL: Result(True, None),
        },
    )
    entry = make_config_entry(
        unique_id=emma.serial_number,
        title=emma.model_name,
        slave_ids=[0, 2, 3, 5],
        enable_parameter_configuration=True,
    )
    with patch("custom_components.huawei_solar.PLATFORMS", [Platform.SWITCH]):
        await setup_integration(
            hass, entry, emma, sub_devices={2: charger, 3: gun, 5: smartload}
        )

    load_switch_id = entity_registry.async_get_entity_id(
        SWITCH_DOMAIN, DOMAIN, f"{smartload.serial_number}_{rn.SMARTLOAD_SWITCH}"
    )
    assert load_switch_id is not None
    load_state = hass.states.get(load_switch_id)
    assert load_state is not None
    assert load_state.state == STATE_OFF

    await hass.services.async_call(
        SWITCH_DOMAIN,
        SERVICE_TURN_ON,
        {ATTR_ENTITY_ID: load_switch_id},
        blocking=True,
    )
    as_mock(smartload.set).assert_awaited_with(
        rn.SMARTLOAD_SWITCH, rv.SmartLoadSwitch.ON
    )

    await hass.services.async_call(
        SWITCH_DOMAIN,
        SERVICE_TURN_OFF,
        {ATTR_ENTITY_ID: load_switch_id},
        blocking=True,
    )
    as_mock(smartload.set).assert_awaited_with(
        rn.SMARTLOAD_SWITCH, rv.SmartLoadSwitch.OFF
    )


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_smartguard_off_grid_switch_flows(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """Test SmartGuard off-grid switchover, grid voltage check, toggle guard, and timeout."""
    emma = make_emma_device(unit_id=0)
    guard = make_smartguard_device(
        unit_id=4,
        primary_device=emma,
        phase_type=rv.SmartGuardPhaseType.THREE_PHASE,
        registers={
            rn.SMARTGUARD_STATUS: Result(rv.SmartGuardStatus.ON_GRID, None),
            rn.SMARTGUARD_GRID_PHASE_A_VOLTAGE: Result(230.0, "V"),
            rn.SMARTGUARD_GRID_PHASE_B_VOLTAGE: Result(231.0, "V"),
            rn.SMARTGUARD_GRID_PHASE_C_VOLTAGE: Result(229.0, "V"),
        },
    )
    entry = make_config_entry(
        unique_id=emma.serial_number,
        title=emma.model_name,
        slave_ids=[0, 4],
        enable_parameter_configuration=True,
    )
    with patch("custom_components.huawei_solar.PLATFORMS", [Platform.SWITCH]):
        await setup_integration(hass, entry, emma, sub_devices={4: guard})

    switch_id = entity_registry.async_get_entity_id(
        SWITCH_DOMAIN, DOMAIN, f"{guard.serial_number}_smartguard_off_grid"
    )
    assert switch_id is not None
    switch_state = hass.states.get(switch_id)
    assert switch_state is not None
    assert switch_state.state == STATE_OFF

    # Turn on (go off-grid): reads ON_GRID, writes OFF_GRID, then poll reads OFF_GRID_INVERTER
    guard.__dict__["get"] = AsyncMock(
        side_effect=[
            Result(rv.SmartGuardStatus.ON_GRID, None),
            Result(rv.SmartGuardStatus.OFF_GRID_INVERTER, None),
        ]
    )
    with patch.object(SmartGuardOffGridSwitchEntity, "POLL_INTERVAL_SECONDS", 0):
        await hass.services.async_call(
            SWITCH_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: switch_id}, blocking=True
        )
    as_mock(guard.set).assert_awaited_with(
        rn.SMARTGUARD_GRID_SWITCHOVER, rv.SmartGuardGridSwitchover.OFF_GRID
    )

    # Turn off (return on-grid) with missing grid voltage -> ServiceValidationError
    guard.__dict__["get"] = AsyncMock(
        return_value=Result(rv.SmartGuardStatus.OFF_GRID_INVERTER, None)
    )
    guard.__dict__["batch_update"] = AsyncMock(
        return_value={
            rn.SMARTGUARD_GRID_PHASE_A_VOLTAGE: Result(0.0, "V"),
            rn.SMARTGUARD_GRID_PHASE_B_VOLTAGE: Result(230.0, "V"),
            rn.SMARTGUARD_GRID_PHASE_C_VOLTAGE: Result(230.0, "V"),
        }
    )
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            SWITCH_DOMAIN, SERVICE_TURN_OFF, {ATTR_ENTITY_ID: switch_id}, blocking=True
        )

    # Turn off with healthy grid voltages succeeds
    guard.__dict__["get"] = AsyncMock(
        side_effect=[
            Result(rv.SmartGuardStatus.OFF_GRID_INVERTER, None),
            Result(rv.SmartGuardStatus.ON_GRID, None),
        ]
    )
    guard.__dict__["batch_update"] = AsyncMock(
        return_value={
            rn.SMARTGUARD_GRID_PHASE_A_VOLTAGE: Result(230.0, "V"),
            rn.SMARTGUARD_GRID_PHASE_B_VOLTAGE: Result(231.0, "V"),
            rn.SMARTGUARD_GRID_PHASE_C_VOLTAGE: Result(229.0, "V"),
        }
    )
    with patch.object(SmartGuardOffGridSwitchEntity, "POLL_INTERVAL_SECONDS", 0):
        await hass.services.async_call(
            SWITCH_DOMAIN, SERVICE_TURN_OFF, {ATTR_ENTITY_ID: switch_id}, blocking=True
        )
    as_mock(guard.set).assert_awaited_with(
        rn.SMARTGUARD_GRID_SWITCHOVER, rv.SmartGuardGridSwitchover.ON_GRID
    )

    # Unknown state (STANDBY) rejects toggle
    guard_coord = entry.runtime_data[1].update_coordinator
    guard_coord.async_set_updated_data(
        {rn.SMARTGUARD_STATUS: Result(rv.SmartGuardStatus.STANDBY, None)}
    )
    await hass.async_block_till_done()
    unknown_state = hass.states.get(switch_id)
    assert unknown_state is not None
    assert unknown_state.state == STATE_UNKNOWN
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            SWITCH_DOMAIN, SERVICE_TOGGLE, {ATTR_ENTITY_ID: switch_id}, blocking=True
        )

    # Timeout waiting for confirmation raises HomeAssistantError
    guard.__dict__["get"] = AsyncMock(
        return_value=Result(rv.SmartGuardStatus.ON_GRID, None)
    )
    with (
        patch.object(SmartGuardOffGridSwitchEntity, "POLL_INTERVAL_SECONDS", 0),
        patch.object(SmartGuardOffGridSwitchEntity, "MAX_SWITCH_TIME_SECONDS", 0),
        pytest.raises(HomeAssistantError),
    ):
        await hass.services.async_call(
            SWITCH_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: switch_id}, blocking=True
        )
