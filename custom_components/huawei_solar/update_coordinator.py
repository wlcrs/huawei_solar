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
from huawei_solar.registers import REGISTERS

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

# Only permanent address/value rejections trigger bisecting and quarantine;
# 0x04 (SERVER_DEVICE_FAILURE) can be transient and is left to retry as UpdateFailed.
BISECTABLE_EXCEPTION_CODES = frozenset(
    {
        0x02,  # ILLEGAL_DATA_ADDRESS
        0x03,  # ILLEGAL_DATA_VALUE
    }
)

# Stop bisecting if more than this many registers fail in one update pass
# (avoids hammering Modbus when a whole device/subsystem is rejecting reads).
MAX_QUARANTINED_PER_UPDATE = 3


def _register_sort_key(register_name: RegisterName) -> tuple[int, str]:
    """Sort register names by Modbus address so bisected halves stay contiguous."""
    reg_def = REGISTERS.get(register_name)
    return (reg_def.register if reg_def is not None else -1, str(register_name))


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
        self._rejected_registers: dict[RegisterName, int | None] = {}
        self._decode_error_registers: dict[RegisterName, str] = {}
        self._split_after: set[RegisterName] = set()

    @property
    def rejected_registers(self) -> dict[RegisterName, int | None]:
        """Return quarantined registers mapped to their Modbus exception code."""
        return dict(self._rejected_registers)

    @property
    def decode_error_registers(self) -> dict[RegisterName, str]:
        """Return registers currently failing to decode mapped to their error message."""
        return dict(self._decode_error_registers)

    @property
    def split_after(self) -> list[RegisterName]:
        """Return register gap boundaries where batches are split, sorted by address."""
        return sorted(self._split_after, key=_register_sort_key)

    def has_unfetched_registers(self) -> bool:
        """Return whether active entity contexts require registers outside initial_registers."""
        subscribed = set(
            chain.from_iterable(ctx["register_names"] for ctx in self.async_contexts())
        )
        return (
            not (
                subscribed
                - self._rejected_registers.keys()
                - self._decode_error_registers.keys()
            )
            <= self.initial_registers
        )

    def _build_segments(
        self, register_names: list[RegisterName]
    ) -> list[list[RegisterName]]:
        """Split sorted registers at any learned gap boundaries."""
        if not self._split_after:
            return [register_names]

        segments: list[list[RegisterName]] = []
        current: list[RegisterName] = []
        for reg in register_names:
            current.append(reg)
            if reg in self._split_after:
                segments.append(current)
                current = []
        if current:
            segments.append(current)
        return segments

    async def _async_bisect_segment(
        self,
        registers: list[RegisterName],
        rejected: dict[RegisterName, ReadException],
        decode_errors: dict[RegisterName, DecodeError],
        split_after: set[RegisterName],
        first_error: ReadException,
        *,
        record_gap_split: bool,
    ) -> dict[RegisterName, Result[Any]]:
        """Recursively split a failing register batch to isolate bad registers."""
        mid = len(registers) // 2
        left, right = registers[:mid], registers[mid:]

        had_failure = False
        data: dict[RegisterName, Result[Any]] = {}
        for half in (left, right):
            try:
                data.update(await self.device.batch_update(half))
            except ReadException as err:
                had_failure = True
                is_decode_error = isinstance(err, DecodeError)
                if (
                    not is_decode_error
                    and err.modbus_exception_code not in BISECTABLE_EXCEPTION_CODES
                ):
                    raise
                if len(half) == 1:
                    if isinstance(err, DecodeError):
                        decode_errors[half[0]] = err
                    else:
                        rejected[half[0]] = err
                    if len(rejected) + len(decode_errors) > MAX_QUARANTINED_PER_UPDATE:
                        raise first_error from err
                else:
                    data.update(
                        await self._async_bisect_segment(
                            half,
                            rejected,
                            decode_errors,
                            split_after,
                            first_error,
                            record_gap_split=not is_decode_error,
                        )
                    )

        # Only record this midpoint as a gap split when a Modbus read rejection resolved
        # directly on both halves: a deeper recursion already recorded the real boundary,
        # and a transient DecodeError that cleared mid-bisect is not a register gap.
        if not had_failure and record_gap_split:
            split_after.add(left[-1])

        return data

    async def _async_fetch_registers(
        self,
        active_registers: list[RegisterName],
        isolated_decode_registers: list[RegisterName],
    ) -> dict[RegisterName, Result[Any]]:
        """Fetch registers in segments, bisecting on 0x02/0x03 or DecodeError."""
        segments = self._build_segments(active_registers) if active_registers else []
        total_requested = len(active_registers) + len(isolated_decode_registers)
        data: dict[RegisterName, Result[Any]] = {}
        newly_rejected: dict[RegisterName, ReadException] = {}
        newly_decode_errors: dict[RegisterName, DecodeError] = {}
        still_decode_errors: dict[RegisterName, str] = {}
        recovered_decode_registers: list[RegisterName] = []
        newly_split_after: set[RegisterName] = set()
        first_error: ReadException | None = None

        for segment in segments:
            remaining = list(segment)
            while remaining:
                was_meter_online = getattr(self.device, "power_meter_online", True)
                try:
                    data.update(await self.device.batch_update(remaining))
                    break
                except ReadException as err:
                    is_decode_error = isinstance(err, DecodeError)
                    meter_just_went_offline = was_meter_online and not getattr(
                        self.device, "power_meter_online", True
                    )
                    if (
                        not is_decode_error
                        and (
                            err.modbus_exception_code not in BISECTABLE_EXCEPTION_CODES
                            or meter_just_went_offline
                        )
                    ) or total_requested == 1:
                        raise

                    if first_error is None:
                        first_error = err

                    if (
                        isinstance(err, DecodeError)
                        and err.register_name is not None
                        and err.register_name in remaining
                    ):
                        newly_decode_errors[err.register_name] = err
                        if (
                            len(newly_rejected) + len(newly_decode_errors)
                            > MAX_QUARANTINED_PER_UPDATE
                        ):
                            raise first_error from err
                        remaining = [r for r in remaining if r != err.register_name]
                        continue

                    if len(remaining) == 1:
                        if isinstance(err, DecodeError):
                            newly_decode_errors[remaining[0]] = err
                        else:
                            newly_rejected[remaining[0]] = err
                        if (
                            len(newly_rejected) + len(newly_decode_errors)
                            > MAX_QUARANTINED_PER_UPDATE
                        ):
                            raise first_error from err
                    else:
                        data.update(
                            await self._async_bisect_segment(
                                remaining,
                                newly_rejected,
                                newly_decode_errors,
                                newly_split_after,
                                first_error,
                                record_gap_split=not is_decode_error,
                            )
                        )
                    break

        # Probe previously isolated DecodeError registers individually so they recover
        # automatically as soon as the device reports a valid value again.
        for reg in isolated_decode_registers:
            try:
                data.update(await self.device.batch_update([reg]))
            except DecodeError as err:
                if first_error is None:
                    first_error = err
                still_decode_errors[reg] = str(err)
            except ReadException as err:
                if err.modbus_exception_code not in BISECTABLE_EXCEPTION_CODES:
                    raise
                if first_error is None:
                    first_error = err
                newly_rejected[reg] = err
            else:
                recovered_decode_registers.append(reg)

        if not data and first_error is not None:
            raise first_error

        if newly_rejected:
            for reg, exc in newly_rejected.items():
                self._rejected_registers[reg] = exc.modbus_exception_code
                self._decode_error_registers.pop(reg, None)
            details = ", ".join(
                f"{reg} (Modbus 0x{exc.modbus_exception_code:02x})"
                if exc.modbus_exception_code is not None
                else str(reg)
                for reg, exc in newly_rejected.items()
            )
            _LOGGER.error(
                "Device %s rejected register(s) %s. "
                "Skipping them so the remaining entities stay available; "
                "the affected entities will remain unavailable. "
                "Please disable the offending entity and report this to the "
                "integration maintainers",
                self.device.serial_number,
                details,
            )

        if newly_decode_errors:
            for reg, decode_exc in newly_decode_errors.items():
                self._decode_error_registers[reg] = str(decode_exc)
            decode_details = ", ".join(
                f"{reg} ({decode_exc})"
                for reg, decode_exc in newly_decode_errors.items()
            )
            _LOGGER.error(
                "Device %s failed to decode register(s) %s. "
                "Isolating them so the remaining entities stay available; "
                "they will recover automatically once the device reports a valid value. "
                "Please report this to the integration maintainers",
                self.device.serial_number,
                decode_details,
            )

        for reg, err_msg in still_decode_errors.items():
            if self._decode_error_registers.get(reg) != err_msg:
                self._decode_error_registers[reg] = err_msg
                _LOGGER.error(
                    "Device %s failed to decode isolated register %s (%s). "
                    "Please report this to the integration maintainers",
                    self.device.serial_number,
                    reg,
                    err_msg,
                )

        if recovered_decode_registers:
            for reg in recovered_decode_registers:
                self._decode_error_registers.pop(reg, None)
            _LOGGER.info(
                "Device %s register(s) %s decoded cleanly again; returning to normal batch updates",
                self.device.serial_number,
                ", ".join(str(reg) for reg in recovered_decode_registers),
            )

        if newly_split_after:
            self._split_after.update(newly_split_after)
            _LOGGER.debug(
                "Device %s rejected a combined read across register gap(s) after %s; "
                "splitting future batches",
                self.device.serial_number,
                ", ".join(str(reg) for reg in sorted(newly_split_after)),
            )

        return data

    @override
    async def _async_update_data(self) -> dict[RegisterName, Result[Any]]:
        contexts = list(self.async_contexts())
        if contexts:
            register_names_set = set(
                chain.from_iterable(ctx["register_names"] for ctx in contexts)
            )
            # Forget quarantined/isolated registers & splits that are no longer
            # subscribed so re-enabling an entity retries them cleanly.
            self._rejected_registers = {
                reg: code
                for reg, code in self._rejected_registers.items()
                if reg in register_names_set
            }
            self._decode_error_registers = {
                reg: err
                for reg, err in self._decode_error_registers.items()
                if reg in register_names_set
            }
            self._split_after &= register_names_set
        elif not self._initial_refresh_done:
            register_names_set = self.initial_registers
        else:
            register_names_set = set()

        if not register_names_set:
            self._initial_refresh_done = True
            return {}

        isolated_decode_registers = sorted(
            register_names_set & self._decode_error_registers.keys(),
            key=_register_sort_key,
        )
        active_registers = sorted(
            register_names_set
            - self._rejected_registers.keys()
            - self._decode_error_registers.keys(),
            key=_register_sort_key,
        )
        if not active_registers and not isolated_decode_registers:
            # Every remaining subscribed register was previously quarantined; clear
            # quarantine and retry once so we surface UpdateFailed instead of {}.
            self._rejected_registers.clear()
            active_registers = sorted(register_names_set, key=_register_sort_key)

        try:
            data = await self._async_fetch_registers(
                active_registers, isolated_decode_registers
            )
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
