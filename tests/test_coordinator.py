"""Tests for Huawei Solar DataUpdateCoordinators."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed
from huawei_solar import (
    ConnectionInterruptedException,
    DecodeError,
    HuaweiSolarException,
    InvalidCredentials,
    ReadException,
    Result,
    register_names as rn,
)

from custom_components.huawei_solar.update_coordinator import (
    HuaweiSolarOptimizerUpdateCoordinator,
    HuaweiSolarUpdateCoordinator,
)

from .conftest import (
    as_mock,
    make_config_entry,
    make_default_optimizer_data,
    make_sun2000_device,
)

_LOGGER = logging.getLogger(__name__)


async def test_update_coordinator_initial_and_context_registers(
    hass: HomeAssistant,
) -> None:
    """Test initial_registers are used on first refresh, then entity contexts take over."""
    device = make_sun2000_device(
        registers={
            rn.ACTIVE_POWER: Result(3500, "W"),
            rn.INPUT_POWER: Result(3600, "W"),
            rn.INTERNAL_TEMPERATURE: Result(42.1, "°C"),
        }
    )
    entry = make_config_entry()
    entry.add_to_hass(hass)

    coordinator = HuaweiSolarUpdateCoordinator(
        hass,
        _LOGGER,
        config_entry=entry,
        device=device,
        name="test_coord",
        update_interval=timedelta(seconds=30),
        initial_registers=[rn.ACTIVE_POWER],
    )

    # First refresh uses initial_registers when no listeners/contexts exist yet
    data = await coordinator._async_update_data()
    assert data == {rn.ACTIVE_POWER: Result(3500, "W")}
    as_mock(device.batch_update).assert_awaited_once_with([rn.ACTIVE_POWER])

    # Second refresh with still no contexts returns empty without polling device
    as_mock(device.batch_update).reset_mock()
    data = await coordinator._async_update_data()
    assert data == {}
    as_mock(device.batch_update).assert_not_awaited()

    # Adding listeners with contexts switches polling to those registers
    unsub_1 = coordinator.async_add_listener(
        lambda: None, {"register_names": [rn.INPUT_POWER, rn.ACTIVE_POWER]}
    )
    unsub_2 = coordinator.async_add_listener(
        lambda: None, {"register_names": [rn.INTERNAL_TEMPERATURE]}
    )
    try:
        data = await coordinator._async_update_data()
        assert set(data.keys()) == {
            rn.ACTIVE_POWER,
            rn.INPUT_POWER,
            rn.INTERNAL_TEMPERATURE,
        }
    finally:
        unsub_1()
        unsub_2()


@pytest.mark.parametrize(
    ("exc", "expected_error"),
    [
        (TimeoutError("timeout"), UpdateFailed),
        (
            ConnectionInterruptedException("interrupted"),
            UpdateFailed,
        ),
        (
            ReadException("read err", modbus_exception_code=0x01),
            UpdateFailed,
        ),
        (HuaweiSolarException("generic"), UpdateFailed),
        (InvalidCredentials("bad creds"), ConfigEntryAuthFailed),
    ],
)
async def test_update_coordinator_error_mapping(
    hass: HomeAssistant,
    exc: Exception,
    expected_error: type[Exception],
) -> None:
    """Test device exceptions are mapped to UpdateFailed or ConfigEntryAuthFailed."""
    device = make_sun2000_device()
    device.batch_update = AsyncMock(side_effect=exc)  # type: ignore[method-assign]
    entry = make_config_entry()
    entry.add_to_hass(hass)

    coordinator = HuaweiSolarUpdateCoordinator(
        hass,
        _LOGGER,
        config_entry=entry,
        device=device,
        name="test_coord",
        initial_registers=[rn.ACTIVE_POWER],
    )

    with pytest.raises(expected_error):
        await coordinator._async_update_data()


async def test_update_coordinator_rejected_register_logs_once(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Test rejected register guidance is logged only on the first consecutive failure."""
    device = make_sun2000_device()
    device.batch_update = AsyncMock(  # type: ignore[method-assign]
        side_effect=ReadException("illegal data address", modbus_exception_code=0x02)
    )
    entry = make_config_entry()
    entry.add_to_hass(hass)

    coordinator = HuaweiSolarUpdateCoordinator(
        hass,
        _LOGGER,
        config_entry=entry,
        device=device,
        name="test_coord",
    )
    unsub = coordinator.async_add_listener(
        lambda: None, {"register_names": [rn.ACTIVE_POWER]}
    )
    try:
        caplog.set_level(logging.ERROR)
        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()
        assert "rejected a read request" in caplog.text

        # Simulate HA setting last_update_success = False after first failure
        coordinator.last_update_success = False
        caplog.clear()
        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()
        assert "rejected a read request" not in caplog.text
    finally:
        unsub()


async def test_optimizer_coordinator_success_and_errors(hass: HomeAssistant) -> None:
    """Test optimizer coordinator returns data and maps errors including DecodeError retry_after."""
    _, rt_data = make_default_optimizer_data()
    device = make_sun2000_device(has_optimizers=True, optimizer_history_data=rt_data)
    entry = make_config_entry()
    entry.add_to_hass(hass)

    coordinator = HuaweiSolarOptimizerUpdateCoordinator(
        hass,
        _LOGGER,
        device=device,
        optimizer_device_infos={},
        config_entry=entry,
        name="opt_coord",
    )

    assert await coordinator._async_update_data() == rt_data

    # DecodeError sets retry_after = 300 seconds
    device.get_latest_optimizer_history_data = AsyncMock(  # type: ignore[method-assign]
        side_effect=DecodeError("corrupt file")
    )
    with pytest.raises(UpdateFailed) as exc_info:
        await coordinator._async_update_data()
    assert exc_info.value.retry_after == 300

    # Other errors
    for exc, expected in (
        (TimeoutError("t"), UpdateFailed),
        (ConnectionInterruptedException("c"), UpdateFailed),
        (HuaweiSolarException("h"), UpdateFailed),
        (InvalidCredentials("auth"), ConfigEntryAuthFailed),
    ):
        device.get_latest_optimizer_history_data = AsyncMock(side_effect=exc)  # type: ignore[method-assign]
        with pytest.raises(expected):
            await coordinator._async_update_data()


async def test_update_coordinator_bisects_single_rejected_register_and_quarantines(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """One rejected register (0x03) is isolated and skipped while healthy registers stay available (#1519)."""
    values: dict[rn.RegisterName, Result[Any]] = {
        rn.ACTIVE_POWER: Result(3500, "W"),
        rn.INPUT_POWER: Result(3600, "W"),
        rn.INTERNAL_TEMPERATURE: Result(42.1, "°C"),
        rn.EFFICIENCY: Result(98.2, "%"),
        rn.ACTIVE_POWER_LIMITATION_MODE: Result(0, None),
    }

    async def _batch_update(
        names: list[rn.RegisterName],
    ) -> dict[rn.RegisterName, Result[Any]]:
        if rn.ACTIVE_POWER_LIMITATION_MODE in names:
            raise ReadException(
                "Failed to read registers active_power_limitation_mode",
                modbus_exception_code=0x03,
            )
        return {name: values[name] for name in names}

    device = make_sun2000_device()
    device.batch_update = AsyncMock(side_effect=_batch_update)  # type: ignore[method-assign]
    entry = make_config_entry()
    entry.add_to_hass(hass)

    coordinator = HuaweiSolarUpdateCoordinator(
        hass,
        _LOGGER,
        config_entry=entry,
        device=device,
        name="test_coord",
    )
    unsubs = [
        coordinator.async_add_listener(lambda: None, {"register_names": [reg]})
        for reg in values
    ]
    try:
        caplog.set_level(logging.ERROR)
        data = await coordinator._async_update_data()
        assert set(data.keys()) == set(values) - {rn.ACTIVE_POWER_LIMITATION_MODE}
        assert "active_power_limitation_mode (Modbus 0x03)" in caplog.text

        # Subsequent poll skips the quarantined register in a single batch call with no errors
        as_mock(device.batch_update).reset_mock()
        caplog.clear()
        data2 = await coordinator._async_update_data()
        assert set(data2.keys()) == set(values) - {rn.ACTIVE_POWER_LIMITATION_MODE}
        assert as_mock(device.batch_update).await_count == 1
        assert (
            rn.ACTIVE_POWER_LIMITATION_MODE
            not in as_mock(device.batch_update).call_args.args[0]
        )
        assert caplog.text == ""
    finally:
        for unsub in unsubs:
            unsub()


async def test_update_coordinator_clears_quarantine_when_entity_disabled_and_reenabled(
    hass: HomeAssistant,
) -> None:
    """Disabling and re-enabling a quarantined entity retries reading its register."""
    reject_bad = True

    async def _batch_update(
        names: list[rn.RegisterName],
    ) -> dict[rn.RegisterName, Result[Any]]:
        if reject_bad and rn.ACTIVE_POWER_LIMITATION_MODE in names:
            raise ReadException("rejected", modbus_exception_code=0x02)
        return {name: Result(1, None) for name in names}

    device = make_sun2000_device()
    device.batch_update = AsyncMock(side_effect=_batch_update)  # type: ignore[method-assign]
    entry = make_config_entry()
    entry.add_to_hass(hass)

    coordinator = HuaweiSolarUpdateCoordinator(
        hass, _LOGGER, config_entry=entry, device=device, name="test_coord"
    )
    unsub_good = coordinator.async_add_listener(
        lambda: None, {"register_names": [rn.ACTIVE_POWER]}
    )
    unsub_bad = coordinator.async_add_listener(
        lambda: None, {"register_names": [rn.ACTIVE_POWER_LIMITATION_MODE]}
    )
    try:
        data = await coordinator._async_update_data()
        assert list(data.keys()) == [rn.ACTIVE_POWER]

        # Disable the bad entity -> poll forgets its quarantine
        unsub_bad()
        await coordinator._async_update_data()

        # Re-enable after firmware now supports it -> register is read again
        reject_bad = False
        unsub_bad = coordinator.async_add_listener(
            lambda: None, {"register_names": [rn.ACTIVE_POWER_LIMITATION_MODE]}
        )
        data = await coordinator._async_update_data()
        assert set(data.keys()) == {rn.ACTIVE_POWER, rn.ACTIVE_POWER_LIMITATION_MODE}
    finally:
        unsub_good()
        unsub_bad()


async def test_update_coordinator_splits_across_unmapped_register_gap(
    hass: HomeAssistant,
) -> None:
    """When two registers fail only when combined, bisect learns the gap split without quarantining."""

    async def _batch_update(
        names: list[rn.RegisterName],
    ) -> dict[rn.RegisterName, Result[Any]]:
        if rn.INPUT_POWER in names and rn.ACTIVE_POWER in names:
            raise ReadException("gap error", modbus_exception_code=0x02)
        return {name: Result(100, "W") for name in names}

    device = make_sun2000_device()
    device.batch_update = AsyncMock(side_effect=_batch_update)  # type: ignore[method-assign]
    entry = make_config_entry()
    entry.add_to_hass(hass)

    coordinator = HuaweiSolarUpdateCoordinator(
        hass, _LOGGER, config_entry=entry, device=device, name="test_coord"
    )
    unsub = coordinator.async_add_listener(
        lambda: None, {"register_names": [rn.INPUT_POWER, rn.ACTIVE_POWER]}
    )
    try:
        data = await coordinator._async_update_data()
        assert set(data.keys()) == {rn.INPUT_POWER, rn.ACTIVE_POWER}

        # Next poll directly reads the two segments without hitting the combined error
        as_mock(device.batch_update).reset_mock()
        data2 = await coordinator._async_update_data()
        assert set(data2.keys()) == {rn.INPUT_POWER, rn.ACTIVE_POWER}
        assert as_mock(device.batch_update).await_count == 2
        assert as_mock(device.batch_update).call_args_list[0].args[0] == [
            rn.INPUT_POWER
        ]
        assert as_mock(device.batch_update).call_args_list[1].args[0] == [
            rn.ACTIVE_POWER
        ]
    finally:
        unsub()


async def test_update_coordinator_aborts_bisect_when_all_or_too_many_registers_fail(
    hass: HomeAssistant,
) -> None:
    """When all registers fail (or > cap), raise UpdateFailed without quarantining anything."""
    device = make_sun2000_device()
    device.batch_update = AsyncMock(  # type: ignore[method-assign]
        side_effect=ReadException("all rejected", modbus_exception_code=0x02)
    )
    entry = make_config_entry()
    entry.add_to_hass(hass)

    coordinator = HuaweiSolarUpdateCoordinator(
        hass, _LOGGER, config_entry=entry, device=device, name="test_coord"
    )
    unsub = coordinator.async_add_listener(
        lambda: None,
        {
            "register_names": [
                rn.INPUT_POWER,
                rn.ACTIVE_POWER,
                rn.REACTIVE_POWER,
                rn.EFFICIENCY,
                rn.INTERNAL_TEMPERATURE,
            ]
        },
    )
    try:
        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()
        # Quarantine must remain empty so next poll still attempts all registers
        assert coordinator.rejected_registers == {}
        assert coordinator.split_after == []
    finally:
        unsub()


async def test_update_coordinator_does_not_bisect_on_0x04_or_meter_offline(
    hass: HomeAssistant,
) -> None:
    """0x04 (ServerDeviceFailure) and power meter going offline must not bisect or quarantine."""
    device = make_sun2000_device()
    device.batch_update = AsyncMock(  # type: ignore[method-assign]
        side_effect=ReadException("device failure", modbus_exception_code=0x04)
    )
    entry = make_config_entry()
    entry.add_to_hass(hass)

    coordinator = HuaweiSolarUpdateCoordinator(
        hass, _LOGGER, config_entry=entry, device=device, name="test_coord"
    )
    unsub = coordinator.async_add_listener(
        lambda: None, {"register_names": [rn.INPUT_POWER, rn.ACTIVE_POWER]}
    )
    try:
        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()
        assert as_mock(device.batch_update).await_count == 1
        assert coordinator.rejected_registers == {}

        # Simulate power_meter_online flipping True -> False during a 0x02 failure
        async def _meter_goes_offline(
            _names: list[rn.RegisterName],
        ) -> dict[rn.RegisterName, Result[Any]]:
            device.power_meter_online = False
            raise ReadException("meter offline", modbus_exception_code=0x02)

        device.power_meter_online = True
        device.batch_update = AsyncMock(side_effect=_meter_goes_offline)  # type: ignore[method-assign]
        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()
        assert as_mock(device.batch_update).await_count == 1
        assert coordinator.rejected_registers == {}
    finally:
        unsub()


async def test_update_coordinator_mid_bisect_timeout_does_not_commit_quarantine(
    hass: HomeAssistant,
) -> None:
    """A TimeoutError mid-bisect aborts cleanly without committing partial quarantine state."""
    calls = 0

    async def _flaky_batch(
        names: list[rn.RegisterName],
    ) -> dict[rn.RegisterName, Result[Any]]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ReadException("bad reg", modbus_exception_code=0x03)
        if len(names) == 1 and names[0] == rn.INPUT_POWER:
            raise ReadException("bad reg", modbus_exception_code=0x03)
        if calls >= 3:
            raise TimeoutError("lost connection mid-bisect")
        raise ReadException("bad reg", modbus_exception_code=0x03)

    device = make_sun2000_device()
    device.batch_update = AsyncMock(side_effect=_flaky_batch)  # type: ignore[method-assign]
    entry = make_config_entry()
    entry.add_to_hass(hass)

    coordinator = HuaweiSolarUpdateCoordinator(
        hass, _LOGGER, config_entry=entry, device=device, name="test_coord"
    )
    unsub = coordinator.async_add_listener(
        lambda: None,
        {"register_names": [rn.INPUT_POWER, rn.ACTIVE_POWER, rn.INTERNAL_TEMPERATURE]},
    )
    try:
        with pytest.raises(UpdateFailed, match="Timeout"):
            await coordinator._async_update_data()
        assert coordinator.rejected_registers == {}
        assert coordinator.split_after == []
    finally:
        unsub()


async def test_update_coordinator_isolates_decode_error_and_recovers_automatically(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """An unknown enum value (DecodeError, #1530) isolates only that register and auto-recovers."""
    decode_error_msg: str | None = (
        "Failed to decode value of register 37006: 12 is not a valid StorageWorkingModesB"
    )
    values: dict[rn.RegisterName, Result[Any]] = {
        rn.STORAGE_CHARGE_DISCHARGE_POWER: Result(2500, "W"),
        rn.STORAGE_STATE_OF_CAPACITY: Result(65.0, "%"),
        rn.STORAGE_UNIT_1_WORKING_MODE_B: Result("Maximise self consumption", None),
        rn.STORAGE_CURRENT_DAY_CHARGE_CAPACITY: Result(8.5, "kWh"),
    }

    async def _batch_update(
        names: list[rn.RegisterName],
    ) -> dict[rn.RegisterName, Result[Any]]:
        if decode_error_msg is not None and rn.STORAGE_UNIT_1_WORKING_MODE_B in names:
            raise DecodeError(decode_error_msg)
        return {name: values[name] for name in names}

    device = make_sun2000_device()
    device.batch_update = AsyncMock(side_effect=_batch_update)  # type: ignore[method-assign]
    entry = make_config_entry()
    entry.add_to_hass(hass)

    coordinator = HuaweiSolarUpdateCoordinator(
        hass, _LOGGER, config_entry=entry, device=device, name="battery_coord"
    )
    unsubs = [
        coordinator.async_add_listener(lambda: None, {"register_names": [reg]})
        for reg in values
    ]
    try:
        # Poll 1: bisect isolates STORAGE_WORKING_MODE_B and logs once; healthy sensors stay alive
        caplog.set_level(logging.INFO)
        data = await coordinator._async_update_data()
        assert set(data.keys()) == set(values) - {rn.STORAGE_UNIT_1_WORKING_MODE_B}
        assert coordinator.decode_error_registers == {
            rn.STORAGE_UNIT_1_WORKING_MODE_B: decode_error_msg
        }
        assert (
            "failed to decode register(s) storage_unit_1_working_mode_b" in caplog.text
        )

        # Poll 2 (same error): healthy batch (1 call) + isolated single probe (1 call), no log spam
        as_mock(device.batch_update).reset_mock()
        caplog.clear()
        data2 = await coordinator._async_update_data()
        assert set(data2.keys()) == set(values) - {rn.STORAGE_UNIT_1_WORKING_MODE_B}
        assert as_mock(device.batch_update).await_count == 2
        assert caplog.text == ""

        # Poll 3 (different unknown value): updates stored error and logs the new value once
        decode_error_msg = "Failed to decode value of register 37006: 13 is not a valid StorageWorkingModesB"
        caplog.clear()
        await coordinator._async_update_data()
        assert coordinator.decode_error_registers == {
            rn.STORAGE_UNIT_1_WORKING_MODE_B: decode_error_msg
        }
        assert "13 is not a valid StorageWorkingModesB" in caplog.text

        # Poll 4 (device returns valid mode again): recovers automatically and returns all values
        decode_error_msg = None
        caplog.clear()
        data4 = await coordinator._async_update_data()
        assert set(data4.keys()) == set(values)
        assert coordinator.decode_error_registers == {}
        assert "decoded cleanly again" in caplog.text

        # Poll 5: all registers are back in a single combined batch call
        as_mock(device.batch_update).reset_mock()
        data5 = await coordinator._async_update_data()
        assert set(data5.keys()) == set(values)
        assert as_mock(device.batch_update).await_count == 1
    finally:
        for unsub in unsubs:
            unsub()


async def test_update_coordinator_transient_decode_error_does_not_record_gap_split(
    hass: HomeAssistant,
) -> None:
    """A DecodeError that clears mid-bisect must not create a bogus register gap split."""
    first_call = True

    async def _batch_update(
        names: list[rn.RegisterName],
    ) -> dict[rn.RegisterName, Result[Any]]:
        nonlocal first_call
        if first_call:
            first_call = False
            raise DecodeError("transient unknown value")
        return {name: Result(1, None) for name in names}

    device = make_sun2000_device()
    device.batch_update = AsyncMock(side_effect=_batch_update)  # type: ignore[method-assign]
    entry = make_config_entry()
    entry.add_to_hass(hass)

    coordinator = HuaweiSolarUpdateCoordinator(
        hass, _LOGGER, config_entry=entry, device=device, name="test_coord"
    )
    unsub = coordinator.async_add_listener(
        lambda: None,
        {"register_names": [rn.INPUT_POWER, rn.ACTIVE_POWER]},
    )
    try:
        data = await coordinator._async_update_data()
        assert set(data.keys()) == {rn.INPUT_POWER, rn.ACTIVE_POWER}
        assert coordinator.decode_error_registers == {}
        assert coordinator.split_after == []
    finally:
        unsub()


async def test_update_coordinator_decode_error_on_only_register_raises_update_failed(
    hass: HomeAssistant,
) -> None:
    """If the only subscribed register raises DecodeError, surface UpdateFailed."""
    device = make_sun2000_device()
    device.batch_update = AsyncMock(  # type: ignore[method-assign]
        side_effect=DecodeError("bad value")
    )
    entry = make_config_entry()
    entry.add_to_hass(hass)

    coordinator = HuaweiSolarUpdateCoordinator(
        hass, _LOGGER, config_entry=entry, device=device, name="test_coord"
    )
    unsub = coordinator.async_add_listener(
        lambda: None, {"register_names": [rn.STORAGE_UNIT_1_WORKING_MODE_B]}
    )
    try:
        with pytest.raises(UpdateFailed, match="bad value"):
            await coordinator._async_update_data()
        assert coordinator.decode_error_registers == {}
    finally:
        unsub()


async def test_update_coordinator_decode_error_fast_path_skips_bisect(
    hass: HomeAssistant,
) -> None:
    """When DecodeError carries register_name, isolate it directly without bisecting."""
    err_msg = "Failed to decode value of register 37006: 12 is not a valid StorageWorkingModesB"
    values: dict[rn.RegisterName, Result[Any]] = {
        rn.STORAGE_CHARGE_DISCHARGE_POWER: Result(2500, "W"),
        rn.STORAGE_STATE_OF_CAPACITY: Result(65.0, "%"),
        rn.STORAGE_UNIT_1_WORKING_MODE_B: Result("Maximise self consumption", None),
        rn.STORAGE_CURRENT_DAY_CHARGE_CAPACITY: Result(8.5, "kWh"),
        rn.STORAGE_CURRENT_DAY_DISCHARGE_CAPACITY: Result(4.2, "kWh"),
    }

    async def _batch_update(
        names: list[rn.RegisterName],
    ) -> dict[rn.RegisterName, Result[Any]]:
        if rn.STORAGE_UNIT_1_WORKING_MODE_B in names:
            raise DecodeError(
                err_msg,
                register_name=rn.STORAGE_UNIT_1_WORKING_MODE_B,
                register_address=37006,
            )
        return {name: values[name] for name in names}

    device = make_sun2000_device()
    device.batch_update = AsyncMock(side_effect=_batch_update)  # type: ignore[method-assign]
    entry = make_config_entry()
    entry.add_to_hass(hass)

    coordinator = HuaweiSolarUpdateCoordinator(
        hass, _LOGGER, config_entry=entry, device=device, name="battery_coord"
    )
    unsubs = [
        coordinator.async_add_listener(lambda: None, {"register_names": [reg]})
        for reg in values
    ]
    try:
        data = await coordinator._async_update_data()
        assert set(data.keys()) == set(values) - {rn.STORAGE_UNIT_1_WORKING_MODE_B}
        assert coordinator.decode_error_registers == {
            rn.STORAGE_UNIT_1_WORKING_MODE_B: err_msg
        }
        # Only 2 calls: initial 5-register batch + 1 healthy 4-register batch (zero bisection)
        assert as_mock(device.batch_update).await_count == 2
        second_call_names = as_mock(device.batch_update).call_args_list[1].args[0]
        assert rn.STORAGE_UNIT_1_WORKING_MODE_B not in second_call_names
        assert len(second_call_names) == 4
    finally:
        for unsub in unsubs:
            unsub()
