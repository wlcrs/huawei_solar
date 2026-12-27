"""Tests for Huawei Solar integration lifecycle, setup, and migrations."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util
from huawei_solar import (
    ConnectionException,
    ConnectionInterruptedException,
    HuaweiSolarException,
    InvalidCredentials,
    ReadException,
    Result,
    register_names as rn,
    register_values as rv,
)
from huawei_solar.modbus_pdu import PermissionDeniedError
from pytest_homeassistant.common import async_fire_time_changed
from tmodbus.exceptions import (
    IllegalDataAddressError,
    IllegalDataValueError,
    IllegalFunctionError,
)

from custom_components.huawei_solar import async_remove_config_entry_device
from custom_components.huawei_solar.const import DOMAIN, SUB_DEVICE_RETRY_INTERVAL
from custom_components.huawei_solar.types import HuaweiSolarInverterData

from .conftest import (
    as_mock,
    make_config_entry,
    make_default_optimizer_data,
    make_emma_device,
    make_meter_device,
    make_mock_client,
    make_scharger_device,
    make_smart_ac_gun_device,
    make_smartload_device,
    make_smartlogger_device,
    make_sun2000_device,
    patch_setup_devices,
    setup_integration,
)


async def test_setup_and_unload_tcp(hass: HomeAssistant) -> None:
    """Test setting up and unloading a TCP SUN2000 config entry."""
    device = make_sun2000_device(
        unit_id=1,
        registers={rn.DEVICE_STATUS: Result("On-grid", None)},
    )
    entry = make_config_entry(host="192.168.1.50", port=502, slave_ids=[1])

    entry.add_to_hass(hass)
    with patch_setup_devices(device) as mocks:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    mocks["create_tcp_client"].assert_called_once_with(
        host="192.168.1.50", port=502, unit_id=1
    )
    mocks["create_rtu_client"].assert_not_called()
    assert entry.state is ConfigEntryState.LOADED
    assert len(entry.runtime_data) == 1
    assert isinstance(entry.runtime_data[0], HuaweiSolarInverterData)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    as_mock(device.stop).assert_awaited_once()


async def test_setup_rtu(hass: HomeAssistant) -> None:
    """Test setting up a serial (RTU) config entry."""
    device = make_sun2000_device(unit_id=1)
    entry = make_config_entry(
        host=None,
        port="/dev/ttyUSB0",
        baudrate=19200,
        slave_ids=[1],
        enable_parameter_configuration=True,
    )

    entry.add_to_hass(hass)
    with patch_setup_devices(device) as mocks:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    mocks["create_rtu_client"].assert_called_once_with(
        port="/dev/ttyUSB0", baudrate=19200, unit_id=1
    )
    mocks["create_tcp_client"].assert_not_called()
    as_mock(device.login).assert_not_awaited()
    assert entry.state is ConfigEntryState.LOADED


async def test_setup_elevated_permissions_login_and_auth_failure(
    hass: HomeAssistant,
) -> None:
    """Test login succeeds with credentials and fails with ConfigEntryAuthFailed on bad creds."""
    device = make_sun2000_device(unit_id=1)
    entry = make_config_entry(
        enable_parameter_configuration=True,
        username="installer",
        password="secret",
    )
    await setup_integration(hass, entry, device)
    assert entry.state is ConfigEntryState.LOADED
    as_mock(device.login).assert_awaited_once_with("installer", "secret")
    assert entry.runtime_data[0].configuration_update_coordinator is not None

    # Now test invalid credentials
    bad_device = make_sun2000_device(unit_id=1, serial_number="HV2210000002")
    bad_device.login = AsyncMock(side_effect=InvalidCredentials("bad password"))  # type: ignore[method-assign]
    bad_entry = make_config_entry(
        entry_id="bad_auth_entry",
        unique_id="HV2210000002",
        enable_parameter_configuration=True,
        username="installer",
        password="wrong",
    )
    await setup_integration(hass, bad_entry, bad_device)
    assert bad_entry.state is ConfigEntryState.SETUP_ERROR
    as_mock(bad_device.stop).assert_awaited_once()


@pytest.mark.parametrize(
    "exc",
    [
        ConnectionException("cannot connect"),
        ConnectionInterruptedException("interrupted"),
        TimeoutError("timed out"),
        HuaweiSolarException("generic failure"),
    ],
)
async def test_setup_primary_errors_trigger_retry_and_disconnect(
    hass: HomeAssistant, exc: Exception
) -> None:
    """Test primary connection/communication failures put entry in SETUP_RETRY and clean up client."""
    client = make_mock_client(1)
    entry = make_config_entry()
    entry.add_to_hass(hass)

    with (
        patch(
            "custom_components.huawei_solar.create_tcp_client",
            return_value=client,
        ),
        patch(
            "custom_components.huawei_solar.create_device_instance",
            new=AsyncMock(side_effect=exc),
        ),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    client.disconnect.assert_awaited_once()


async def test_migrate_entry_v1_1_to_v1_2(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """Test unique_id suffix migration from v1.1 to v1.2, including collision handling."""
    entry = make_config_entry(version=1, minor_version=1)
    entry.add_to_hass(hass)

    # Entity that should be migrated
    migrated = entity_registry.async_get_or_create(
        "sensor",
        DOMAIN,
        "EMMA0001_phase_a_voltage_built_in_energy_sensor",
        config_entry=entry,
    )
    # Entity whose target unique_id already exists -> should be skipped gracefully
    existing_target = entity_registry.async_get_or_create(
        "sensor",
        DOMAIN,
        "EMMA0001_charger_temperature",
        config_entry=entry,
    )
    colliding = entity_registry.async_get_or_create(
        "sensor",
        DOMAIN,
        "EMMA0001_charger_temperature_sensor",
        config_entry=entry,
    )
    # Unrelated entity -> untouched
    untouched = entity_registry.async_get_or_create(
        "sensor",
        DOMAIN,
        "EMMA0001_active_power",
        config_entry=entry,
    )

    device = make_sun2000_device()
    with patch_setup_devices(device):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.minor_version == 2
    migrated_entry = entity_registry.async_get(migrated.entity_id)
    assert migrated_entry is not None
    assert migrated_entry.unique_id == "EMMA0001_phase_a_voltage_built_in_energy"

    colliding_entry = entity_registry.async_get(colliding.entity_id)
    assert colliding_entry is not None
    assert colliding_entry.unique_id == "EMMA0001_charger_temperature_sensor"
    assert entity_registry.async_get(existing_target.entity_id) is not None

    untouched_entry = entity_registry.async_get(untouched.entity_id)
    assert untouched_entry is not None
    assert untouched_entry.unique_id == "EMMA0001_active_power"


async def test_migrate_entry_rejects_future_version(hass: HomeAssistant) -> None:
    """Test downgrade from an unsupported future entry version fails migration."""
    entry = make_config_entry(version=2, minor_version=0)
    entry.add_to_hass(hass)

    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.MIGRATION_ERROR


async def test_sub_device_charger_and_gun_parent_child_linking(
    hass: HomeAssistant, device_registry: dr.DeviceRegistry
) -> None:
    """Test SmartAcGun is linked as child of SCharger even when slave_ids are unsorted."""
    emma = make_emma_device(unit_id=0)
    charger = make_scharger_device(unit_id=2, primary_device=emma)
    gun = make_smart_ac_gun_device(unit_id=3, primary_device=emma)
    smartload = make_smartload_device(unit_id=5, name="Pool Pump", primary_device=emma)

    # Deliberately pass gun (3) before charger (2) to verify sorting
    entry = make_config_entry(
        unique_id=emma.serial_number,
        title=emma.model_name,
        slave_ids=[0, 3, 5, 2],
    )
    await setup_integration(
        hass,
        entry,
        emma,
        sub_devices={2: charger, 3: gun, 5: smartload},
    )

    assert entry.state is ConfigEntryState.LOADED
    assert len(entry.runtime_data) == 4

    charger_dev = device_registry.async_get_device_by_identifier(
        (DOMAIN, charger.serial_number), entry.entry_id
    )
    gun_dev = device_registry.async_get_child_device_by_identifier(
        (DOMAIN, gun.serial_number), entry.entry_id
    )
    smartload_dev = device_registry.async_get_device_by_identifier(
        (DOMAIN, smartload.serial_number), entry.entry_id
    )
    assert charger_dev is not None
    assert gun_dev is not None
    assert getattr(gun_dev, "parent_device_id", None) == charger_dev.id
    assert smartload_dev is not None
    assert smartload_dev.name == "Pool Pump"


async def test_meter_device_behind_sun2000_is_skipped(hass: HomeAssistant) -> None:
    """Test a MeterDevice sub-device is skipped when primary is a SUN2000."""
    inverter = make_sun2000_device(unit_id=1)
    meter = make_meter_device(unit_id=11, primary_device=inverter)
    entry = make_config_entry(slave_ids=[1, 11])

    await setup_integration(hass, entry, inverter, sub_devices={11: meter})
    assert entry.state is ConfigEntryState.LOADED
    assert len(entry.runtime_data) == 1


async def test_meter_device_behind_smartlogger_is_added(hass: HomeAssistant) -> None:
    """Test a MeterDevice sub-device is set up when primary is a SmartLogger."""
    logger = make_smartlogger_device(unit_id=0)
    meter = make_meter_device(unit_id=11, primary_device=logger)
    entry = make_config_entry(
        unique_id=logger.serial_number,
        title=logger.model_name,
        slave_ids=[0, 11],
    )

    await setup_integration(hass, entry, logger, sub_devices={11: meter})
    assert entry.state is ConfigEntryState.LOADED
    assert len(entry.runtime_data) == 2


async def test_meter_device_behind_emma_setup_and_skip_on_rejected_registers(
    hass: HomeAssistant,
) -> None:
    """Test EMMA external meter is added when it answers and skipped on illegal address/value."""
    emma = make_emma_device(unit_id=0)
    good_meter = make_meter_device(unit_id=11, primary_device=emma)
    entry = make_config_entry(
        unique_id=emma.serial_number,
        title=emma.model_name,
        slave_ids=[0, 11],
    )
    await setup_integration(hass, entry, emma, sub_devices={11: good_meter})
    assert entry.state is ConfigEntryState.LOADED
    assert len(entry.runtime_data) == 2

    # Rejected with IllegalDataAddressError -> skipped cleanly
    emma2 = make_emma_device(unit_id=0, serial_number="EMMA00000002")
    bad_meter = make_meter_device(
        unit_id=12, serial_number="MTR00000002", primary_device=emma2
    )
    bad_meter.batch_update = AsyncMock(  # type: ignore[method-assign]
        side_effect=ReadException(
            "illegal address", modbus_exception_code=IllegalDataAddressError.error_code
        )
    )
    entry2 = make_config_entry(
        entry_id="emma_skip_meter",
        unique_id=emma2.serial_number,
        title=emma2.model_name,
        slave_ids=[0, 12],
    )
    await setup_integration(hass, entry2, emma2, sub_devices={12: bad_meter})
    assert entry2.state is ConfigEntryState.LOADED
    assert len(entry2.runtime_data) == 1

    # Rejected with IllegalDataValueError -> skipped cleanly
    emma3 = make_emma_device(unit_id=0, serial_number="EMMA00000003")
    bad_meter3 = make_meter_device(
        unit_id=13, serial_number="MTR00000003", primary_device=emma3
    )
    bad_meter3.batch_update = AsyncMock(  # type: ignore[method-assign]
        side_effect=ReadException(
            "illegal value", modbus_exception_code=IllegalDataValueError.error_code
        )
    )
    entry3 = make_config_entry(
        entry_id="emma_skip_meter_val",
        unique_id=emma3.serial_number,
        title=emma3.model_name,
        slave_ids=[0, 13],
    )
    await setup_integration(hass, entry3, emma3, sub_devices={13: bad_meter3})
    assert entry3.state is ConfigEntryState.LOADED
    assert len(entry3.runtime_data) == 1


async def test_unresponsive_sub_device_skipped_and_reloads_when_recovered(
    hass: HomeAssistant,
) -> None:
    """Test unresponsive sub-device is skipped, then triggers reload when it responds."""
    primary = make_sun2000_device(unit_id=1)
    recovered_sub = make_sun2000_device(
        unit_id=2, serial_number="HV2210000002", primary_device=primary
    )
    entry = make_config_entry(slave_ids=[1, 2])
    entry.add_to_hass(hass)

    with patch_setup_devices(primary, sub_devices={2: TimeoutError("offline")}):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert len(entry.runtime_data) == 1

    # First retry: still offline -> no reload scheduled
    with (
        patch(
            "custom_components.huawei_solar.create_sub_device_instance",
            new=AsyncMock(side_effect=TimeoutError("still offline")),
        ),
        patch.object(
            hass.config_entries, "async_schedule_reload"
        ) as mock_schedule_reload,
    ):
        async_fire_time_changed(
            hass, dt_util.utcnow() + SUB_DEVICE_RETRY_INTERVAL + timedelta(seconds=1)
        )
        await hass.async_block_till_done()
        mock_schedule_reload.assert_not_called()

    # Second retry: device responds -> reload is scheduled
    with (
        patch(
            "custom_components.huawei_solar.create_sub_device_instance",
            new=AsyncMock(return_value=recovered_sub),
        ),
        patch.object(
            hass.config_entries, "async_schedule_reload"
        ) as mock_schedule_reload,
    ):
        async_fire_time_changed(
            hass,
            dt_util.utcnow() + SUB_DEVICE_RETRY_INTERVAL * 2 + timedelta(seconds=2),
        )
        await hass.async_block_till_done()
        mock_schedule_reload.assert_called_once_with(entry.entry_id)


async def test_sub_device_primary_connection_broken_retries_whole_setup(
    hass: HomeAssistant,
) -> None:
    """Test ConnectionException while setting up a sub-device triggers SETUP_RETRY."""
    primary = make_sun2000_device(unit_id=1)
    entry = make_config_entry(slave_ids=[1, 2])

    await setup_integration(
        hass,
        entry,
        primary,
        sub_devices={2: ConnectionException("primary dropped")},
    )
    assert entry.state is ConfigEntryState.SETUP_RETRY
    as_mock(primary.stop).assert_awaited_once()


async def test_optimizers_setup_and_error_handling(
    hass: HomeAssistant, device_registry: dr.DeviceRegistry
) -> None:
    """Test optimizer setup success, graceful permission/illegal-function skips, and read error retry."""
    sys_info, rt_data = make_default_optimizer_data()
    device = make_sun2000_device(
        has_optimizers=True,
        optimizer_system_infos=sys_info,
        optimizer_history_data=rt_data,
    )
    entry = make_config_entry()
    await setup_integration(hass, entry, device)

    assert entry.state is ConfigEntryState.LOADED
    inv_data = entry.runtime_data[0]
    assert isinstance(inv_data, HuaweiSolarInverterData)
    assert inv_data.optimizer_update_coordinator is not None
    assert (
        device_registry.async_get_device_by_identifier(
            (DOMAIN, "OPT00000001"), entry.entry_id
        )
        is not None
    )

    # PermissionDeniedError -> gracefully skipped
    for idx, exc_code in enumerate(
        (PermissionDeniedError.error_code, IllegalFunctionError.error_code), start=2
    ):
        dev_skip = make_sun2000_device(
            serial_number=f"HV221000000{idx}", has_optimizers=True
        )
        dev_skip.get_optimizer_system_information_data = AsyncMock(  # type: ignore[method-assign]
            side_effect=ReadException("denied", modbus_exception_code=exc_code)
        )
        e_skip = make_config_entry(
            entry_id=f"opt_skip_{idx}", unique_id=dev_skip.serial_number
        )
        await setup_integration(hass, e_skip, dev_skip)
        assert e_skip.state is ConfigEntryState.LOADED
        assert e_skip.runtime_data[0].optimizer_update_coordinator is None

    # Other ReadException -> SETUP_RETRY
    dev_err = make_sun2000_device(serial_number="HV2210000009", has_optimizers=True)
    dev_err.get_optimizer_system_information_data = AsyncMock(  # type: ignore[method-assign]
        side_effect=ReadException("bus error", modbus_exception_code=0x04)
    )
    e_err = make_config_entry(entry_id="opt_err", unique_id=dev_err.serial_number)
    await setup_integration(hass, e_err, dev_err)
    assert e_err.state is ConfigEntryState.SETUP_RETRY


async def test_optimizers_skipped_behind_smartlogger(hass: HomeAssistant) -> None:
    """Test optimizer queries are skipped for an inverter behind a SmartLogger."""
    logger = make_smartlogger_device(unit_id=0)
    inverter = make_sun2000_device(
        unit_id=1, has_optimizers=True, primary_device=logger
    )
    entry = make_config_entry(
        unique_id=logger.serial_number,
        title=logger.model_name,
        slave_ids=[0, 1],
    )
    await setup_integration(hass, entry, logger, sub_devices={1: inverter})

    assert entry.state is ConfigEntryState.LOADED
    as_mock(inverter.get_optimizer_system_information_data).assert_not_awaited()


async def test_remove_config_entry_device(
    hass: HomeAssistant, device_registry: dr.DeviceRegistry
) -> None:
    """Test removing stale devices is allowed while active devices are protected."""
    sys_info, rt_data = make_default_optimizer_data()
    device = make_sun2000_device(
        battery_1_type=rv.StorageProductModel.HUAWEI_LUNA2000,
        power_meter_type=rv.MeterType.THREE_PHASE,
        has_optimizers=True,
        optimizer_system_infos=sys_info,
        optimizer_history_data=rt_data,
    )
    entry = make_config_entry()
    await setup_integration(hass, entry, device)

    stale_device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "OLD_REMOVED_SN")},
        name="Removed Inverter",
    )
    active_inverter = device_registry.async_get_device_by_identifier(
        (DOMAIN, device.serial_number), entry.entry_id
    )
    active_battery = device_registry.async_get_device_by_identifier(
        (DOMAIN, f"{device.serial_number}/connected_energy_storage"), entry.entry_id
    )
    active_optimizer = device_registry.async_get_device_by_identifier(
        (DOMAIN, "OPT00000001"), entry.entry_id
    )

    assert active_inverter is not None
    assert active_battery is not None
    assert active_optimizer is not None

    assert await async_remove_config_entry_device(hass, entry, stale_device) is True
    assert await async_remove_config_entry_device(hass, entry, active_inverter) is False
    assert await async_remove_config_entry_device(hass, entry, active_battery) is False
    assert (
        await async_remove_config_entry_device(hass, entry, active_optimizer) is False
    )

    # Unloaded entry refuses device removal
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert await async_remove_config_entry_device(hass, entry, stale_device) is False


async def test_setup_inverter_config_coordinator_polls_once_by_default(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """Test SUN2000 config coordinator only does one initial refresh unless extra entities are enabled."""
    device = make_sun2000_device(
        registers={
            rn.ACTIVE_POWER_FIXED_VALUE_DERATING: Result(8000.0, "W"),
            rn.P_MAX: Result(10000.0, "W"),
            rn.MPPT_SCANNING_INTERVAL: Result(10, "min"),
        }
    )
    entry = make_config_entry(enable_parameter_configuration=True)
    await setup_integration(hass, entry, device)

    # Expect exactly 2 batch_update calls: 1 for inverter sensors, 1 for default config registers
    # (no duplicate coordinator creation and no redundant post-forward refresh).
    assert as_mock(device.batch_update).await_count == 2

    # When a user enables a disabled-by-default config entity, reload refreshes its register
    mppt_entity_id = entity_registry.async_get_entity_id(
        "number", DOMAIN, f"{device.serial_number}_{rn.MPPT_SCANNING_INTERVAL}"
    )
    assert mppt_entity_id is not None
    entity_registry.async_update_entity(mppt_entity_id, disabled_by=None)

    as_mock(device.batch_update).reset_mock()
    with patch_setup_devices(device):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

    # Now the post-forward refresh runs because MPPT_SCANNING_INTERVAL wasn't in initial_registers
    assert as_mock(device.batch_update).await_count == 3
    mppt_state = hass.states.get(mppt_entity_id)
    assert mppt_state is not None
    assert mppt_state.state == "10"


async def test_setup_stops_all_initialized_devices_on_mid_setup_failure(
    hass: HomeAssistant,
) -> None:
    """Test both primary and already-initialized sub-devices are stopped on partial failure."""
    primary = make_sun2000_device(unit_id=1)
    sub1 = make_sun2000_device(
        unit_id=2, serial_number="HV2210000002", primary_device=primary
    )
    entry = make_config_entry(slave_ids=[1, 2, 3])

    await setup_integration(
        hass,
        entry,
        primary,
        sub_devices={2: sub1, 3: ConnectionException("dropped on unit 3")},
    )
    assert entry.state is ConfigEntryState.SETUP_RETRY
    as_mock(sub1.stop).assert_awaited_once()
    as_mock(primary.stop).assert_awaited_once()


async def test_setup_stops_all_devices_when_platform_forwarding_fails(
    hass: HomeAssistant,
) -> None:
    """Test devices are stopped if async_forward_entry_setups raises."""
    primary = make_sun2000_device(unit_id=1)
    sub1 = make_sun2000_device(
        unit_id=2, serial_number="HV2210000002", primary_device=primary
    )
    entry = make_config_entry(slave_ids=[1, 2])
    entry.add_to_hass(hass)

    with (
        patch_setup_devices(primary, sub_devices={2: sub1}),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            new=AsyncMock(side_effect=RuntimeError("platform load boom")),
        ),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    as_mock(sub1.stop).assert_awaited_once()
    as_mock(primary.stop).assert_awaited_once()


async def test_no_write_permission_probe_when_parameter_configuration_disabled(
    hass: HomeAssistant,
) -> None:
    """Verify has_write_permission and login are never called when disabled (#1364)."""
    device = make_sun2000_device(
        battery_1_type=rv.StorageProductModel.HUAWEI_LUNA2000,
    )
    entry = make_config_entry(enable_parameter_configuration=False)
    await setup_integration(hass, entry, device)

    assert entry.state is ConfigEntryState.LOADED
    as_mock(device.has_write_permission).assert_not_awaited()
    as_mock(device.login).assert_not_awaited()


async def test_refresh_and_recovery_never_write_registers(hass: HomeAssistant) -> None:
    """Verify setup, refresh, failed refresh, and recovery never call device.set (#1327)."""
    device = make_sun2000_device(
        battery_1_type=rv.StorageProductModel.HUAWEI_LUNA2000,
        registers={
            rn.DEVICE_STATUS: Result("On-grid", None),
            rn.STORAGE_EXCESS_PV_ENERGY_USE_IN_TOU: Result(
                rv.StorageExcessPvEnergyUseInTOU.FED_TO_GRID, None
            ),
            rn.STORAGE_WORKING_MODE_SETTINGS: Result(
                rv.StorageWorkingModesC.TIME_OF_USE_LUNA2000, None
            ),
        },
    )
    entry = make_config_entry(enable_parameter_configuration=True)
    await setup_integration(hass, entry, device)

    coord = entry.runtime_data[0].configuration_update_coordinator
    assert coord is not None

    # Trigger a failed refresh followed by a recovered refresh
    original_batch = device.batch_update
    device.__dict__["batch_update"] = AsyncMock(
        side_effect=ConnectionInterruptedException("dropped")
    )
    await coord.async_refresh()
    assert coord.last_update_success is False

    device.__dict__["batch_update"] = original_batch
    await coord.async_refresh()
    assert coord.last_update_success is True

    as_mock(device.set).assert_not_awaited()


async def test_multiple_schargers_link_each_gun_to_preceding_charger(
    hass: HomeAssistant, device_registry: dr.DeviceRegistry
) -> None:
    """Verify multiple SChargers link each SmartAcGun to the highest SCharger below it (#1468)."""
    emma = make_emma_device(unit_id=0)
    charger_a = make_scharger_device(
        unit_id=2, serial_number="SCHG_A", primary_device=emma
    )
    gun_a = make_smart_ac_gun_device(
        unit_id=3, serial_number="SGUN_A", primary_device=emma
    )
    charger_b = make_scharger_device(
        unit_id=6, serial_number="SCHG_B", primary_device=emma
    )
    gun_b = make_smart_ac_gun_device(
        unit_id=7, serial_number="SGUN_B", primary_device=emma
    )

    # Deliberately unsorted slave IDs
    entry = make_config_entry(
        unique_id=emma.serial_number,
        title=emma.model_name,
        slave_ids=[0, 7, 3, 6, 2],
    )
    await setup_integration(
        hass,
        entry,
        emma,
        sub_devices={2: charger_a, 3: gun_a, 6: charger_b, 7: gun_b},
    )

    dev_a = device_registry.async_get_device_by_identifier(
        (DOMAIN, "SCHG_A"), entry.entry_id
    )
    dev_b = device_registry.async_get_device_by_identifier(
        (DOMAIN, "SCHG_B"), entry.entry_id
    )
    child_a = device_registry.async_get_child_device_by_identifier(
        (DOMAIN, "SGUN_A"), entry.entry_id
    )
    child_b = device_registry.async_get_child_device_by_identifier(
        (DOMAIN, "SGUN_B"), entry.entry_id
    )
    assert dev_a is not None
    assert dev_b is not None
    assert child_a is not None
    assert child_b is not None
    assert child_a.parent_device_id == dev_a.id
    assert child_b.parent_device_id == dev_b.id


async def test_smartlogger_meter_and_inverter_with_elevated_permissions(
    hass: HomeAssistant,
) -> None:
    """Verify SmartLogger + Inverter + Meter works with elevated permissions (#1342, #1477)."""
    logger = make_smartlogger_device(unit_id=0)
    inverter = make_sun2000_device(
        unit_id=1, has_optimizers=True, primary_device=logger
    )
    meter = make_meter_device(unit_id=11, primary_device=logger)

    entry = make_config_entry(
        unique_id=logger.serial_number,
        title=logger.model_name,
        slave_ids=[0, 1, 11],
        enable_parameter_configuration=True,
    )
    await setup_integration(hass, entry, logger, sub_devices={1: inverter, 11: meter})

    assert entry.state is ConfigEntryState.LOADED
    assert len(entry.runtime_data) == 3
    as_mock(inverter.get_optimizer_system_information_data).assert_not_awaited()
