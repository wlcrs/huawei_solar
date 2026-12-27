"""Specialized DataUpdateCoordinators for Huawei Solar entities."""

import logging
from collections.abc import Awaitable, Callable, Iterable
from datetime import timedelta
from itertools import chain
from typing import Any, override

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from huawei_solar import (
    ConnectionInterruptedException,
    DecodeError,
    HuaweiSolarException,
    InvalidCredentials,
    ReadException,
    RegisterName,
    Result,
    SUN2000Device,
)
from huawei_solar.device.base import HuaweiSolarDevice
from huawei_solar.files import OptimizerRealTimeData

_LOGGER = logging.getLogger(__name__)

# Modbus exception codes that devices return for registers they do not support.
# 0x04 can also be a temporary failure.
REJECTED_REGISTER_EXCEPTION_CODES = frozenset(
    {
        0x02,  # ILLEGAL_DATA_ADDRESS
        0x03,  # ILLEGAL_DATA_VALUE
        0x04,  # SERVER_DEVICE_FAILURE
    }
)


class HuaweiSolarUpdateCoordinator(
    DataUpdateCoordinator[dict[RegisterName, Result[Any]]]
):
    """A specialised DataUpdateCoordinator for Huawei Solar entities."""

    device: HuaweiSolarDevice
    initial_registers: set[RegisterName]

    def __init__(
        self,
        hass: HomeAssistant,
        logger: logging.Logger,
        *,
        config_entry: ConfigEntry,
        device: HuaweiSolarDevice,
        name: str,
        update_interval: timedelta | None = None,
        update_method: Callable[[], Awaitable[dict[RegisterName, Result[Any]]]]
        | None = None,
        request_refresh_debouncer: Debouncer | None = None,
        initial_registers: Iterable[RegisterName] | None = None,
    ) -> None:
        """Create a HuaweiSolarUpdateCoordinator."""
        super().__init__(
            hass,
            logger,
            config_entry=config_entry,
            name=name,
            update_interval=update_interval,
            update_method=update_method,
            request_refresh_debouncer=request_refresh_debouncer,
        )
        self.device = device
        self.initial_registers = set(initial_registers or [])
        self._initial_refresh_done = False

    def has_unfetched_registers(self) -> bool:
        """Return whether active entity contexts require registers outside initial_registers."""
        subscribed = set(
            chain.from_iterable(ctx["register_names"] for ctx in self.async_contexts())
        )
        return not subscribed <= self.initial_registers

    @override
    async def _async_update_data(self) -> dict[RegisterName, Result[Any]]:
        contexts = list(self.async_contexts())
        if contexts:
            register_names_set = set(
                chain.from_iterable(ctx["register_names"] for ctx in contexts)
            )
        elif not self._initial_refresh_done:
            register_names_set = self.initial_registers
        else:
            register_names_set = set()

        if not register_names_set:
            self._initial_refresh_done = True
            return {}

        try:
            data = await self.device.batch_update(list(register_names_set))
            self._initial_refresh_done = True
            return data
        except TimeoutError as err:
            raise UpdateFailed(
                f"Timeout communicating with {self.device.serial_number}: "
                "the device did not respond in time"
            ) from err
        except ReadException as err:
            # Only log this on the first failure in a row, and only when the registers
            # were requested by entities: otherwise there is nothing to disable.
            if (
                err.modbus_exception_code in REJECTED_REGISTER_EXCEPTION_CODES
                and self.last_update_success
                and contexts
            ):
                _LOGGER.error(
                    "Device %s rejected a read request: %s. "
                    "All entities that are updated together with these registers are "
                    "unavailable until the read succeeds. If this keeps happening, your "
                    "device probably does not support one of these registers. "
                    "To find the culprit: disable the entities that belong to the "
                    "registers above one by one in Home Assistant, and check after the "
                    "next update whether the other entities become available again. "
                    "Updates happen every 30 seconds for most sensors, and every 15 "
                    "minutes for configuration entities. Please report the offending "
                    "entity to the integration maintainers",
                    self.device.serial_number,
                    err,
                )
            raise UpdateFailed(
                f"Could not update {self.device.serial_number} values: {err}"
            ) from err
        except ConnectionInterruptedException as err:
            raise UpdateFailed(
                f"Connection to {self.device.serial_number} was interrupted, probably by another device. "
                "The inverter only supports one Modbus connection at a time."
            ) from err
        except InvalidCredentials as err:
            raise ConfigEntryAuthFailed from err
        except HuaweiSolarException as err:
            raise UpdateFailed(
                f"Could not update {self.device.serial_number} values: {err}"
            ) from err


class HuaweiSolarOptimizerUpdateCoordinator(
    DataUpdateCoordinator[dict[int, OptimizerRealTimeData]]
):
    """A specialised DataUpdateCoordinator for Huawei Solar optimizers."""

    def __init__(
        self,
        hass: HomeAssistant,
        logger: logging.Logger,
        *,
        device: SUN2000Device,
        optimizer_device_infos: dict[int, DeviceInfo],
        config_entry: ConfigEntry,
        name: str,
        update_interval: timedelta | None = None,
        request_refresh_debouncer: Debouncer | None = None,
    ) -> None:
        """Create a HuaweiSolarRegisterUpdateCoordinator."""
        super().__init__(
            hass,
            logger,
            config_entry=config_entry,
            name=name,
            update_interval=update_interval,
            request_refresh_debouncer=request_refresh_debouncer,
        )
        self.device = device
        self.optimizer_device_infos = optimizer_device_infos

    @override
    async def _async_update_data(self) -> dict[int, OptimizerRealTimeData]:
        """Retrieve the latest values from the optimizers."""
        try:
            return await self.device.get_latest_optimizer_history_data()
        except TimeoutError as err:
            raise UpdateFailed(
                f"Timeout communicating with {self.device.serial_number} optimizers: "
                "the device did not respond in time"
            ) from err
        except ConnectionInterruptedException as err:
            raise UpdateFailed(
                f"Connection to {self.device.serial_number} was interrupted, probably by another device. "
                "The inverter only supports one Modbus connection at a time."
            ) from err
        except InvalidCredentials as err:
            raise ConfigEntryAuthFailed from err
        except DecodeError as err:
            raise UpdateFailed(
                f"Could not decode optimizer data from {self.device.serial_number}: {err}. "
                "This is typically a transient problem that will resolve itself when the device generates a "
                "new optimizer data file.",
                retry_after=5 * 60,  # optimizer files are generated every 5 minutes
            ) from err
        except HuaweiSolarException as err:
            raise UpdateFailed(
                f"Could not update {self.device.serial_number} optimizer values: {err}"
            ) from err


async def create_optimizer_update_coordinator(
    hass: HomeAssistant,
    device: SUN2000Device,
    config_entry: ConfigEntry,
    optimizer_device_infos: dict[int, DeviceInfo],
    update_interval: timedelta | None,
) -> HuaweiSolarOptimizerUpdateCoordinator:
    """Create and refresh entities of an HuaweiSolarOptimizerUpdateCoordinator."""

    coordinator = HuaweiSolarOptimizerUpdateCoordinator(
        hass,
        _LOGGER,
        device=device,
        config_entry=config_entry,
        optimizer_device_infos=optimizer_device_infos,
        name=f"{device.serial_number}_optimizer_data_update_coordinator",
        update_interval=update_interval,
    )

    await coordinator.async_config_entry_first_refresh()

    return coordinator
