"""API tests for the LLDP port endpoints."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.network import NetworkEngine  # noqa: E402
from app.server import create_app  # noqa: E402


class FixedClock:
    def __init__(self) -> None:
        self.value = 0

    def __call__(self) -> int:
        return self.value

    def advance(self, ms: int) -> None:
        self.value += ms


@pytest.fixture()
def client_and_clock():
    clock = FixedClock()
    engine = NetworkEngine(now_func=clock)
    app = create_app(engine=engine, start_scheduler=False)
    app.testing = True
    with app.test_client() as client:
        yield client, clock


def port(client, port_id: str) -> dict:
    data = client.get("/api/state").get_json()
    return next(item for item in data["ports"] if item["id"] == port_id)


def test_state_exports_lldp_ports_and_config(client_and_clock) -> None:
    client, clock = client_and_clock
    data = client.get("/api/state").get_json()
    assert len(data["ports"]) == 8
    assert data["lldp"] == {
        "interval_ms": 1000,
        "ttl_ms": 3000,
        "last_settled_tick": 0,
        "next_tick_clock_ms": 1000,
    }
    assert all(item["neighbor"] is None for item in data["ports"])

    clock.advance(1000)
    data = client.get("/api/state").get_json()
    port_data = next(item for item in data["ports"] if item["id"] == "s1-p2")
    assert port_data["neighbor"]["switch_id"] == "s4"
    assert port_data["neighbor"]["port_name"] == "P2"
    assert port_data["neighbor"]["last_rx_clock_ms"] == 1000
    assert port_data["neighbor"]["remaining_ms"] == 3000


def test_pause_and_resume_single_port_api(client_and_clock) -> None:
    client, clock = client_and_clock
    clock.advance(1000)
    client.get("/api/state")

    response = client.post("/api/ports/s2-p2/tx", json={"enabled": False})
    assert response.status_code == 200
    data = response.get_json()
    paused = next(item for item in data["ports"] if item["id"] == "s2-p2")
    assert paused["tx_enabled"] is False
    # Receiving side keeps its fresh neighbour.
    assert paused["neighbor"]["port_id"] == "s3-p1"

    response = client.post("/api/ports/s2-p2/tx", json={"enabled": True})
    assert response.status_code == 200
    resumed = next(item for item in response.get_json()["ports"] if item["id"] == "s2-p2")
    assert resumed["tx_enabled"] is True


def test_toggle_all_ports_and_validation(client_and_clock) -> None:
    client, _ = client_and_clock
    data = client.post("/api/ports/tx", json={"enabled": False}).get_json()
    assert all(item["tx_enabled"] is False for item in data["ports"])

    response = client.post("/api/ports/tx", json={"enabled": "maybe"})
    assert response.status_code == 400

    response = client.post("/api/ports/tx", json={})
    assert response.status_code == 400

    response = client.post("/api/ports/nope-p1/tx", json={"enabled": True})
    assert response.status_code == 404

    data = client.post("/api/ports/tx", json={"enabled": "on"}).get_json()
    assert all(item["tx_enabled"] is True for item in data["ports"])


def test_reset_restores_transmit_and_clears_neighbours(client_and_clock) -> None:
    client, clock = client_and_clock
    clock.advance(1000)
    client.get("/api/state")
    client.post("/api/ports/s1-p1/tx", json={"enabled": False})
    client.post("/api/links/l12/unplug")

    data = client.post("/api/reset").get_json()
    assert all(item["neighbor"] is None for item in data["ports"])
    assert all(item["tx_enabled"] is True for item in data["ports"])
    assert all(link["plugged"] for link in data["links"])

    clock.advance(1000)
    data = client.get("/api/state").get_json()
    assert all(item["neighbor"] is not None for item in data["ports"])
