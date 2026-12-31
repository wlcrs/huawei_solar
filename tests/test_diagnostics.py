"""Tests for Huawei Solar diagnostics."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from huawei_solar import (
    ConnectionException,
    DecodeError,
    ReadException,
    Result,
    register_names as rn,
    register_values as rv,
)
from pytest_homeassistant.components.diagnostics import get_diagnostics_for_config_entry
from pytest_homeassistant.typing import ClientSessionGenerator
from syrupy.assertion import SnapshotAssertion
from syrupy.filters import props

from .conftest import (
    make_config_entry,
    make_default_optimizer_data,
    make_emma_device,
    make_sdongle_device,
    make_sun2000_device,
    setup_integration,
)


async def test_diagnostics_sun2000_with_battery_meter_and_optimizers(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    snapshot: SnapshotAssertion,
) -> None:
    """Test diagnostics output and redaction for a SUN2000 inverter setup."""
    sys_info, rt_data = make_default_optimizer_data()
    device = make_sun2000_device(
        unit_id=1,
        serial_number="SECRET_INV_SN_123",
        battery_1_type=rv.StorageProductModel.HUAWEI_LUNA2000,
        power_meter_type=rv.MeterType.THREE_PHASE,
        has_optimizers=True,
        supports_capacity_control=True,
        optimizer_system_infos=sys_info,
        optimizer_history_data=rt_data,
        registers={
            rn.DEVICE_STATUS: Result("On-grid", None),
            rn.ACTIVE_POWER: Result(4200, "W"),
            rn.METER_STATUS: Result(rv.MeterStatus.NORMAL, None),
            rn.STORAGE_UNIT_1_SERIAL_NUMBER: Result("SECRET_BAT_SN_1", None),
            rn.STORAGE_STATE_OF_CAPACITY: Result(85.0, "%"),
        },
    )
    entry = make_config_entry(
        unique_id="SECRET_INV_SN_123",
        enable_parameter_configuration=True,
        username="installer",
        password="super-secret-password",
    )
    await setup_integration(hass, entry, device)

    # Inject a disabled-by-default sensitive register into battery coordinator data
    # to verify register-level redaction in diagnostics.
    battery_coord = entry.runtime_data[0].energy_storage_update_coordinator
    assert battery_coord is not None
    battery_coord.data[rn.STORAGE_UNIT_1_SERIAL_NUMBER] = Result(
        "SECRET_BAT_SN_1", None
    )

    diagnostics: dict[str, Any] = await get_diagnostics_for_config_entry(
        hass, hass_client, entry
    )

    assert diagnostics["config_entry_data"]["password"] == "**REDACTED**"
    assert diagnostics["config_entry_data"]["username"] == "**REDACTED**"
    assert diagnostics["device_1"]["_type"] == "SUN2000Device"
    assert diagnostics["device_1"]["unit_id"] == 1
    assert "serial_number" not in diagnostics["device_1"]
    assert (
        diagnostics["device_1_battery_data"][rn.STORAGE_UNIT_1_SERIAL_NUMBER]
        == "**REDACTED**"
    )
    assert "device_1_power_meter_data" in diagnostics
    assert "device_1_optimizer_data" in diagnostics
    assert "device_1_config_data" in diagnostics

    # Optimizer devices are named after their serial number, so it is part of their entity IDs.
    assert "opt00000001" not in json.dumps(diagnostics).lower()
    alarm_entity = diagnostics["entities"]["sensor.redacted_1_alarm"]
    assert alarm_entity["entity_id"] == "sensor.redacted_1_alarm"

    # Snapshot top-level structure excluding volatile entity registry IDs/timestamps
    assert diagnostics == snapshot(
        exclude=props("created_at", "modified_at", "id", "device_id", "config_entry_id")
    )


async def test_diagnostics_when_setup_failed(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
) -> None:
    """Diagnostics stay available, and redacted, when the integration cannot be set up."""
    sys_info, rt_data = make_default_optimizer_data()
    device = make_sun2000_device(
        unit_id=1,
        has_optimizers=True,
        optimizer_system_infos=sys_info,
        optimizer_history_data=rt_data,
    )
    entry = make_config_entry()
    await setup_integration(hass, entry, device)
    assert await hass.config_entries.async_unload(entry.entry_id)

    with patch(
        "custom_components.huawei_solar.create_device_instance",
        new=AsyncMock(side_effect=ConnectionException("cannot connect")),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY

    diagnostics: dict[str, Any] = await get_diagnostics_for_config_entry(
        hass, hass_client, entry
    )

    assert diagnostics.keys() == {"config_entry_data", "entities"}
    assert "sensor.redacted_1_alarm" in diagnostics["entities"]
    assert "opt00000001" not in json.dumps(diagnostics).lower()


async def test_diagnostics_emma_and_sdongle(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    snapshot: SnapshotAssertion,
) -> None:
    """Test diagnostics output and redaction for EMMA and SDongle devices."""
    emma = make_emma_device(
        unit_id=0,
        serial_number="SECRET_EMMA_SN",
        registers={
            rn.EMMA_ACTIVE_ALARMS_CRITICAL: Result(0, None),
        },
    )
    sdongle = make_sdongle_device(
        unit_id=100,
        serial_number="SECRET_DONGLE_SN",
        primary_device=emma,
    )
    entry = make_config_entry(
        unique_id=emma.serial_number,
        title=emma.model_name,
        slave_ids=[0, 100],
    )
    await setup_integration(hass, entry, emma, sub_devices={100: sdongle})

    # Inject sensitive dongle fields to verify redaction
    entry.runtime_data[1].update_coordinator.data[rn.SDONGLE_4G_APN] = Result(
        "secret.apn", None
    )
    entry.runtime_data[1].update_coordinator.data[rn.SDONGLE_4G_USER_NAME] = Result(
        "apn-user", None
    )

    diagnostics: dict[str, Any] = await get_diagnostics_for_config_entry(
        hass, hass_client, entry
    )

    assert diagnostics["device_0"]["_type"] == "EMMADevice"
    assert "serial_number" not in diagnostics["device_0"]
    assert diagnostics["device_100"]["_type"] == "SDongleDevice"
    assert "serial_number" not in diagnostics["device_100"]
    assert diagnostics["device_100_data"][rn.SDONGLE_4G_APN] == "**REDACTED**"
    assert diagnostics["device_100_data"][rn.SDONGLE_4G_USER_NAME] == "**REDACTED**"

    assert diagnostics == snapshot(
        exclude=props("created_at", "modified_at", "id", "device_id", "config_entry_id")
    )


async def test_diagnostics_includes_rejected_registers_splits_and_failures(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
) -> None:
    """Diagnostics expose quarantined registers (with address & code), splits, and failed coordinators."""
    device = make_sun2000_device(
        unit_id=1,
        serial_number="SECRET_INV_SN_456",
        battery_1_type=rv.StorageProductModel.HUAWEI_LUNA2000,
        registers={
            rn.DEVICE_STATUS: Result("On-grid", None),
            rn.ACTIVE_POWER: Result(3000, "W"),
            rn.INPUT_POWER: Result(3100, "W"),
            rn.STORAGE_STATE_OF_CAPACITY: Result(80.0, "%"),
        },
    )
    entry = make_config_entry(
        unique_id="SECRET_INV_SN_456",
        enable_parameter_configuration=True,
    )
    await setup_integration(hass, entry, device)

    inv_data = entry.runtime_data[0]
    config_coord = inv_data.configuration_update_coordinator
    battery_coord = inv_data.energy_storage_update_coordinator
    assert config_coord is not None
    assert battery_coord is not None

    # Simulate a rejected register (0x03) on config coordinator, a DecodeError on battery
    # coordinator (#1530), and a gap split on main coordinator.
    async def _config_batch(
        names: list[rn.RegisterName],
    ) -> dict[rn.RegisterName, Result[Any]]:
        if rn.ACTIVE_POWER_LIMITATION_MODE in names:
            raise ReadException("rejected", modbus_exception_code=0x03)
        return {name: Result(1, None) for name in names}

    async def _battery_batch(
        names: list[rn.RegisterName],
    ) -> dict[rn.RegisterName, Result[Any]]:
        if rn.STORAGE_UNIT_1_WORKING_MODE_B in names:
            raise DecodeError(
                "Failed to decode value of register 37006: 12 is not a valid StorageWorkingModesB"
            )
        return {name: Result(50, "%") for name in names}

    async def _main_batch(
        names: list[rn.RegisterName],
    ) -> dict[rn.RegisterName, Result[Any]]:
        if rn.INPUT_POWER in names and rn.ACTIVE_POWER in names:
            raise ReadException("gap", modbus_exception_code=0x02)
        return {name: Result(100, "W") for name in names}

    unsub_cfg_good = config_coord.async_add_listener(
        lambda: None, {"register_names": [rn.ACTIVE_POWER_PERCENTAGE_DERATING]}
    )
    unsub_cfg_bad = config_coord.async_add_listener(
        lambda: None, {"register_names": [rn.ACTIVE_POWER_LIMITATION_MODE]}
    )
    unsub_bat_bad = battery_coord.async_add_listener(
        lambda: None, {"register_names": [rn.STORAGE_UNIT_1_WORKING_MODE_B]}
    )
    try:
        device.batch_update = AsyncMock(side_effect=_config_batch)  # type: ignore[method-assign]
        await config_coord._async_update_data()

        device.batch_update = AsyncMock(side_effect=_battery_batch)  # type: ignore[method-assign]
        await battery_coord._async_update_data()

        device.batch_update = AsyncMock(side_effect=_main_batch)  # type: ignore[method-assign]
        await inv_data.update_coordinator._async_update_data()

        # Also mark config coordinator failed to check failed_coordinators reporting
        config_coord.last_update_success = False

        diagnostics: dict[str, Any] = await get_diagnostics_for_config_entry(
            hass, hass_client, entry
        )
    finally:
        unsub_cfg_good()
        unsub_cfg_bad()
        unsub_bat_bad()

    dev_diag = diagnostics["device_1"]
    assert dev_diag["rejected_registers"] == {
        "config": [
            {
                "register": rn.ACTIVE_POWER_LIMITATION_MODE,
                "address": 47419,
                "exception_code": "0x03",
            }
        ]
    }
    assert dev_diag["decode_error_registers"] == {
        "battery": [
            {
                "register": rn.STORAGE_UNIT_1_WORKING_MODE_B,
                "address": 37006,
                "error": "Failed to decode value of register 37006: 12 is not a valid StorageWorkingModesB",
            }
        ]
    }
    assert dev_diag["batch_splits"] == {
        "main": [
            {
                "after_register": rn.DAY_ACTIVE_POWER_PEAK,
                "address": 32078,
            }
        ]
    }
    assert dev_diag["failed_coordinators"] == ["config"]
