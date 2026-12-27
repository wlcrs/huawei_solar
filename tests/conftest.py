"""Shared fixtures and mock device factories for Huawei Solar tests."""

from __future__ import annotations

from collections.abc import Generator, Iterable, Mapping
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.const import (
    CONF_HOST,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_USERNAME,
)
from homeassistant.core import HomeAssistant
from huawei_solar import (
    EMMADevice,
    HuaweiSolarDevice,
    MeterDevice,
    RegisterName,
    Result,
    SChargerDevice,
    SDongleDevice,
    SmartAcGunDevice,
    SmartGuardDevice,
    SmartLoadDevice,
    SmartLoggerDevice,
    SUN2000Device,
    register_values as rv,
)
from huawei_solar.files import (
    OptimizerOnlineStatus,
    OptimizerRealTimeData,
    OptimizerRunningStatus,
    OptimizerSystemInformation,
)
from pytest_homeassistant.common import MockConfigEntry

from custom_components.huawei_solar.const import (
    CONF_BAUDRATE,
    CONF_ENABLE_PARAMETER_CONFIGURATION,
    CONF_SLAVE_IDS,
    DEFAULT_BAUDRATE,
    DEFAULT_PASSWORD,
    DEFAULT_PORT,
    DEFAULT_USERNAME,
    DOMAIN,
)


def make_mock_client(unit_id: int = 1) -> MagicMock:
    """Create a mock AsyncHuaweiSolarClient."""
    client = MagicMock()
    client.unit_id = unit_id
    client.connect = AsyncMock()
    client.disconnect = AsyncMock()
    client.for_unit_id = MagicMock(side_effect=lambda uid: make_mock_client(uid))
    return client


def as_mock(obj: Any) -> AsyncMock:
    """Return a mocked device method typed as AsyncMock for assertions."""
    assert isinstance(obj, AsyncMock)
    return obj


def _attach_device_mocks(
    device: HuaweiSolarDevice,
    *,
    registers: dict[RegisterName, Result[Any]] | None = None,
    has_write_permission: bool = True,
) -> dict[RegisterName, Result[Any]]:
    """Attach standard AsyncMock I/O methods to a real device instance."""
    reg_store: dict[RegisterName, Result[Any]] = dict(registers or {})

    async def _batch_update(
        register_names: Iterable[RegisterName],
    ) -> dict[RegisterName, Result[Any]]:
        return {name: reg_store[name] for name in register_names if name in reg_store}

    async def _get(register_name: RegisterName) -> Result[Any]:
        if register_name in reg_store:
            return reg_store[register_name]
        return Result(None, None)

    async def _set(register_name: RegisterName, value: Any) -> bool:
        reg_store[register_name] = Result(value, None)
        return True

    device.__dict__.update(
        {
            "batch_update": AsyncMock(side_effect=_batch_update),
            "get": AsyncMock(side_effect=_get),
            "set": AsyncMock(side_effect=_set),
            "stop": AsyncMock(),
            "get_active_alarms": AsyncMock(return_value=[]),
            "get_history_alarms": AsyncMock(return_value=[]),
            "get_performance_data": AsyncMock(return_value=[]),
        }
    )

    if hasattr(device, "login"):
        device.__dict__["login"] = AsyncMock(return_value=True)
    if hasattr(device, "has_write_permission"):
        device.__dict__["has_write_permission"] = AsyncMock(
            return_value=has_write_permission
        )

    return reg_store


def make_sun2000_device(
    *,
    unit_id: int = 1,
    serial_number: str = "HV2210000001",
    model_name: str = "SUN2000-10KTL-M1",
    firmware_version: str = "V100R001C00SPC159",
    software_version: str = "V100R001C00SPC159",
    pv_string_count: int = 2,
    has_optimizers: bool = False,
    battery_1_type: rv.StorageProductModel = rv.StorageProductModel.NONE,
    battery_2_type: rv.StorageProductModel = rv.StorageProductModel.NONE,
    power_meter_type: rv.MeterType | None = None,
    power_meter_online: bool = True,
    primary_device: HuaweiSolarDevice | None = None,
    registers: dict[RegisterName, Result[Any]] | None = None,
    has_write_permission: bool = True,
    supports_capacity_control: bool = False,
    supports_ess_low_power: bool = False,
    supports_charge_from_grid_power: bool = False,
    supports_discharge_power_adjustment: bool = False,
    supports_dongle_charge_power_limit: bool = False,
    supports_recharge: bool = False,
    supports_third_party_control: bool = False,
    supports_tou_discharge_to_grid_and_load: bool = False,
    supports_active_power_fail_safe: bool = False,
    supports_active_power_limitation_mode: bool = False,
    supports_off_grid_mode: bool = False,
    supports_off_grid_switch: bool = False,
    supports_backup_voltage: bool = False,
    supports_afci: bool = False,
    supports_insulation_threshold: bool = False,
    parameters_held_by_energy_manager: rv.ParameterLockFlags | None = None,
    optimizer_system_infos: dict[int, OptimizerSystemInformation] | None = None,
    optimizer_history_data: dict[int, OptimizerRealTimeData] | None = None,
) -> SUN2000Device:
    """Create a SUN2000Device with mocked Modbus I/O."""
    device = SUN2000Device(
        make_mock_client(unit_id),
        model_name,
        primary_device=primary_device,
    )
    device.serial_number = serial_number
    device.product_number = "01074311"
    device.firmware_version = firmware_version
    device.software_version = software_version
    device.pv_string_count = pv_string_count
    device.has_optimizers = has_optimizers
    device.battery_1_type = battery_1_type
    device.battery_2_type = battery_2_type
    device.power_meter_type = power_meter_type
    device.power_meter_online = power_meter_online

    # Populate cached_property feature flags directly in __dict__
    device.__dict__.update(
        {
            "supports_capacity_control": supports_capacity_control,
            "supports_ess_low_power": supports_ess_low_power,
            "supports_charge_from_grid_power": supports_charge_from_grid_power,
            "supports_discharge_power_adjustment": supports_discharge_power_adjustment,
            "supports_dongle_charge_power_limit": supports_dongle_charge_power_limit,
            "supports_recharge": supports_recharge,
            "supports_third_party_control": supports_third_party_control,
            "supports_tou_discharge_to_grid_and_load": supports_tou_discharge_to_grid_and_load,
            "supports_active_power_fail_safe": supports_active_power_fail_safe,
            "supports_active_power_limitation_mode": supports_active_power_limitation_mode,
            "supports_off_grid_mode": supports_off_grid_mode,
            "supports_off_grid_switch": supports_off_grid_switch,
            "supports_backup_voltage": supports_backup_voltage,
            "supports_afci": supports_afci,
            "supports_insulation_threshold": supports_insulation_threshold,
            "parameters_held_by_energy_manager": (
                parameters_held_by_energy_manager
                if parameters_held_by_energy_manager is not None
                else rv.ParameterLockFlags(0)
            ),
        }
    )

    _attach_device_mocks(
        device,
        registers=registers,
        has_write_permission=has_write_permission,
    )
    device.__dict__["get_optimizer_system_information_data"] = AsyncMock(
        return_value=optimizer_system_infos
        if optimizer_system_infos is not None
        else {}
    )
    device.__dict__["get_latest_optimizer_history_data"] = AsyncMock(
        return_value=optimizer_history_data
        if optimizer_history_data is not None
        else {}
    )
    return device


def make_default_optimizer_data() -> tuple[
    dict[int, OptimizerSystemInformation],
    dict[int, OptimizerRealTimeData],
]:
    """Build sample optimizer system info and real-time history data."""
    sys_info = {
        1: OptimizerSystemInformation(
            optimizer_address=1,
            online_status=OptimizerOnlineStatus.ONLINE,
            string_number=1,
            position_in_current_string=1,
            sn="OPT00000001",
            software_version="V100R002C10SPC019",
            alias="Opt-1",
            model="SUN2000-450W-P",
            machine_id=1,
            one_to_more=False,
            rated_power=450,
            cpu_type=0,
        ),
    }
    rt_data = {
        1: OptimizerRealTimeData(
            optimizer_address=1,
            output_power=320.5,
            voltage_to_ground=180.0,
            alarm=[],
            output_voltage=40.0,
            output_current=8.01,
            input_voltage=38.5,
            input_current=8.32,
            temperature=42.5,
            running_status=OptimizerRunningStatus.RUNNING,
            accumulated_energy_yield=123.4,
        ),
    }
    return sys_info, rt_data


def make_emma_device(
    *,
    unit_id: int = 0,
    serial_number: str = "EMMA00000001",
    model_name: str = "EMMA-A02",
    software_version: str = "V100R024C00SPC100",
    battery_type: rv.StorageProductModel = rv.StorageProductModel.HUAWEI_LUNA2000,
    has_battery: bool = True,
    supports_system_state: bool = True,
    supports_active_alarm_counts: bool = True,
    supports_power_limited_grid_connection: bool = True,
    supports_di_scheduling: bool = False,
    supports_capacity_control: bool = True,
    supports_backup_settings: bool = False,
    supports_power_supply_configuration: bool = False,
    supports_time_settings: bool = False,
    supports_estimated_backup_time: bool = False,
    registers: dict[RegisterName, Result[Any]] | None = None,
    has_write_permission: bool = True,
) -> EMMADevice:
    """Create an EMMADevice with mocked Modbus I/O."""
    device = EMMADevice(make_mock_client(unit_id), model_name)
    device.serial_number = serial_number
    device.software_version = software_version
    device.battery_type = battery_type
    device.has_battery = has_battery
    device.supports_system_state = supports_system_state
    device.supports_active_alarm_counts = supports_active_alarm_counts
    device.__dict__.update(
        {
            "supports_power_limited_grid_connection": supports_power_limited_grid_connection,
            "supports_di_scheduling": supports_di_scheduling,
            "supports_capacity_control": supports_capacity_control,
            "supports_backup_settings": supports_backup_settings,
            "supports_power_supply_configuration": supports_power_supply_configuration,
            "supports_time_settings": supports_time_settings,
            "supports_estimated_backup_time": supports_estimated_backup_time,
        }
    )
    _attach_device_mocks(
        device,
        registers=registers,
        has_write_permission=has_write_permission,
    )
    return device


def make_scharger_device(
    *,
    unit_id: int = 2,
    serial_number: str = "SCHG00000001",
    model_name: str = "SCharger-22KT-S0",
    software_version: str = "V100R023C10SPC120",
    supports_random_delay: bool = True,
    primary_device: HuaweiSolarDevice | None = None,
    registers: dict[RegisterName, Result[Any]] | None = None,
) -> SChargerDevice:
    """Create an SChargerDevice with mocked Modbus I/O."""
    device = SChargerDevice(
        make_mock_client(unit_id), model_name, primary_device=primary_device
    )
    device.serial_number = serial_number
    device.software_version = software_version
    device.__dict__["supports_random_delay"] = supports_random_delay
    _attach_device_mocks(device, registers=registers)
    return device


def make_smart_ac_gun_device(
    *,
    unit_id: int = 3,
    serial_number: str = "SGUN00000001",
    model_name: str = "SmartAcGun",
    software_version: str | None = "V100R023C10SPC120",
    primary_device: HuaweiSolarDevice | None = None,
    registers: dict[RegisterName, Result[Any]] | None = None,
) -> SmartAcGunDevice:
    """Create a SmartAcGunDevice with mocked Modbus I/O."""
    device = SmartAcGunDevice(
        make_mock_client(unit_id), model_name, primary_device=primary_device
    )
    device.serial_number = serial_number
    device.software_version = software_version
    _attach_device_mocks(device, registers=registers)
    return device


def make_smartguard_device(
    *,
    unit_id: int = 4,
    serial_number: str = "SGRD00000001",
    model_name: str = "SmartGuard-63A-T0",
    software_version: str | None = "V100R024C00SPC100",
    phase_type: rv.SmartGuardPhaseType | None = rv.SmartGuardPhaseType.THREE_PHASE,
    supports_grid_switchover: bool = True,
    primary_device: HuaweiSolarDevice | None = None,
    registers: dict[RegisterName, Result[Any]] | None = None,
) -> SmartGuardDevice:
    """Create a SmartGuardDevice with mocked Modbus I/O."""
    device = SmartGuardDevice(
        make_mock_client(unit_id), model_name, primary_device=primary_device
    )
    device.serial_number = serial_number
    device.software_version = software_version
    device.phase_type = phase_type
    device.supports_grid_switchover = supports_grid_switchover
    _attach_device_mocks(device, registers=registers)
    return device


def make_smartload_device(
    *,
    unit_id: int = 5,
    serial_number: str = "SLOD00000001",
    model_name: str = "SmartLoad",
    name: str | None = "Heat Pump",
    primary_device: HuaweiSolarDevice | None = None,
    registers: dict[RegisterName, Result[Any]] | None = None,
) -> SmartLoadDevice:
    """Create a SmartLoadDevice with mocked Modbus I/O."""
    device = SmartLoadDevice(
        make_mock_client(unit_id), model_name, primary_device=primary_device
    )
    device.serial_number = serial_number
    device.name = name
    _attach_device_mocks(device, registers=registers)
    return device


def make_smartlogger_device(
    *,
    unit_id: int = 0,
    serial_number: str = "SLOG00000001",
    model_name: str = "SmartLogger3000",
    software_version: str | None = "V300R023C10SPC100",
    registers: dict[RegisterName, Result[Any]] | None = None,
) -> SmartLoggerDevice:
    """Create a SmartLoggerDevice with mocked Modbus I/O."""
    device = SmartLoggerDevice(make_mock_client(unit_id), model_name)
    device.serial_number = serial_number
    device.software_version = software_version
    _attach_device_mocks(device, registers=registers)
    return device


def make_sdongle_device(
    *,
    unit_id: int = 100,
    serial_number: str = "SDGL00000001",
    model_name: str = "SDongleA-05",
    primary_device: HuaweiSolarDevice | None = None,
    registers: dict[RegisterName, Result[Any]] | None = None,
) -> SDongleDevice:
    """Create an SDongleDevice with mocked Modbus I/O."""
    device = SDongleDevice(
        make_mock_client(unit_id), model_name, primary_device=primary_device
    )
    device.serial_number = serial_number
    _attach_device_mocks(device, registers=registers)
    return device


def make_meter_device(
    *,
    unit_id: int = 11,
    serial_number: str = "MTR00000001",
    model_name: str = "DTSU666-H",
    primary_device: HuaweiSolarDevice | None = None,
    registers: dict[RegisterName, Result[Any]] | None = None,
) -> MeterDevice:
    """Create a MeterDevice with mocked Modbus I/O."""
    device = MeterDevice(
        make_mock_client(unit_id), model_name, primary_device=primary_device
    )
    device.serial_number = serial_number
    _attach_device_mocks(device, registers=registers)
    return device


def make_config_entry(
    *,
    host: str | None = "192.168.1.100",
    port: int | str = DEFAULT_PORT,
    baudrate: int = DEFAULT_BAUDRATE,
    slave_ids: list[int] | None = None,
    enable_parameter_configuration: bool = False,
    username: str | None = None,
    password: str | None = None,
    unique_id: str = "HV2210000001",
    title: str = "SUN2000-10KTL-M1",
    version: int = 1,
    minor_version: int = 2,
    entry_id: str = "test_entry_id",
) -> MockConfigEntry:
    """Create a MockConfigEntry for Huawei Solar."""
    if enable_parameter_configuration and host is not None:
        username = DEFAULT_USERNAME if username is None else username
        password = DEFAULT_PASSWORD if password is None else password

    return MockConfigEntry(
        domain=DOMAIN,
        title=title,
        unique_id=unique_id,
        version=version,
        minor_version=minor_version,
        entry_id=entry_id,
        data={
            CONF_HOST: host,
            CONF_PORT: port,
            CONF_BAUDRATE: baudrate,
            CONF_SLAVE_IDS: slave_ids if slave_ids is not None else [1],
            CONF_ENABLE_PARAMETER_CONFIGURATION: enable_parameter_configuration,
            CONF_USERNAME: username,
            CONF_PASSWORD: password,
        },
    )


@contextmanager
def patch_setup_devices(
    primary_device: HuaweiSolarDevice,
    sub_devices: Mapping[int, HuaweiSolarDevice | Exception] | None = None,
) -> Generator[dict[str, MagicMock]]:
    """Patch client and device creation helpers in __init__.py."""
    sub_map = dict(sub_devices or {})

    async def _create_sub(
        _primary: HuaweiSolarDevice, unit_id: int
    ) -> HuaweiSolarDevice:
        item = sub_map[unit_id]
        if isinstance(item, Exception):
            raise item
        return item

    with (
        patch(
            "custom_components.huawei_solar.create_tcp_client",
            return_value=primary_device.client,
        ) as mock_tcp,
        patch(
            "custom_components.huawei_solar.create_rtu_client",
            return_value=primary_device.client,
        ) as mock_rtu,
        patch(
            "custom_components.huawei_solar.create_device_instance",
            new=AsyncMock(return_value=primary_device),
        ) as mock_primary,
        patch(
            "custom_components.huawei_solar.create_sub_device_instance",
            new=AsyncMock(side_effect=_create_sub),
        ) as mock_sub,
    ):
        yield {
            "create_tcp_client": mock_tcp,
            "create_rtu_client": mock_rtu,
            "create_device_instance": mock_primary,
            "create_sub_device_instance": mock_sub,
        }


async def setup_integration(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    primary_device: HuaweiSolarDevice,
    sub_devices: Mapping[int, HuaweiSolarDevice | Exception] | None = None,
) -> MockConfigEntry:
    """Add entry to hass and run async_setup with patched device factories."""
    entry.add_to_hass(hass)
    with patch_setup_devices(primary_device, sub_devices):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry
