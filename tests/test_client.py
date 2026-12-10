"""solarlife.client: the one-shot read of 0.3 that mqttutil calls on tsOS 2026."""

import asyncio
import json
import time
from pathlib import Path

import pytest

pytest.importorskip("bleak")

import solarlife.client as client  # noqa: E402
from fakes import FakeBackend, FakeDevice  # noqa: E402
from solarlife.errors import ConnectError, NotConnectedError, TransactionTimeout  # noqa: E402

# What read_device() of 0.3.0 (bbe840a) returned for the fake device's registers
RESULT_0_3 = json.loads((Path(__file__).parent / "client_0.3.0_result.json").read_text())


@pytest.fixture(autouse=True)
def fresh_reader(monkeypatch):
    """Every test starts without a held link."""
    monkeypatch.setattr(client, "_reader", None)
    monkeypatch.setattr(client, "_exit_hooks_installed", True)  # leave pytest's SIGTERM alone


def read(backend, *args, **kwargs):
    return asyncio.run(client.read_device_async(*args, backend=backend, **kwargs))


def reads(reader, calls):
    """Run several reads on one event loop, as the background loop of read_device() does."""

    async def run():
        results = []
        for call in calls:
            if callable(call):
                call()
            else:
                results.append(await reader.read(*call))
        return results

    return asyncio.run(run())


def held_reader(backend, **kwargs):
    return client._Reader(backend, rng=lambda: 0.0, **kwargs)


ANY = (None, 10.0, 30.0, 50.0)  # address, scan_timeout, timeout, budget


def backend_with(**rssi):
    backend = FakeBackend()
    backend.scan_results = [{address.replace("_", ":"): value for address, value in rssi.items()}]
    return backend


def test_result_is_the_same_as_in_0_3():
    backend = backend_with(AA_BB_CC_DD_EE_01=-60)
    result = read(backend)
    assert result == RESULT_0_3
    assert list(result) == list(RESULT_0_3)  # mqttutil publishes in this order
    assert [type(v) for v in result.values()] == [type(v) for v in RESULT_0_3.values()]
    assert backend.links[0].is_connected  # held for the next call


def test_picks_the_strongest_device():
    backend = backend_with(AA_BB_CC_DD_EE_01=-80, AA_BB_CC_DD_EE_02=-50, AA_BB_CC_DD_EE_03=-70)
    read(backend)
    assert [c[2] for c in backend.calls if c[0] == "connect"] == ["AA:BB:CC:DD:EE:02"]


def test_no_device_raises_as_in_0_3():
    with pytest.raises(RuntimeError, match=r"^No SolarLife devices found during scan\.$"):
        read(FakeBackend())


def test_address_is_found_with_the_scan():
    backend = backend_with(AA_BB_CC_DD_EE_01=-60)
    assert read(backend, "aa:bb:cc:dd:ee:01") == RESULT_0_3
    assert backend.calls[0] == ("scan", backend.calls[0][1], "AA:BB:CC:DD:EE:01")
    with pytest.raises(RuntimeError, match="AA:BB:CC:DD:EE:02 not found"):
        read(backend, "AA:BB:CC:DD:EE:02")


def test_connect_error_is_raised(monkeypatch):
    monkeypatch.setattr(client, "BUDGET_S", 0.0)  # no time for a retry
    backend = backend_with(AA_BB_CC_DD_EE_01=-60)
    backend.connect_script = [ConnectError("connect timed out")]
    with pytest.raises(ConnectError, match="connect timed out"):
        read(backend)


def test_failed_read_raises_and_disconnects(monkeypatch):
    monkeypatch.setattr(client, "REQUEST_TIMEOUT_S", 0.05)
    monkeypatch.setattr(client, "ATTEMPTS", 2)
    backend = backend_with(AA_BB_CC_DD_EE_01=-60)
    backend.devices["AA:BB:CC:DD:EE:01"] = device = FakeDevice()
    device.drop_next = 2
    with pytest.raises(TransactionTimeout):
        read(backend)
    assert backend.links[0].disconnect_calls == 1


def test_read_device_runs_on_one_persistent_loop(monkeypatch):
    backend = backend_with(AA_BB_CC_DD_EE_01=-60)
    monkeypatch.setattr(client, "_get_backend", lambda: backend)
    assert client.read_device() == RESULT_0_3
    loop = client._loop
    with pytest.raises(RuntimeError, match="not found"):
        client.read_device("AA:BB:CC:DD:EE:02")
    assert client._loop is loop and loop.is_running()


def test_default_backend_scans_passively_where_possible():
    backend = client._get_backend()
    assert backend._scanning == "auto"
    assert client._get_backend() is backend


def test_held_link_is_reused():
    backend = backend_with(AA_BB_CC_DD_EE_01=-60)
    results = reads(held_reader(backend), [ANY, ANY, ANY])
    assert results == [RESULT_0_3] * 3
    assert [c[0] for c in backend.calls] == ["scan", "connect"]
    assert backend.links[0].disconnect_calls == 0


def test_reconnects_after_the_link_dropped():
    backend = backend_with(AA_BB_CC_DD_EE_01=-60)
    reader = held_reader(backend)
    results = reads(reader, [ANY, lambda: backend.links[0].trigger_disconnect(), ANY, ANY])
    assert results == [RESULT_0_3] * 3
    assert [c[0] for c in backend.calls] == ["scan", "connect", "scan", "connect"]
    assert reader.session.link is backend.links[1]


def test_another_address_reconnects():
    backend = backend_with(AA_BB_CC_DD_EE_01=-60, AA_BB_CC_DD_EE_02=-70)
    reads(held_reader(backend), [ANY, ("AA:BB:CC:DD:EE:02", 10.0, 30.0, 50.0), ("AA:BB:CC:DD:EE:02", 10.0, 30.0, 50.0)])
    assert [c[2] for c in backend.calls if c[0] == "connect"] == ["AA:BB:CC:DD:EE:01", "AA:BB:CC:DD:EE:02"]
    assert backend.links[0].disconnect_calls == 1 and backend.links[1].is_connected


def test_connect_is_retried_with_a_scan_before_each_retry():
    backend = backend_with(AA_BB_CC_DD_EE_01=-60)
    backend.connect_script = [ConnectError("connect timed out"), ConnectError("connect timed out")]
    assert reads(held_reader(backend), [ANY]) == [RESULT_0_3]
    assert [c[0] for c in backend.calls] == ["scan", "connect", "scan", "connect", "scan", "connect"]
    assert [c[2] for c in backend.calls if c[0] == "scan"] == [None, "AA:BB:CC:DD:EE:01", "AA:BB:CC:DD:EE:01"]
    assert not backend.violations  # never a connect during a scan


def test_retries_wait_with_the_daemons_backoff(monkeypatch):
    backend = backend_with(AA_BB_CC_DD_EE_01=-60)
    backend.connect_script = [ConnectError("connect timed out"), ConnectError("connect timed out")]
    reader = client._Reader(backend, rng=lambda: 0.01)  # 1 % of 2 s, then of 4 s
    delays = []
    sleep = asyncio.sleep
    monkeypatch.setattr(client.asyncio, "sleep", lambda s: delays.append(s) or sleep(0))
    reads(reader, [ANY])
    assert [d for d in delays if d] == pytest.approx([0.02, 0.04])  # the fakes sleep 0 s


def test_gives_up_when_the_budget_is_used(monkeypatch):
    monkeypatch.setattr(client, "READ_RESERVE_S", 0.0)
    monkeypatch.setattr(client, "MIN_CONNECT_S", 0.1)
    backend = backend_with(AA_BB_CC_DD_EE_01=-60)
    backend.connect_delay_s = 0.1
    backend.connect_script = [ConnectError("connect timed out")] * 100
    start = time.monotonic()
    with pytest.raises(ConnectError, match=r"connect timed out \(\d+ attempt"):
        reads(held_reader(backend), [(None, 10.0, 30.0, 0.5)])
    assert time.monotonic() - start < 1.0
    assert 2 <= len([c for c in backend.calls if c[0] == "connect"]) <= 5
    assert not backend.links


def test_connect_attempts_are_limited_to_the_budget():
    backend = backend_with(AA_BB_CC_DD_EE_01=-60)
    reads(held_reader(backend), [(None, 10.0, 30.0, 20.0)])
    timeouts = backend.connect_timeouts
    assert timeouts[0] <= 20.0 - client.READ_RESERVE_S


def test_failed_read_on_a_held_link_closes_it(monkeypatch):
    monkeypatch.setattr(client, "REQUEST_TIMEOUT_S", 0.05)
    monkeypatch.setattr(client, "ATTEMPTS", 2)
    backend = backend_with(AA_BB_CC_DD_EE_01=-60)
    backend.devices["AA:BB:CC:DD:EE:01"] = device = FakeDevice()

    def drop():
        device.drop_next = 2

    reader = held_reader(backend)
    with pytest.raises(TransactionTimeout):
        reads(reader, [ANY, drop, ANY])
    assert reader.session is None and backend.links[0].disconnect_calls == 1
    assert reads(reader, [ANY]) == [RESULT_0_3]  # and the next call connects again


def test_held_link_is_closed_at_exit(monkeypatch):
    backend = backend_with(AA_BB_CC_DD_EE_01=-60)
    monkeypatch.setattr(client, "_get_backend", lambda: backend)
    client.read_device()
    client._close_held_link()
    assert backend.links[0].disconnect_calls == 1 and client._reader.session is None


def test_exit_hooks_close_the_link_on_exit_and_sigterm(monkeypatch):
    registered, handlers, killed, closed = [], {}, [], []
    monkeypatch.setattr(client, "_exit_hooks_installed", False)
    monkeypatch.setattr(client.atexit, "register", registered.append)
    monkeypatch.setattr(client.signal, "getsignal", lambda signum: client.signal.SIG_DFL)
    monkeypatch.setattr(client.signal, "signal", lambda signum, handler: handlers.__setitem__(signum, handler))
    monkeypatch.setattr(client.os, "kill", lambda pid, signum: killed.append(signum))
    monkeypatch.setattr(client, "_close_held_link", lambda: closed.append(True))
    client._install_exit_hooks()
    client._install_exit_hooks()
    assert len(registered) == 1
    handlers[client.signal.SIGTERM](client.signal.SIGTERM, None)
    # the link is closed, then the process ends by SIGTERM as it would have without us
    assert closed == [True] and killed == [client.signal.SIGTERM]
    assert handlers[client.signal.SIGTERM] is client.signal.SIG_DFL


def test_a_held_link_found_dead_on_write_is_replaced_in_the_same_call():
    backend = backend_with(AA_BB_CC_DD_EE_01=-60)

    def die_silently():  # BlueZ has not told us yet, but the next write fails
        async def write(data):
            raise NotConnectedError("not connected")

        backend.links[0].write = write

    results = reads(held_reader(backend), [ANY, die_silently, ANY])
    assert results == [RESULT_0_3] * 2
    assert [c[0] for c in backend.calls] == ["scan", "connect", "scan", "connect"]
