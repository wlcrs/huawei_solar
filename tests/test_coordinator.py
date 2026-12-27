"""Tests for Huawei Solar DataUpdateCoordinators."""

from __future__ import annotations

import logging
from datetime import timedelta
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
