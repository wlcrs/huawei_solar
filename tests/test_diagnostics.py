"""Tests for Huawei Solar diagnostics."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant
from huawei_solar import Result, register_names as rn, register_values as rv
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
    assert diagnostics["device_1"]["_type"] == "SUN2000"
    assert (
        diagnostics["device_1_battery_data"][rn.STORAGE_UNIT_1_SERIAL_NUMBER]
        == "**REDACTED**"
    )
    assert "device_1_power_meter_data" in diagnostics
    assert "device_1_optimizer_data" in diagnostics
    assert "device_1_config_data" in diagnostics

    # Snapshot top-level structure excluding volatile entity registry IDs/timestamps
    assert diagnostics == snapshot(
        exclude=props("created_at", "modified_at", "id", "device_id", "config_entry_id")
    )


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
    assert diagnostics["device_0"]["serial_number"] == "**REDACTED**"
    assert diagnostics["device_100"]["_type"] == "SDongleDevice"
    assert "serial_number" not in diagnostics["device_100"]
    assert diagnostics["device_100_data"][rn.SDONGLE_4G_APN] == "**REDACTED**"
    assert diagnostics["device_100_data"][rn.SDONGLE_4G_USER_NAME] == "**REDACTED**"

    assert diagnostics == snapshot(
        exclude=props("created_at", "modified_at", "id", "device_id", "config_entry_id")
    )
