"""solarlife.client: the one-shot read of 0.3 that mqttutil calls on tsOS 2026."""

import asyncio
import json
from pathlib import Path

import pytest

pytest.importorskip("bleak")

import solarlife.client as client  # noqa: E402
from fakes import FakeBackend, FakeDevice  # noqa: E402
from solarlife.errors import ConnectError, TransactionTimeout  # noqa: E402

# What read_device() of 0.3.0 (bbe840a) returned for the fake device's registers
RESULT_0_3 = json.loads((Path(__file__).parent / "client_0.3.0_result.json").read_text())


def read(backend, *args, **kwargs):
    return asyncio.run(client.read_device_async(*args, backend=backend, **kwargs))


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
    assert not backend.links[0].is_connected and backend.links[0].disconnect_calls == 1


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


def test_connect_error_is_raised():
    backend = backend_with(AA_BB_CC_DD_EE_01=-60)
    backend.connect_script = [ConnectError("connect timed out")]
    with pytest.raises(ConnectError):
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
