"""Tests for Huawei Solar button entities."""

from __future__ import annotations

from unittest.mock import AsyncMock, call, patch

import pytest
from homeassistant.components.button import DOMAIN as BUTTON_DOMAIN, SERVICE_PRESS
from homeassistant.const import ATTR_ENTITY_ID, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from huawei_solar import (
    HuaweiSolarException,
    register_names as rn,
    register_values as rv,
)

from custom_components.huawei_solar.const import DOMAIN

from .conftest import (
    as_mock,
    make_config_entry,
    make_sun2000_device,
    setup_integration,
)


async def test_button_only_created_with_battery_and_parameter_configuration(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """Test stop_forcible_charge button requires both battery and parameter configuration."""
    # Disabled parameter configuration
    dev1 = make_sun2000_device(battery_1_type=rv.StorageProductModel.HUAWEI_LUNA2000)
    e1 = make_config_entry(entry_id="btn_no_cfg", enable_parameter_configuration=False)
    with patch("custom_components.huawei_solar.PLATFORMS", [Platform.BUTTON]):
        await setup_integration(hass, e1, dev1)
    assert er.async_entries_for_config_entry(entity_registry, e1.entry_id) == []

    # Enabled parameter configuration, no battery
    dev2 = make_sun2000_device(
        serial_number="HV2210000002", battery_1_type=rv.StorageProductModel.NONE
    )
    e2 = make_config_entry(
        entry_id="btn_no_bat",
        unique_id=dev2.serial_number,
        enable_parameter_configuration=True,
    )
    with patch("custom_components.huawei_solar.PLATFORMS", [Platform.BUTTON]):
        await setup_integration(hass, e2, dev2)
    assert er.async_entries_for_config_entry(entity_registry, e2.entry_id) == []


async def test_stop_forcible_charge_button_press_and_error(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """Test pressing stop_forcible_charge writes all 5 stop registers and handles errors."""
    device = make_sun2000_device(battery_1_type=rv.StorageProductModel.HUAWEI_LUNA2000)
    entry = make_config_entry(enable_parameter_configuration=True)

    with patch("custom_components.huawei_solar.PLATFORMS", [Platform.BUTTON]):
        await setup_integration(hass, entry, device)

    entity_id = entity_registry.async_get_entity_id(
        BUTTON_DOMAIN, DOMAIN, f"{device.serial_number}_stop_forcible_charge"
    )
    assert entity_id is not None

    await hass.services.async_call(
        BUTTON_DOMAIN,
        SERVICE_PRESS,
        {ATTR_ENTITY_ID: entity_id},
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

    device.__dict__["set"] = AsyncMock(side_effect=HuaweiSolarException("comm error"))
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            BUTTON_DOMAIN,
            SERVICE_PRESS,
            {ATTR_ENTITY_ID: entity_id},
            blocking=True,
        )
