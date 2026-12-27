"""Tests for the Huawei Solar config flow."""

from __future__ import annotations

import asyncio
from collections.abc import Generator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.const import (
    CONF_HOST,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_TYPE,
    CONF_USERNAME,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
from huawei_solar import (
    ConnectionException,
    ConnectionInterruptedException,
    InvalidCredentials,
    ReadException,
)
from huawei_solar.device_discovery import DeviceInfo as HuaweiDeviceInfo
from huawei_solar.exceptions import DeviceDetectionError

from custom_components.huawei_solar.config_flow import (
    DeviceException,
    UnitIdsParseException,
    _auto_slave_discovery,
    _scan_slave_discovery,
    parse_unit_ids,
    validate_network_setup,
    validate_network_setup_login,
    validate_serial_setup,
)
from custom_components.huawei_solar.const import (
    CONF_BAUDRATE,
    CONF_ENABLE_PARAMETER_CONFIGURATION,
    CONF_SLAVE_IDS,
    DEFAULT_BAUDRATE,
    DOMAIN,
)

from .conftest import (
    as_mock,
    make_config_entry,
    make_mock_client,
    make_sun2000_device,
)


@pytest.fixture(autouse=True)
def mock_setup_entry() -> Generator[AsyncMock]:
    """Prevent full integration setup during config flow tests."""
    with (
        patch(
            "custom_components.huawei_solar.async_setup_entry",
            return_value=True,
        ) as mock_setup,
        patch(
            "custom_components.huawei_solar.async_unload_entry",
            return_value=True,
        ),
    ):
        yield mock_setup


def _async_return(value: Any) -> AsyncMock:
    """Return an AsyncMock that yields once before returning, like real I/O."""

    async def _side_effect(*_args: Any, **_kwargs: Any) -> Any:
        await asyncio.sleep(0)
        return value

    return AsyncMock(side_effect=_side_effect)


def _async_raise(exc: Exception) -> AsyncMock:
    """Return an AsyncMock that yields once before raising, like real I/O."""

    async def _side_effect(*_args: Any, **_kwargs: Any) -> Any:
        await asyncio.sleep(0)
        raise exc

    return AsyncMock(side_effect=_side_effect)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0", [0]),
        ("1", [1]),
        ("0,1,247", [0, 1, 247]),
        (" 1 , 2 , 100 ", [1, 2, 100]),
    ],
)
def test_parse_unit_ids_valid(raw: str, expected: list[int]) -> None:
    """Test valid slave ID strings parse cleanly."""
    assert parse_unit_ids(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "abc",
        "1,a",
        "-1",
        "248",
        "1,1",
        "1,2,1",
    ],
)
def test_parse_unit_ids_invalid(raw: str) -> None:
    """Test invalid slave ID strings raise UnitIdsParseException."""
    with pytest.raises(UnitIdsParseException):
        parse_unit_ids(raw)


async def test_auto_slave_discovery_finds_primary_and_sub_devices() -> None:
    """Test _auto_slave_discovery skips non-responding IDs and filters None device_id."""
    client = make_mock_client(0)
    progress_updates: list[tuple[float, int]] = []

    async def _get_infos(unit_client: MagicMock) -> list[HuaweiDeviceInfo]:
        if unit_client.unit_id == 1:
            return [
                HuaweiDeviceInfo(
                    model="SUN2000-10KTL-M1",
                    software_version="V100",
                    interface_protocol_version="3.0",
                    esn="SN1",
                    device_id=1,
                    feature_version=None,
                    unknown_field=None,
                    product_type="Inverter",
                    parent_device_id=None,
                ),
                HuaweiDeviceInfo(
                    model="SUN2000-5KTL-M1",
                    software_version="V100",
                    interface_protocol_version="3.0",
                    esn="SN2",
                    device_id=2,
                    feature_version=None,
                    unknown_field=None,
                    product_type="Inverter",
                    parent_device_id=1,
                ),
                HuaweiDeviceInfo(
                    model="Unknown",
                    software_version=None,
                    interface_protocol_version=None,
                    esn=None,
                    device_id=None,
                    feature_version=None,
                    unknown_field=None,
                    product_type=None,
                    parent_device_id=None,
                ),
            ]
        raise TimeoutError("no response")

    with patch(
        "custom_components.huawei_solar.config_flow.get_device_infos",
        side_effect=_get_infos,
    ):
        result = await _auto_slave_discovery(
            client, on_progress=lambda p, uid: progress_updates.append((p, uid))
        )

    assert result == (1, [2])
    assert progress_updates[-1] == (1.0, 1)


async def test_scan_slave_discovery_finds_all_or_raises() -> None:
    """Test _scan_slave_discovery collects all responding unit IDs and raises when none found."""
    client = make_mock_client(0)

    async def _detect(unit_client: MagicMock) -> tuple[type, str]:
        if unit_client.unit_id in (1, 3):
            return (object, f"Model-{unit_client.unit_id}")
        raise DeviceDetectionError("not found")

    with patch(
        "custom_components.huawei_solar.config_flow.detect_device_type",
        side_effect=_detect,
    ):
        result = await _scan_slave_discovery(client)
    assert result == (1, [3])

    with (
        patch(
            "custom_components.huawei_solar.config_flow.detect_device_type",
            side_effect=DeviceDetectionError("none"),
        ),
        pytest.raises(DeviceException),
    ):
        await _scan_slave_discovery(client)


async def test_validate_helpers() -> None:
    """Test validate_network_setup, validate_serial_setup, and validate_network_setup_login."""
    primary = make_sun2000_device(unit_id=1, has_write_permission=True)
    sub = make_sun2000_device(
        unit_id=2, serial_number="HV2210000002", primary_device=primary
    )

    with (
        patch(
            "custom_components.huawei_solar.config_flow.create_scan_tcp_client",
            return_value=primary.client,
        ),
        patch(
            "custom_components.huawei_solar.config_flow.create_device_instance",
            new=AsyncMock(return_value=primary),
        ),
        patch(
            "custom_components.huawei_solar.config_flow.create_sub_device_instance",
            new=AsyncMock(return_value=sub),
        ),
    ):
        info = await validate_network_setup(
            host="192.168.1.10",
            port=502,
            unit_ids=[1, 2],
            elevated_permissions=True,
        )
    assert info == {
        "model_name": primary.model_name,
        "serial_number": primary.serial_number,
        "has_write_permission": True,
    }
    as_mock(primary.client.disconnect).assert_awaited()

    # Wrong primary slave ID wraps disconnect/timeout as DeviceException
    with (
        patch(
            "custom_components.huawei_solar.config_flow.create_scan_tcp_client",
            return_value=primary.client,
        ),
        patch(
            "custom_components.huawei_solar.config_flow.create_device_instance",
            new=AsyncMock(side_effect=TimeoutError("wrong slave")),
        ),
        pytest.raises(DeviceException) as exc_info,
    ):
        await validate_network_setup(
            host="192.168.1.10",
            port=502,
            unit_ids=[5],
            elevated_permissions=False,
        )
    assert exc_info.value.unit_id == 5

    # Serial validation
    with (
        patch(
            "custom_components.huawei_solar.config_flow.create_rtu_client",
            return_value=primary.client,
        ),
        patch(
            "custom_components.huawei_solar.config_flow.create_device_instance",
            new=AsyncMock(return_value=primary),
        ),
    ):
        serial_info = await validate_serial_setup("/dev/ttyUSB0", [1], 9600)
    assert serial_info == {
        "model_name": primary.model_name,
        "serial_number": primary.serial_number,
    }

    # Login helper: success and InvalidCredentials
    with (
        patch(
            "custom_components.huawei_solar.config_flow.create_tcp_client",
            return_value=primary.client,
        ),
        patch(
            "custom_components.huawei_solar.config_flow.create_device_instance",
            new=AsyncMock(return_value=primary),
        ),
    ):
        assert (
            await validate_network_setup_login(
                host="192.168.1.10",
                port=502,
                unit_id=1,
                username="installer",
                password="secret",
            )
            is True
        )

    primary.__dict__["login"] = AsyncMock(side_effect=InvalidCredentials("bad"))
    with (
        patch(
            "custom_components.huawei_solar.config_flow.create_tcp_client",
            return_value=primary.client,
        ),
        patch(
            "custom_components.huawei_solar.config_flow.create_device_instance",
            new=AsyncMock(return_value=primary),
        ),
    ):
        assert (
            await validate_network_setup_login(
                host="192.168.1.10",
                port=502,
                unit_id=1,
                username="installer",
                password="wrong",
            )
            is False
        )


async def test_user_network_manual_flow_success(hass: HomeAssistant) -> None:
    """Test manual network config flow from start to entry creation."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TYPE: "network"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "setup_network"

    # Invalid slave IDs first
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_HOST: "192.168.1.100",
            CONF_PORT: 502,
            CONF_SLAVE_IDS: "invalid",
            CONF_ENABLE_PARAMETER_CONFIGURATION: False,
        },
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_slave_ids"}

    with patch(
        "custom_components.huawei_solar.config_flow.validate_network_setup",
        new=_async_return(
            {
                "model_name": "SUN2000-10KTL-M1",
                "serial_number": "HV2210000001",
                "has_write_permission": False,
            }
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_HOST: "192.168.1.100",
                CONF_PORT: 502,
                CONF_SLAVE_IDS: "1",
                CONF_ENABLE_PARAMETER_CONFIGURATION: False,
            },
        )
        assert result["type"] is FlowResultType.SHOW_PROGRESS
        await hass.async_block_till_done(wait_background_tasks=True)
        result = await hass.config_entries.flow.async_configure(result["flow_id"])

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm_setup"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "SUN2000-10KTL-M1"
    assert result["data"] == {
        CONF_HOST: "192.168.1.100",
        CONF_PORT: 502,
        CONF_BAUDRATE: DEFAULT_BAUDRATE,
        CONF_SLAVE_IDS: [1],
        CONF_ENABLE_PARAMETER_CONFIGURATION: False,
        CONF_USERNAME: None,
        CONF_PASSWORD: None,
    }


async def test_user_network_elevated_login_flow(hass: HomeAssistant) -> None:
    """Test network flow with elevated permissions requiring login and handling bad auth."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TYPE: "network"}
    )

    with patch(
        "custom_components.huawei_solar.config_flow.validate_network_setup",
        new=_async_return(
            {
                "model_name": "SUN2000-10KTL-M1",
                "serial_number": "HV2210000001",
                "has_write_permission": False,
            }
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_HOST: "192.168.1.100",
                CONF_PORT: 6607,
                CONF_SLAVE_IDS: "0",
                CONF_ENABLE_PARAMETER_CONFIGURATION: True,
            },
        )
        assert result["type"] is FlowResultType.SHOW_PROGRESS
        await hass.async_block_till_done(wait_background_tasks=True)
        result = await hass.config_entries.flow.async_configure(result["flow_id"])

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "network_login"

    # Bad password
    with patch(
        "custom_components.huawei_solar.config_flow.validate_network_setup_login",
        new=AsyncMock(return_value=False),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_USERNAME: "installer", CONF_PASSWORD: "wrong"},
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}

    # Login connection/read errors
    for exc, expected_error in (
        (ConnectionException("fail"), "cannot_connect"),
        (DeviceException("slave"), "slave_cannot_connect"),
        (ReadException("read"), "read_error"),
        (RuntimeError("boom"), "unknown"),
    ):
        with patch(
            "custom_components.huawei_solar.config_flow.validate_network_setup_login",
            new=AsyncMock(side_effect=exc),
        ):
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"],
                {CONF_USERNAME: "installer", CONF_PASSWORD: "wrong"},
            )
        assert result["errors"] == {"base": expected_error}

    # Valid credentials
    with patch(
        "custom_components.huawei_solar.config_flow.validate_network_setup_login",
        new=AsyncMock(return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_USERNAME: "installer", CONF_PASSWORD: "correct"},
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_ENABLE_PARAMETER_CONFIGURATION] is True
    assert result["data"][CONF_USERNAME] == "installer"
    assert result["data"][CONF_PASSWORD] == "correct"


@pytest.mark.parametrize(
    ("exc", "expected_step"),
    [
        (ConnectionException("unreachable"), "cannot_connect"),
        (ConnectionInterruptedException("busy"), "connection_interrupted"),
        (DeviceException("wrong slave", unit_id=3), "no_device_found"),
    ],
)
async def test_user_network_manual_connect_error_and_retry(
    hass: HomeAssistant, exc: Exception, expected_step: str
) -> None:
    """Test network manual_connect routes errors to retry screens and back to setup_network."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TYPE: "network"}
    )

    with patch(
        "custom_components.huawei_solar.config_flow.validate_network_setup",
        new=_async_raise(exc),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_HOST: "192.168.1.100",
                CONF_PORT: 502,
                CONF_SLAVE_IDS: "3",
                CONF_ENABLE_PARAMETER_CONFIGURATION: False,
            },
        )
        assert result["type"] is FlowResultType.SHOW_PROGRESS
        await hass.async_block_till_done(wait_background_tasks=True)
        result = await hass.config_entries.flow.async_configure(result["flow_id"])

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == expected_step

    # Submitting error form returns to setup_network
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "setup_network"


async def test_user_network_auto_discovery_and_scan_fallback(
    hass: HomeAssistant,
) -> None:
    """Test AUTO network discovery falling back to scan_discovery and finishing setup."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TYPE: "network"}
    )

    with (
        patch(
            "custom_components.huawei_solar.config_flow._tcp_auto_slave_discovery",
            new=_async_return(None),
        ),
        patch(
            "custom_components.huawei_solar.config_flow._tcp_scan_slave_discovery",
            new=_async_return((1, [2])),
        ),
        patch(
            "custom_components.huawei_solar.config_flow._connect_to_discovered_devices",
            new=_async_return(
                {
                    "model_name": "SUN2000-10KTL-M1",
                    "serial_number": "HV2210000001",
                    "has_write_permission": True,
                    "slave_ids": [1, 2],
                }
            ),
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_HOST: "192.168.1.100",
                CONF_PORT: 502,
                CONF_SLAVE_IDS: "AUTO",
                CONF_ENABLE_PARAMETER_CONFIGURATION: True,
            },
        )
        # Advance through auto_discovery -> scan_discovery -> finish_network_setup -> confirm_setup
        for _ in range(3):
            await hass.async_block_till_done(wait_background_tasks=True)
            result = await hass.config_entries.flow.async_configure(result["flow_id"])

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm_setup"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_SLAVE_IDS] == [1, 2]


async def test_user_serial_manual_and_error_flow(hass: HomeAssistant) -> None:
    """Test serial config flow error handling and successful manual setup."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TYPE: "serial"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "setup_serial"

    # Invalid slave IDs
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_PORT: "/dev/ttyUSB0", CONF_BAUDRATE: "9600", CONF_SLAVE_IDS: "999"},
    )
    assert result["errors"] == {"base": "invalid_slave_ids"}

    # Error mappings
    for exc, expected_error in (
        (ConnectionInterruptedException("busy"), "connection_interrupted"),
        (ConnectionException("fail"), "cannot_connect"),
        (DeviceException("bad slave"), "slave_cannot_connect"),
        (ReadException("read err"), "read_error"),
        (RuntimeError("boom"), "unknown"),
    ):
        with patch(
            "custom_components.huawei_solar.config_flow.validate_serial_setup",
            new=AsyncMock(side_effect=exc),
        ):
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"],
                {CONF_PORT: "/dev/ttyUSB0", CONF_BAUDRATE: "9600", CONF_SLAVE_IDS: "1"},
            )
        assert result["errors"] == {"base": expected_error}

    # Success
    with patch(
        "custom_components.huawei_solar.config_flow.validate_serial_setup",
        new=AsyncMock(
            return_value={
                "model_name": "SUN2000-5KTL-L1",
                "serial_number": "HV2210000099",
            }
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_PORT: "/dev/ttyUSB0", CONF_BAUDRATE: "19200", CONF_SLAVE_IDS: "1,2"},
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {
        CONF_HOST: None,
        CONF_PORT: "/dev/ttyUSB0",
        CONF_BAUDRATE: 19200,
        CONF_SLAVE_IDS: [1, 2],
        CONF_ENABLE_PARAMETER_CONFIGURATION: True,
        CONF_USERNAME: None,
        CONF_PASSWORD: None,
    }


async def test_user_serial_auto_discovery_flow(hass: HomeAssistant) -> None:
    """Test serial AUTO discovery flow."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TYPE: "serial"}
    )

    with (
        patch(
            "custom_components.huawei_solar.config_flow._rtu_auto_slave_discovery",
            new=_async_return((1, [])),
        ),
        patch(
            "custom_components.huawei_solar.config_flow.validate_serial_setup",
            new=_async_return(
                {
                    "model_name": "SUN2000-5KTL-L1",
                    "serial_number": "HV2210000098",
                }
            ),
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_PORT: "/dev/ttyUSB0", CONF_BAUDRATE: "9600", CONF_SLAVE_IDS: "AUTO"},
        )
        for _ in range(2):
            await hass.async_block_till_done(wait_background_tasks=True)
            result = await hass.config_entries.flow.async_configure(result["flow_id"])

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm_setup"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_SLAVE_IDS] == [1]


async def test_dhcp_discovery_flow_success_and_aborts(hass: HomeAssistant) -> None:
    """Test DHCP discovery pre-fills network setup and aborts on duplicates or unreachable hosts."""
    discovery_info = DhcpServiceInfo(
        ip="192.168.1.200",
        hostname="sdongle-1234",
        macaddress="aabbccddeeff",
    )

    # Unreachable port -> abort cannot_connect
    with patch(
        "custom_components.huawei_solar.config_flow._async_probe_modbus_port",
        new=AsyncMock(return_value=None),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_DHCP},
            data=discovery_info,
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "cannot_connect"

    # Port open but ESN probe fails -> abort cannot_connect
    with (
        patch(
            "custom_components.huawei_solar.config_flow._async_probe_modbus_port",
            new=AsyncMock(return_value=502),
        ),
        patch(
            "custom_components.huawei_solar.config_flow._async_probe_dhcp_device",
            new=AsyncMock(return_value=(None, None, None)),
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_DHCP},
            data=discovery_info,
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "cannot_connect"

    # Happy path -> shows setup_network pre-filled
    with (
        patch(
            "custom_components.huawei_solar.config_flow._async_probe_modbus_port",
            new=AsyncMock(return_value=502),
        ),
        patch(
            "custom_components.huawei_solar.config_flow._async_probe_dhcp_device",
            new=AsyncMock(return_value=("HV2210000055", "SDongleA-05", [100, 1])),
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_DHCP},
            data=discovery_info,
        )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "setup_network"
    hass.config_entries.flow.async_abort(result["flow_id"])

    # Existing entry with same unique_id -> aborts and updates host IP
    existing = make_config_entry(
        host="192.168.1.50",
        unique_id="HV2210000055",
    )
    existing.add_to_hass(hass)
    with (
        patch(
            "custom_components.huawei_solar.config_flow._async_probe_modbus_port",
            new=AsyncMock(return_value=502),
        ),
        patch(
            "custom_components.huawei_solar.config_flow._async_probe_dhcp_device",
            new=AsyncMock(return_value=("HV2210000055", "SDongleA-05", [100, 1])),
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_DHCP},
            data=discovery_info,
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert existing.data[CONF_HOST] == "192.168.1.200"

    # Existing entry with matching hostname -> aborts before probing
    by_hostname = make_config_entry(
        entry_id="hostname_entry",
        host="SDONGLE-1234",
        unique_id="OTHER_SN",
    )
    by_hostname.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_DHCP},
        data=DhcpServiceInfo(
            ip="192.168.1.201",
            hostname="sdongle-1234",
            macaddress="aabbccddee01",
        ),
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_reconfigure_flow_success_and_mismatch(hass: HomeAssistant) -> None:
    """Test reconfigure updates entry data and aborts on unique_id mismatch."""
    entry = make_config_entry(
        host="192.168.1.10",
        port=502,
        slave_ids=[1],
        unique_id="HV2210000001",
    )
    entry.add_to_hass(hass)

    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TYPE: "network"}
    )
    assert result["step_id"] == "setup_network"

    with patch(
        "custom_components.huawei_solar.config_flow.validate_network_setup",
        new=_async_return(
            {
                "model_name": "SUN2000-10KTL-M1",
                "serial_number": "HV2210000001",
                "has_write_permission": False,
            }
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_HOST: "192.168.1.99",
                CONF_PORT: 6607,
                CONF_SLAVE_IDS: "0",
                CONF_ENABLE_PARAMETER_CONFIGURATION: False,
            },
        )
        assert result["type"] is FlowResultType.SHOW_PROGRESS
        await hass.async_block_till_done(wait_background_tasks=True)
        result = await hass.config_entries.flow.async_configure(result["flow_id"])

    assert result["step_id"] == "confirm_setup"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_HOST] == "192.168.1.99"
    assert entry.data[CONF_PORT] == 6607
    assert entry.data[CONF_SLAVE_IDS] == [0]

    # Unique ID mismatch aborts
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TYPE: "network"}
    )
    with patch(
        "custom_components.huawei_solar.config_flow.validate_network_setup",
        new=_async_return(
            {
                "model_name": "SUN2000-10KTL-M1",
                "serial_number": "DIFFERENT_SN",
                "has_write_permission": False,
            }
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_HOST: "192.168.1.77",
                CONF_PORT: 502,
                CONF_SLAVE_IDS: "1",
                CONF_ENABLE_PARAMETER_CONFIGURATION: False,
            },
        )
        assert result["type"] is FlowResultType.SHOW_PROGRESS
        await hass.async_block_till_done(wait_background_tasks=True)
        result = await hass.config_entries.flow.async_configure(result["flow_id"])
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "unique_id_mismatch"


async def test_reauth_flow_updates_credentials(hass: HomeAssistant) -> None:
    """Test reauth flow updates stored username and password."""
    entry = make_config_entry(
        host="192.168.1.10",
        port=502,
        slave_ids=[1],
        enable_parameter_configuration=True,
        username="installer",
        password="old-password",
    )
    entry.add_to_hass(hass)

    result = await entry.start_reauth_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "network_login"

    with patch(
        "custom_components.huawei_solar.config_flow.validate_network_setup_login",
        new=AsyncMock(return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_USERNAME: "installer", CONF_PASSWORD: "new-password"},
        )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_PASSWORD] == "new-password"


async def test_progress_step_handles_immediately_completing_task(
    hass: HomeAssistant,
) -> None:
    """Test progress steps don't forward previous user_input when tasks finish without yielding."""
    # Case 1: immediately returning AsyncMock requiring login (would raise KeyError if eager)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TYPE: "network"}
    )
    with patch(
        "custom_components.huawei_solar.config_flow.validate_network_setup",
        new=AsyncMock(
            return_value={
                "model_name": "SUN2000-10KTL-M1",
                "serial_number": "HV2210000001",
                "has_write_permission": False,
            }
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_HOST: "192.168.1.100",
                CONF_PORT: 502,
                CONF_SLAVE_IDS: "1",
                CONF_ENABLE_PARAMETER_CONFIGURATION: True,
            },
        )
        assert result["type"] is FlowResultType.SHOW_PROGRESS
        await hass.async_block_till_done(wait_background_tasks=True)
        result = await hass.config_entries.flow.async_configure(result["flow_id"])
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "network_login"
    hass.config_entries.flow.async_abort(result["flow_id"])

    # Case 2: immediately raising AsyncMock (would skip error screen if eager)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TYPE: "network"}
    )
    with patch(
        "custom_components.huawei_solar.config_flow.validate_network_setup",
        new=AsyncMock(side_effect=ConnectionException("immediate failure")),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_HOST: "192.168.1.100",
                CONF_PORT: 502,
                CONF_SLAVE_IDS: "1",
                CONF_ENABLE_PARAMETER_CONFIGURATION: False,
            },
        )
        assert result["type"] is FlowResultType.SHOW_PROGRESS
        await hass.async_block_till_done(wait_background_tasks=True)
        result = await hass.config_entries.flow.async_configure(result["flow_id"])
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "cannot_connect"


async def test_reconfigure_round_trip_tcp_to_serial_and_back(
    hass: HomeAssistant,
) -> None:
    """Verify reconfiguring TCP -> Serial -> TCP clears stale connection fields (#1422)."""
    entry = make_config_entry(
        host="192.168.1.10",
        port=502,
        slave_ids=[1],
        unique_id="HV2210000001",
        enable_parameter_configuration=True,
        username="installer",
        password="secret",
    )
    entry.add_to_hass(hass)

    # TCP -> Serial
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TYPE: "serial"}
    )
    assert result["step_id"] == "setup_serial"
    with patch(
        "custom_components.huawei_solar.config_flow.validate_serial_setup",
        new=AsyncMock(
            return_value={
                "model_name": "SUN2000-10KTL-M1",
                "serial_number": "HV2210000001",
            }
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_PORT: "/dev/ttyUSB0", CONF_BAUDRATE: "19200", CONF_SLAVE_IDS: "1"},
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_HOST] is None
    assert entry.data[CONF_PORT] == "/dev/ttyUSB0"
    assert entry.data[CONF_BAUDRATE] == 19200
    assert entry.data[CONF_USERNAME] is None
    assert entry.data[CONF_PASSWORD] is None
    assert entry.data[CONF_ENABLE_PARAMETER_CONFIGURATION] is True

    # Serial -> TCP
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TYPE: "network"}
    )
    assert result["step_id"] == "setup_network"
    with patch(
        "custom_components.huawei_solar.config_flow.validate_network_setup",
        new=AsyncMock(
            return_value={
                "model_name": "SUN2000-10KTL-M1",
                "serial_number": "HV2210000001",
                "has_write_permission": True,
            }
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_HOST: "192.168.1.25",
                CONF_PORT: 6607,
                CONF_SLAVE_IDS: "0",
                CONF_ENABLE_PARAMETER_CONFIGURATION: False,
            },
        )
        await hass.async_block_till_done(wait_background_tasks=True)
        result = await hass.config_entries.flow.async_configure(result["flow_id"])
    assert result["step_id"] == "confirm_setup"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_HOST] == "192.168.1.25"
    assert entry.data[CONF_PORT] == 6607
    assert entry.data[CONF_SLAVE_IDS] == [0]
    assert entry.data[CONF_ENABLE_PARAMETER_CONFIGURATION] is False


async def test_reconfigure_escalate_permissions_stores_credentials(
    hass: HomeAssistant,
) -> None:
    """Verify reconfiguring to enable elevated permissions runs login and persists credentials (#1286)."""
    entry = make_config_entry(
        host="192.168.1.10",
        port=502,
        slave_ids=[1],
        unique_id="HV2210000001",
        enable_parameter_configuration=False,
        username=None,
        password=None,
    )
    entry.add_to_hass(hass)

    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TYPE: "network"}
    )
    with patch(
        "custom_components.huawei_solar.config_flow.validate_network_setup",
        new=_async_return(
            {
                "model_name": "SUN2000-10KTL-M1",
                "serial_number": "HV2210000001",
                "has_write_permission": False,
            }
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_HOST: "192.168.1.10",
                CONF_PORT: 502,
                CONF_SLAVE_IDS: "1",
                CONF_ENABLE_PARAMETER_CONFIGURATION: True,
            },
        )
        assert result["type"] is FlowResultType.SHOW_PROGRESS
        await hass.async_block_till_done(wait_background_tasks=True)
        result = await hass.config_entries.flow.async_configure(result["flow_id"])

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "network_login"

    with patch(
        "custom_components.huawei_solar.config_flow.validate_network_setup_login",
        new=AsyncMock(return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_USERNAME: "installer", CONF_PASSWORD: "elevated-password"},
        )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_ENABLE_PARAMETER_CONFIGURATION] is True
    assert entry.data[CONF_USERNAME] == "installer"
    assert entry.data[CONF_PASSWORD] == "elevated-password"


async def test_auto_slave_discovery_handles_nonzero_first_unit_id() -> None:
    """Verify auto-discovery finds a device whose first unit_id is 2 rather than 0 (#1305)."""
    client = make_mock_client(0)

    async def _get_infos(unit_client: MagicMock) -> list[HuaweiDeviceInfo]:
        if unit_client.unit_id == 2:
            return [
                HuaweiDeviceInfo(
                    model="SUN2000-10KTL-M1",
                    software_version="V100",
                    interface_protocol_version="3.0",
                    esn="SN2",
                    device_id=2,
                    feature_version=None,
                    unknown_field=None,
                    product_type="Inverter",
                    parent_device_id=None,
                ),
            ]
        raise TimeoutError("no response")

    with patch(
        "custom_components.huawei_solar.config_flow.get_device_infos",
        side_effect=_get_infos,
    ):
        result = await _auto_slave_discovery(client)

    assert result == (2, [])
