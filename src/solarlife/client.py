"""The one-shot read of 0.3 (``read_device()``), on top of the daemon's backend and session.

tsOS 2026 reads the controller with mqttutil, which calls ``solarlife.client.read_device()``
and publishes the returned dict. This keeps that call and its result as in 0.3: the same
arguments, the keys ``"Friendly Name (unit)"`` (or the friendly name without a unit), the same
values, and ``RuntimeError("No SolarLife devices found during scan.")`` when nothing is found.

What changed underneath: the scan is passive where BlueZ offers it (``BleakBackend``, scanning
``auto``), a device given by address is looked for with that scan instead of bleak's own active
one, the connection is made with the device from the scan, and a block that cannot be read raises
instead of being returned partially or empty. The connection is closed after every read.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import threading

from solarlife.ble import Advertisement
from solarlife.ble.bleak_backend import BleakBackend
from solarlife.protocol import ResultContainer
from solarlife.registers import PARAMETERS, STATUS
from solarlife.session import DeviceSession

logger = logging.getLogger(__name__)

ATTEMPTS = 10  # per block, as in 0.3
REQUEST_TIMEOUT_S = 2.0  # per attempt, as in 0.3
DISCONNECT_TIMEOUT_S = 10.0

# One event loop for the life of the process, in a daemon thread: on Linux, bleak's D-Bus
# connection belongs to its loop, and a new loop per call (asyncio.run()) leaks connections
# in dbus-daemon.
_loop: asyncio.AbstractEventLoop | None = None
_loop_lock = threading.Lock()
# One backend for the process, so a fallback to active scanning is decided and logged once.
_backend: BleakBackend | None = None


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


def _results_to_dict(results: ResultContainer) -> dict:
    return {(f"{r.friendly_name} ({r.unit})" if r.unit else r.friendly_name): r.value for r in results}


async def _find(backend: BleakBackend, address: str | None, scan_timeout: float) -> Advertisement:
    if address is not None:
        address = address.upper()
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


async def read_device_async(
    address: str | None = None,
    scan_timeout: float = 10.0,
    timeout: float = 30.0,
    *,
    backend: BleakBackend | None = None,
) -> dict:
    """Connect to a SolarLife device and return all readings as a dict (async).

    If *address* is omitted, scans for devices and connects to the one with the highest RSSI
    (strongest signal). Keys follow the pattern ``"Friendly Name (unit)"``.

    Args:
        address: BLE MAC address. If None, auto-selects via scan.
        scan_timeout: Seconds to scan.
        timeout: BLE connection timeout in seconds.

    Raises:
        RuntimeError: If no (or not the given) device is found during the scan.
        solarlife.errors.SolarlifeError: If connecting or reading fails.
    """
    backend = backend or _get_backend()
    adv = await _find(backend, address, scan_timeout)

    session: DeviceSession | None = None
    link = await backend.connect(adv, timeout_s=timeout, on_disconnect=lambda: session and session.on_disconnect())
    try:
        session = DeviceSession(link, request_timeout_s=REQUEST_TIMEOUT_S, attempts=ATTEMPTS)
        await session.attach()
        status = await session.read_block(STATUS.address, STATUS.count)
        parameters = await session.read_block(PARAMETERS.address, PARAMETERS.count)
    finally:
        try:
            await asyncio.wait_for(link.disconnect(), DISCONNECT_TIMEOUT_S)
        except Exception as exc:
            logger.debug("Cannot disconnect from %s: %r", adv.address, exc)
    return _results_to_dict(status + parameters)


def read_device(
    address: str | None = None,
    scan_timeout: float = 10.0,
    timeout: float = 30.0,
) -> dict:
    """Connect to a SolarLife device and return all readings as a dict.

    Same as ``read_device_async()``, run on a persistent background event loop so that repeated
    calls do not leak D-Bus connections on Linux.
    """
    loop = _get_or_create_loop()
    future = asyncio.run_coroutine_threadsafe(read_device_async(address, scan_timeout, timeout), loop)
    try:
        # Buffer for the reads, the disconnect and stopping the scanner
        return future.result(timeout=scan_timeout + timeout + 2 * ATTEMPTS * REQUEST_TIMEOUT_S + 15)
    except concurrent.futures.TimeoutError:
        future.cancel()
        raise
