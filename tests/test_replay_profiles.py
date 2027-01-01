"""End-to-end Home Assistant integration smoke tests replaying real Modbus traffic."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from homeassistant.components.number import (
    ATTR_VALUE,
    DOMAIN as NUMBER_DOMAIN,
    SERVICE_SET_VALUE,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from huawei_solar import (
    EMMADevice,
    SUN2000Device,
    register_names as rn,
    register_values as rv,
)
from huawei_solar.modbus_client import AsyncHuaweiSolarClient
from huawei_solar.registers import REGISTERS

from custom_components.huawei_solar.const import DOMAIN
from custom_components.huawei_solar.registers import (
    PHASE_A_ACTIVE_POWER_PERCENTAGE,
    PHASE_B_ACTIVE_POWER_PERCENTAGE,
    PHASE_C_ACTIVE_POWER_PERCENTAGE,
)
from custom_components.huawei_solar.types import HuaweiSolarInverterData

from .conftest import make_config_entry
from .replay_transport import ReplayTransport

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "modbus"


async def test_replay_emma_and_sun2000_10k_lc0_from_issue_1382(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Replay full setup, polling, and write round-trip for EMMA-A02 + SUN2000-10K-LC0 (#1382)."""
    transport = ReplayTransport.from_file(
        FIXTURES_DIR / "emma_sun2000_10k_lc0_issue_1382.json"
    )
    # Issue #1382 was captured on v2.1.x before v2.3 added EMMA config registers
    # to the configuration coordinator; seed them in memory so elevated-permission
    # setup exercises the full write + refresh round-trip against the real inverter map.
    for reg_name in (
        rn.EMMA_ESS_CONTROL_MODE,
        rn.EMMA_TOU_PREFERRED_USE_OF_SURPLUS_PV_POWER,
        rn.EMMA_TOU_MAXIMUM_POWER_FOR_CHARGING_BATTERIES_FROM_GRID,
        rn.EMMA_MAXIMUM_FEED_GRID_POWER_WATT,
    ):
        reg_def = REGISTERS[reg_name]
        transport.seed_registers(0, reg_def.register, [0] * reg_def.length)

    client = AsyncHuaweiSolarClient(transport, unit_id=0)
    entry = make_config_entry(
        unique_id="TESTSN00",
        title="EMMA-A02",
        slave_ids=[0, 3],
        enable_parameter_configuration=True,
        username=None,
        password=None,
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.huawei_solar.create_tcp_client",
        return_value=client,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert len(entry.runtime_data) == 2

    emma_data, inv_data = entry.runtime_data
    assert isinstance(emma_data.device, EMMADevice)
    assert emma_data.device.model_name == "EMMA-A02"
    assert emma_data.device.serial_number == "TESTSN00"

    assert isinstance(inv_data, HuaweiSolarInverterData)
    assert isinstance(inv_data.device, SUN2000Device)
    assert inv_data.device.model_name == "SUN2000-10K-LC0"
    assert inv_data.device.serial_number == "TESTSN03"
    # Meter at 37100 returned IllegalDataValue (0x03) behind EMMA -> no inverter meter device
    assert inv_data.power_meter is None
    assert inv_data.connected_energy_storage is not None

    assert (
        device_registry.async_get_device_by_identifier(
            (DOMAIN, "TESTSN00"), entry.entry_id
        )
        is not None
    )
    assert (
        device_registry.async_get_device_by_identifier(
            (DOMAIN, "TESTSN03"), entry.entry_id
        )
        is not None
    )

    # Write a number entity and verify the Modbus write mutates replay memory & refreshes cleanly
    max_chg_id = entity_registry.async_get_entity_id(
        NUMBER_DOMAIN, DOMAIN, f"TESTSN03_{rn.STORAGE_MAXIMUM_CHARGING_POWER}"
    )
    assert max_chg_id is not None
    await hass.services.async_call(
        NUMBER_DOMAIN,
        SERVICE_SET_VALUE,
        {ATTR_ENTITY_ID: max_chg_id, ATTR_VALUE: 4000.0},
        blocking=True,
    )
    assert any(uid == 3 for uid, _, _ in transport.writes)
    updated_state = hass.states.get(max_chg_id)
    assert updated_state is not None
    assert updated_state.state == "4000"

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert not transport.is_open()


async def test_replay_sun2000_8ktl_m1_full_zero_seed_with_22_optimizers_issue_1384(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Replay complete zero-seed SUN2000-8KTL-M1 + meter + LUNA2000 + 22 optimizers (#1384)."""
    transport = ReplayTransport.from_file(
        FIXTURES_DIR / "sun2000_8ktl_m1_optimizers_issue_1384.json"
    )
    client = AsyncHuaweiSolarClient(transport, unit_id=1)
    entry = make_config_entry(
        unique_id="TESTSN01",
        title="SUN2000-8KTL-M1",
        slave_ids=[1],
        enable_parameter_configuration=True,
        username="",
        password="",
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.huawei_solar.create_tcp_client",
        return_value=client,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert len(entry.runtime_data) == 1

    inv_data = entry.runtime_data[0]
    assert isinstance(inv_data, HuaweiSolarInverterData)
    assert inv_data.device.model_name == "SUN2000-8KTL-M1"
    assert inv_data.device.power_meter_type == rv.MeterType.THREE_PHASE
    assert inv_data.device.battery_type == rv.StorageProductModel.HUAWEI_LUNA2000
    assert inv_data.device.has_optimizers == 22
    assert inv_data.optimizer_device_infos is not None
    assert len(inv_data.optimizer_device_infos) == 22

    # Every entity has a unique unique_id (#1298)
    entries = er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    unique_ids = [e.unique_id for e in entries]
    assert len(unique_ids) == len(set(unique_ids))

    # All 22 optimizer devices and power sensors were created from real 0x44/0x45 bytes
    for idx in range(1, 23):
        opt_sn = f"TESTOPT01{idx:03d}"
        assert (
            device_registry.async_get_device_by_identifier(
                (DOMAIN, opt_sn), entry.entry_id
            )
            is not None
        )
        power_entity_id = entity_registry.async_get_entity_id(
            "sensor", DOMAIN, f"{opt_sn}_output_power"
        )
        assert power_entity_id is not None
        power_state = hass.states.get(power_entity_id)
        assert power_state is not None
        assert float(power_state.state) >= 0.0

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert not transport.is_open()


async def test_replay_emma_and_sun2000_6k_map0_with_11_optimizers_from_issue_1414(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Replay full setup including real 0x41 optimizer file transfers for EMMA-A02 + SUN2000-6K-MAP0 (#1414)."""
    transport = ReplayTransport.from_file(
        FIXTURES_DIR / "emma_sun2000_6k_map0_issue_1414.json"
    )
    client = AsyncHuaweiSolarClient(transport, unit_id=0)
    entry = make_config_entry(
        unique_id="TESTSN00",
        title="EMMA-A02",
        slave_ids=[0, 36],
        enable_parameter_configuration=False,
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.huawei_solar.create_tcp_client",
        return_value=client,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert len(entry.runtime_data) == 2

    emma_data, inv_data = entry.runtime_data
    assert isinstance(emma_data.device, EMMADevice)
    assert isinstance(inv_data, HuaweiSolarInverterData)
    assert inv_data.device.model_name == "SUN2000-6K-MAP0"
    assert inv_data.device.has_optimizers == 11
    assert inv_data.optimizer_update_coordinator is not None
    assert inv_data.optimizer_device_infos is not None
    assert len(inv_data.optimizer_device_infos) == 11

    # Verify anonymized optimizer devices and decoded real-time power sensors were created
    for idx in range(1, 12):
        opt_sn = f"TESTOPT36{idx:03d}"
        assert (
            device_registry.async_get_device_by_identifier(
                (DOMAIN, opt_sn), entry.entry_id
            )
            is not None
        )
        power_entity_id = entity_registry.async_get_entity_id(
            "sensor", DOMAIN, f"{opt_sn}_output_power"
        )
        assert power_entity_id is not None
        power_state = hass.states.get(power_entity_id)
        assert power_state is not None
        assert float(power_state.state) >= 0.0

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert not transport.is_open()


@pytest.mark.parametrize(
    ("raw_values", "expected_states"),
    [
        ([20000, 20000, 20000], ["200.0", "200.0", "200.0"]),
        ([1455, 111, 599], ["14.55", "1.11", "5.99"]),
        ([0xFFFF, 0, 10000], ["-0.01", "0.0", "100.0"]),
        # Not seeded: the inverter rejects the registers with IllegalDataAddress
        (None, ["unavailable", "unavailable", "unavailable"]),
    ],
)
async def test_replay_phase_active_power_percentage(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    raw_values: list[int] | None,
    expected_states: list[str],
) -> None:
    """Enabled phase percentages are decoded, and do no harm when unsupported."""
    transport = ReplayTransport.from_file(
        FIXTURES_DIR / "sun2000_8ktl_m1_optimizers_issue_1384.json"
    )
    if raw_values is not None:
        transport.seed_registers(1, 45235, raw_values)
    client = AsyncHuaweiSolarClient(transport, unit_id=1)
    entry = make_config_entry(
        unique_id="TESTSN01", title="SUN2000-8KTL-M1", slave_ids=[1]
    )
    entry.add_to_hass(hass)

    # These sensors are disabled by default: register them as enabled by the user
    entity_ids = [
        entity_registry.async_get_or_create(
            "sensor", DOMAIN, f"TESTSN01_{register_name}", config_entry=entry
        ).entity_id
        for register_name in (
            PHASE_A_ACTIVE_POWER_PERCENTAGE,
            PHASE_B_ACTIVE_POWER_PERCENTAGE,
            PHASE_C_ACTIVE_POWER_PERCENTAGE,
        )
    ]

    with patch(
        "custom_components.huawei_solar.create_tcp_client",
        return_value=client,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    coordinator = entry.runtime_data[0].update_coordinator
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    states = [hass.states.get(entity_id) for entity_id in entity_ids]
    assert [state.state for state in states if state] == expected_states

    # The other inverter sensors keep working either way
    assert coordinator.last_update_success
    active_power_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"TESTSN01_{rn.ACTIVE_POWER}"
    )
    assert active_power_id is not None
    active_power_state = hass.states.get(active_power_id)
    assert active_power_state is not None
    assert float(active_power_state.state) >= 0.0

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


def test_phase_active_power_percentage_registers_are_read_only() -> None:
    """The inverter accepts writes to these registers, the integration must not."""
    for register_name in (
        PHASE_A_ACTIVE_POWER_PERCENTAGE,
        PHASE_B_ACTIVE_POWER_PERCENTAGE,
        PHASE_C_ACTIVE_POWER_PERCENTAGE,
    ):
        assert not REGISTERS[register_name].writeable
