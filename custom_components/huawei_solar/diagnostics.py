"""Diagnostics support for Huawei Solar."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_PASSWORD, CONF_UNIQUE_ID, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from huawei_solar import EMMADevice, RegisterName, register_names as rn
from huawei_solar.registers import REGISTERS

from .types import (
    HuaweiSolarConfigEntry,
    HuaweiSolarDeviceData,
    HuaweiSolarInverterData,
)
from .update_coordinator import (
    HuaweiSolarOptimizerUpdateCoordinator,
    HuaweiSolarUpdateCoordinator,
)

TO_REDACT = {
    CONF_PASSWORD,
    CONF_UNIQUE_ID,
    CONF_USERNAME,
    "previous_unique_id",
    "serial_number",
    rn.CHARGER_ESN,
    rn.MONITORING_BOARD_SN,
    rn.PV_PLANT_ID,
    rn.REGKEY,
    rn.SDONGLE_4G_APN,
    rn.SDONGLE_4G_DIAL_NUMBER,
    rn.SDONGLE_4G_USER_NAME,
    rn.SMARTLOAD_SERIAL_NUMBER,
    rn.SMARTLOGGER_EQUIPMENT_SERIAL_NUMBER_ESN,
    rn.STORAGE_UNIT_1_BATTERY_PACK_1_SERIAL_NUMBER,
    rn.STORAGE_UNIT_1_BATTERY_PACK_2_SERIAL_NUMBER,
    rn.STORAGE_UNIT_1_BATTERY_PACK_3_SERIAL_NUMBER,
    rn.STORAGE_UNIT_1_BATTERY_PACK_4_SERIAL_NUMBER,
    rn.STORAGE_UNIT_1_SERIAL_NUMBER,
    rn.STORAGE_UNIT_2_BATTERY_PACK_1_SERIAL_NUMBER,
    rn.STORAGE_UNIT_2_BATTERY_PACK_2_SERIAL_NUMBER,
    rn.STORAGE_UNIT_2_BATTERY_PACK_3_SERIAL_NUMBER,
    rn.STORAGE_UNIT_2_SERIAL_NUMBER,
    "storage_unit_2_battery_pack_4_serial_number",
}


def _register_address(register_name: RegisterName) -> int | None:
    """Return the Modbus register address for diagnostics, or None if unknown."""
    reg_def = REGISTERS.get(register_name)
    return reg_def.register if reg_def is not None else None


def _collect_coordinator_diagnostics(
    dd: HuaweiSolarDeviceData,
) -> dict[str, Any]:
    """Summarize rejected registers, batch splits, and failed coordinators for a device."""
    coordinators: list[
        tuple[
            str,
            HuaweiSolarUpdateCoordinator | HuaweiSolarOptimizerUpdateCoordinator | None,
        ]
    ] = [
        ("main", dd.update_coordinator),
        ("config", dd.configuration_update_coordinator),
    ]
    if isinstance(dd, HuaweiSolarInverterData):
        coordinators.extend(
            [
                ("power_meter", dd.power_meter_update_coordinator),
                ("battery", dd.energy_storage_update_coordinator),
                ("optimizer", dd.optimizer_update_coordinator),
            ]
        )

    rejected_registers: dict[str, list[dict[str, Any]]] = {}
    decode_error_registers: dict[str, list[dict[str, Any]]] = {}
    batch_splits: dict[str, list[dict[str, Any]]] = {}
    failed_coordinators: list[str] = []

    for label, coordinator in coordinators:
        if coordinator is None:
            continue
        if not coordinator.last_update_success:
            failed_coordinators.append(label)
        if isinstance(coordinator, HuaweiSolarUpdateCoordinator):
            if coordinator.rejected_registers:
                rejected_registers[label] = [
                    {
                        "register": str(reg),
                        "address": _register_address(reg),
                        "exception_code": (
                            f"0x{code:02x}" if code is not None else None
                        ),
                    }
                    for reg, code in sorted(
                        coordinator.rejected_registers.items(),
                        key=lambda item: (
                            _register_address(item[0]) or -1,
                            str(item[0]),
                        ),
                    )
                ]
            if coordinator.decode_error_registers:
                decode_error_registers[label] = [
                    {
                        "register": str(reg),
                        "address": _register_address(reg),
                        "error": err_msg,
                    }
                    for reg, err_msg in sorted(
                        coordinator.decode_error_registers.items(),
                        key=lambda item: (
                            _register_address(item[0]) or -1,
                            str(item[0]),
                        ),
                    )
                ]
            if coordinator.split_after:
                batch_splits[label] = [
                    {
                        "after_register": str(reg),
                        "address": _register_address(reg),
                    }
                    for reg in coordinator.split_after
                ]

    info: dict[str, Any] = {}
    if rejected_registers:
        info["rejected_registers"] = rejected_registers
    if decode_error_registers:
        info["decode_error_registers"] = decode_error_registers
    if batch_splits:
        info["batch_splits"] = batch_splits
    if failed_coordinators:
        info["failed_coordinators"] = failed_coordinators
    return info


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: HuaweiSolarConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    device_datas: list[HuaweiSolarDeviceData] = entry.runtime_data

    diagnostics_data: dict[str, Any] = {
        "config_entry_data": dict(entry.data),
        "entities": {
            entity_entry.entity_id: entity_entry.extended_dict
            for entity_entry in er.async_entries_for_config_entry(
                er.async_get(hass), entry.entry_id
            )
        },
    }
    for dd in device_datas:
        if isinstance(dd, HuaweiSolarInverterData):
            diagnostics_data[f"device_{dd.device.client.unit_id}"] = {
                "_type": "SUN2000",
                "model_name": dd.device.model_name,
                "firmware_version": dd.device.firmware_version,
                "software_version": dd.device.software_version,
                "pv_string_count": dd.device.pv_string_count,
                "has_optimizers": dd.device.has_optimizers,
                "battery_type": dd.device.battery_type,
                "battery_1_type": dd.device.battery_1_type,
                "battery_2_type": dd.device.battery_2_type,
                "power_meter_type": dd.device.power_meter_type,
                "supports_capacity_control": dd.device.supports_capacity_control,
                "supports_ess_low_power": dd.device.supports_ess_low_power,
                "supports_charge_from_grid_power": dd.device.supports_charge_from_grid_power,
                "supports_discharge_power_adjustment": dd.device.supports_discharge_power_adjustment,
                "supports_recharge": dd.device.supports_recharge,
                "supports_third_party_control": dd.device.supports_third_party_control,
                "parameters_held_by_energy_manager": dd.device.parameters_held_by_energy_manager,
            }

            if dd.power_meter_update_coordinator:
                diagnostics_data[
                    f"device_{dd.device.client.unit_id}_power_meter_data"
                ] = dd.power_meter_update_coordinator.data

            if dd.energy_storage_update_coordinator:
                diagnostics_data[f"device_{dd.device.client.unit_id}_battery_data"] = (
                    dd.energy_storage_update_coordinator.data
                )

            if dd.optimizer_update_coordinator:
                diagnostics_data[
                    f"device_{dd.device.client.unit_id}_optimizer_data"
                ] = dd.optimizer_update_coordinator.data
        elif isinstance(dd.device, EMMADevice):
            diagnostics_data[f"device_{dd.device.client.unit_id}"] = {
                "_type": type(dd.device).__name__,
                "model_name": dd.device.model_name,
                "serial_number": dd.device.serial_number,
                "software_version": dd.device.software_version,
                "battery_type": dd.device.battery_type,
                "has_battery": dd.device.has_battery,
                "supports_capacity_control": dd.device.supports_capacity_control,
                "supports_power_limited_grid_connection": dd.device.supports_power_limited_grid_connection,
                "supports_di_scheduling": dd.device.supports_di_scheduling,
            }
        else:
            diagnostics_data[f"device_{dd.device.client.unit_id}"] = {
                "_type": type(dd.device).__name__,
                "model_name": dd.device.model_name,
            }

        diagnostics_data[f"device_{dd.device.client.unit_id}"].update(
            _collect_coordinator_diagnostics(dd)
        )

        diagnostics_data[f"device_{dd.device.client.unit_id}_data"] = (
            dd.update_coordinator.data
        )

        if dd.configuration_update_coordinator:
            diagnostics_data[f"device_{dd.device.client.unit_id}_config_data"] = (
                dd.configuration_update_coordinator.data
            )

    return async_redact_data(diagnostics_data, TO_REDACT)
