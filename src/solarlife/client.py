"""The one-shot read of 0.3 (``read_device()``), on top of the daemon's backend and session.

tsOS 2026 reads the controller with mqttutil, which calls ``solarlife.client.read_device()``
and publishes the returned dict. This keeps that call and its result as in 0.3: the same
arguments, the keys ``"Friendly Name (unit)"`` (or the friendly name without a unit), the same
values, and ``RuntimeError("No SolarLife devices found during scan.")`` when nothing is found.

What changed underneath: the scan is passive where BlueZ offers it (``BleakBackend``, scanning
``auto``), a device given by address is looked for with that scan instead of bleak's own active
one, the connection is made with the device from the scan, and a block that cannot be read raises
instead of being returned partially or empty.

Connecting is what fails while the station's 2.4 GHz access point is up (Wi-Fi and Bluetooth share
the radio); a link that is open stays stable. So, as the daemon's ``ConnectionManager`` does, the
link is held between calls and only opened again when it dropped, and a failed connect is retried
with the daemon's jittered backoff, with a fresh scan before each retry and never during one. A
call gives up after ``BUDGET_S``: mqttutil runs its tasks one after another in one thread, so a
call that blocks for long delays every other task.
"""

from __future__ import annotations

import asyncio
import atexit
import concurrent.futures
import logging
import os
import random
import signal
import threading
import time
from collections.abc import Callable

from solarlife.ble import Advertisement, BleBackend
from solarlife.ble.bleak_backend import BleakBackend
from solarlife.config import BleConfig
from solarlife.errors import ConnectError, NotConnectedError, SolarlifeError, TransactionTimeout
from solarlife.manager import Backoff
from solarlife.protocol import ResultContainer
from solarlife.registers import PARAMETERS, STATUS
from solarlife.session import DeviceSession

logger = logging.getLogger(__name__)

ATTEMPTS = 10  # per block, as in 0.3
REQUEST_TIMEOUT_S = 2.0  # per attempt, as in 0.3
DISCONNECT_TIMEOUT_S = 10.0
ATTACH_TIMEOUT_S = 10.0
# Time for one call. mqttutil polls every 60 s and runs its tasks one after another, and a
# task's next run is due 60 s after it ended, so this keeps every task at least once in
# 110 s even when the charger cannot be reached.
BUDGET_S = 50.0
READ_RESERVE_S = 10.0  # of the budget, kept for reading the two blocks after connecting
MIN_CONNECT_S = 5.0  # a connect attempt with less time left is not started

_BLE = BleConfig()  # the daemon's defaults for the backoff

# One event loop for the life of the process, in a daemon thread: on Linux, bleak's D-Bus
# connection belongs to its loop, and a new loop per call (asyncio.run()) leaks connections
# in dbus-daemon. The held link lives on this loop, too.
_loop: asyncio.AbstractEventLoop | None = None
_loop_lock = threading.Lock()
# One backend for the process, so a fallback to active scanning is decided and logged once.
_backend: BleakBackend | None = None
_reader: _Reader | None = None


def _get_or_create_loop() -> asyncio.AbstractEventLoop:
    global _loop
    with _loop_lock:
        if _loop is None or not _loop.is_running():
            _loop = asyncio.new_event_loop()
            threading.Thread(target=_loop.run_forever, daemon=True, name="solarlife-client").start()
    return _loop


def _get_backend() -> BleakBackend:
    global _backend
    if _backend is None:
        _backend = BleakBackend(scanning="auto")
    return _backend


def _get_reader(backend: BleBackend) -> _Reader:
    global _reader
    if _reader is None or _reader.backend is not backend:
        _reader = _Reader(backend)
    return _reader


def _results_to_dict(results: ResultContainer) -> dict:
    return {(f"{r.friendly_name} ({r.unit})" if r.unit else r.friendly_name): r.value for r in results}


async def _find(backend: BleBackend, address: str | None, scan_timeout: float) -> Advertisement:
    if address is not None:
        found = await backend.scan(scan_timeout, until_address=address)
        if address not in found:
            raise RuntimeError(f"SolarLife device {address} not found during scan.")
        return found[address]

    found = await backend.scan(scan_timeout)
    if not found:
        raise RuntimeError("No SolarLife devices found during scan.")
    adv = max(found.values(), key=lambda a: a.rssi)
    logger.info("Connecting to device with highest RSSI: %s", adv.address)
    return adv


class _Reader:
    """Holds one link between calls and opens it again, with retries, when it is gone."""

    def __init__(
        self,
        backend: BleBackend,
        *,
        rng: Callable[[], float] = random.random,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.backend = backend
        self.backoff = Backoff(_BLE.backoff_initial_s, _BLE.backoff_max_s, rng=rng)
        self.clock = clock
        self.device: Advertisement | None = None
        self.session: DeviceSession | None = None
        self._lost = False
        self._generation = 0  # disconnect callbacks of links we already closed are ignored
        self._lock = asyncio.Lock()

    @property
    def connected(self) -> bool:
        return self.session is not None and not self._lost and self.session.link.is_connected

    async def read(self, address: str | None, scan_timeout: float, timeout: float, budget_s: float) -> dict:
        deadline = self.clock() + budget_s
        async with self._lock:
            if self.session is not None and address is not None and address != self.device.address:
                logger.info("Switching from %s to %s", self.device.address, address)
                await self.close()
            if self.session is not None and not self.connected:
                logger.info("Lost the connection to %s, connecting again", self.device.address)
                await self.close()
            while True:
                reused = self.session is not None
                if not reused:
                    await self._connect(address, scan_timeout, timeout, deadline - READ_RESERVE_S)
                try:
                    return await self._read_blocks(deadline, budget_s)
                except NotConnectedError:
                    if not reused:
                        raise
                    # The link was gone before we noticed: connect again in this call.
                    logger.info("Lost the connection to %s, connecting again", self.device.address)

    async def _read_blocks(self, deadline: float, budget_s: float) -> dict:
        session = self.session
        try:
            async with asyncio.timeout(max(deadline - self.clock(), READ_RESERVE_S)):
                status = await session.read_block(STATUS.address, STATUS.count)
                parameters = await session.read_block(PARAMETERS.address, PARAMETERS.count)
        except TimeoutError:
            await self.close()
            raise TransactionTimeout(f"reading took longer than the {budget_s:.0f} s budget") from None
        except Exception:
            await self.close()  # the next call starts with a fresh link
            raise
        return _results_to_dict(status + parameters)

    async def _connect(self, address: str | None, scan_timeout: float, timeout: float, deadline: float) -> None:
        start = self.clock()
        adv = await _find(self.backend, address, max(0.0, min(scan_timeout, deadline - start - MIN_CONNECT_S)))
        self.backoff.reset()
        attempt = 0
        while True:
            attempt += 1
            try:
                await self._try_connect(adv, min(timeout, deadline - self.clock()))
                logger.info("Connected to %s (attempt %d, %.1f s)", adv.address, attempt, self.clock() - start)
                return
            except SolarlifeError as exc:
                error = exc if isinstance(exc, ConnectError) else ConnectError(str(exc))
            floor = _BLE.inprogress_min_s if error.in_progress else 0.0
            delay = self.backoff.next(floor)
            if self.clock() + delay + MIN_CONNECT_S > deadline:
                raise ConnectError(
                    f"{error} ({attempt} attempt(s) in {self.clock() - start:.0f} s, giving up for this call)"
                ) from error
            logger.info("Cannot connect to %s: %s, retrying in %.1f s", adv.address, error, delay)
            await asyncio.sleep(delay)
            # BlueZ forgets a device after a failed connect: get a fresh handle, scanning only
            # until the device is seen.
            scan_s = max(0.0, min(scan_timeout, deadline - self.clock() - MIN_CONNECT_S))
            adv = (await self.backend.scan(scan_s, until_address=adv.address)).get(adv.address, adv)

    async def _try_connect(self, adv: Advertisement, timeout: float) -> None:
        self._generation += 1
        generation = self._generation
        self._lost = False
        link = await self.backend.connect(adv, timeout_s=timeout, on_disconnect=lambda: self._link_lost(generation))
        try:
            session = DeviceSession(link, request_timeout_s=REQUEST_TIMEOUT_S, attempts=ATTEMPTS)
            await asyncio.wait_for(session.attach(), ATTACH_TIMEOUT_S)
            if self._lost:
                raise ConnectError("link lost while setting up notifications")
        except BaseException as exc:
            await self._disconnect(link)
            if isinstance(exc, TimeoutError):
                raise ConnectError("setting up notifications timed out") from exc
            raise
        self.device, self.session = adv, session

    def _link_lost(self, generation: int) -> None:
        if generation != self._generation:
            return
        self._lost = True
        if self.session is not None:
            self.session.on_disconnect()

    async def close(self) -> None:
        session, self.session = self.session, None
        self._generation += 1
        if session is not None:
            await self._disconnect(session.link)

    @staticmethod
    async def _disconnect(link) -> None:
        try:
            await asyncio.wait_for(link.disconnect(), DISCONNECT_TIMEOUT_S)
        except Exception as exc:
            logger.debug("Cannot disconnect from %s: %r", link.address, exc)


_exit_hooks_installed = False


def _install_exit_hooks() -> None:
    """Close the held link when the process ends, so BlueZ does not keep it open.

    atexit does not run when the process is killed by SIGTERM (``systemctl stop``), so unless the
    program has a handler of its own, SIGTERM closes the link first and then ends the process as
    before. Signal handlers can only be set from the main thread, which is where mqttutil calls
    ``read_device()``.
    """
    global _exit_hooks_installed
    if _exit_hooks_installed:
        return
    _exit_hooks_installed = True
    atexit.register(_close_held_link)
    try:
        if signal.getsignal(signal.SIGTERM) is signal.SIG_DFL:
            signal.signal(signal.SIGTERM, _on_sigterm)
    except ValueError:  # not the main thread
        pass


def _on_sigterm(signum: int, _frame) -> None:
    _close_held_link()
    signal.signal(signum, signal.SIG_DFL)
    os.kill(os.getpid(), signum)


def _close_held_link() -> None:
    reader, loop = _reader, _loop
    if reader is None or reader.session is None or loop is None or not loop.is_running():
        return
    try:
        asyncio.run_coroutine_threadsafe(reader.close(), loop).result(DISCONNECT_TIMEOUT_S + 2)
    except Exception as exc:
        logger.debug("Cannot close the link at exit: %r", exc)


async def read_device_async(
    address: str | None = None,
    scan_timeout: float = 10.0,
    timeout: float = 30.0,
    *,
    backend: BleBackend | None = None,
) -> dict:
    """Read all values of a SolarLife device and return them as a dict (async).

    If *address* is omitted, scans for devices and connects to the one with the highest RSSI
    (strongest signal). Keys follow the pattern ``"Friendly Name (unit)"``. The connection is kept
    open for the next call; it is opened again if it dropped or another *address* is asked for.

    Args:
        address: BLE MAC address. If None, auto-selects via scan.
        scan_timeout: Seconds to scan.
        timeout: BLE connection timeout in seconds, per attempt.

    Raises:
        RuntimeError: If no (or not the given) device is found during the scan.
        solarlife.errors.ConnectError: If no connection could be opened within ``BUDGET_S``.
        solarlife.errors.SolarlifeError: If reading fails.
    """
    reader = _get_reader(backend or _get_backend())
    return await reader.read(address.upper() if address else None, scan_timeout, timeout, BUDGET_S)


def read_device(
    address: str | None = None,
    scan_timeout: float = 10.0,
    timeout: float = 30.0,
) -> dict:
    """Read all values of a SolarLife device and return them as a dict.

    Same as ``read_device_async()``, run on a persistent background event loop so that repeated
    calls do not leak D-Bus connections on Linux and the connection can be held between calls.
    """
    _install_exit_hooks()
    loop = _get_or_create_loop()
    future = asyncio.run_coroutine_threadsafe(read_device_async(address, scan_timeout, timeout), loop)
    try:
        # Buffer for cleaning up after a cancelled connect, or a disconnect
        return future.result(timeout=BUDGET_S + DISCONNECT_TIMEOUT_S + 5)
    except concurrent.futures.TimeoutError:
        future.cancel()
        raise
