"""LLDP neighbour-table tests: per-port advertisements, pause/resume, TTL.

All timings are drill-clock milliseconds; tick N happens exactly at N * 1000.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.network import NetworkEngine  # noqa: E402


class FakeClock:
    def __init__(self, value: int = 1_000) -> None:
        self.value = value

    def __call__(self) -> int:
        return self.value

    def advance(self, ms: int) -> None:
        self.value += ms


def make_engine() -> tuple[NetworkEngine, FakeClock]:
    clock = FakeClock()
    return NetworkEngine(now_func=clock), clock


def port_state(snapshot: dict, port_id: str) -> dict:
    return next(port for port in snapshot["ports"] if port["id"] == port_id)


def neighbor_id(snapshot: dict, port_id: str) -> str | None:
    neighbor = port_state(snapshot, port_id)["neighbor"]
    return None if neighbor is None else neighbor["port_id"]


def test_first_advertisement_is_at_one_second_and_blocked_link_still_talks() -> None:
    engine, clock = make_engine()
    initial = engine.snapshot()
    assert initial["lldp"]["interval_ms"] == 1000
    assert initial["lldp"]["ttl_ms"] == 3000
    assert initial["lldp"]["last_settled_tick"] == 0
    assert all(port["neighbor"] is None for port in initial["ports"])

    clock.advance(999)
    assert all(port["neighbor"] is None for port in engine.snapshot()["ports"])

    clock.advance(1)  # exactly 1.000 s: first tick
    snapshot = engine.snapshot()
    assert snapshot["lldp"]["last_settled_tick"] == 1
    for port in snapshot["ports"]:
        assert port["neighbor"] is not None, port["id"]
        assert port["neighbor"]["last_rx_clock_ms"] == 1000
        assert port["neighbor"]["remaining_ms"] == 3000
        assert port["neighbor"]["expires_at_clock_ms"] == 4000

    # Every cable is reported from both ends, including the blocked L41.
    assert neighbor_id(snapshot, "s1-p1") == "s2-p1"
    assert neighbor_id(snapshot, "s2-p1") == "s1-p1"
    assert neighbor_id(snapshot, "s2-p2") == "s3-p1"
    assert neighbor_id(snapshot, "s3-p1") == "s2-p2"
    assert neighbor_id(snapshot, "s3-p2") == "s4-p1"
    assert neighbor_id(snapshot, "s4-p1") == "s3-p2"
    assert neighbor_id(snapshot, "s4-p2") == "s1-p2"
    assert neighbor_id(snapshot, "s1-p2") == "s4-p2"
    assert next(link for link in snapshot["links"] if link["id"] == "l41")["state"] == "blocked"

    l41_port = port_state(snapshot, "s1-p2")
    assert l41_port["neighbor"]["switch_id"] == "s4"
    assert l41_port["neighbor"]["port_name"] == "P2"
    assert l41_port["neighbor"]["link_id"] == "l41"


def test_pause_one_end_expires_after_three_seconds_and_receive_keeps_working() -> None:
    engine, clock = make_engine()
    clock.advance(1000)
    engine.snapshot()
    assert neighbor_id(engine.snapshot(), "s3-p1") == "s2-p2"

    clock.advance(500)  # t=1500, pause S2/P2 only
    paused = engine.set_port_tx("s2-p2", False)
    assert port_state(paused, "s2-p2")["tx_enabled"] is False
    assert port_state(paused, "s3-p1")["tx_enabled"] is True
    # The paused port still receives; its own neighbour entry is untouched.
    assert neighbor_id(paused, "s2-p2") == "s3-p1"
    assert neighbor_id(paused, "s3-p1") == "s2-p2"
    assert port_state(paused, "s3-p1")["neighbor"]["last_rx_clock_ms"] == 1000

    # t=3000: S3/P1 still has the 1 s advertisement inside its 3 s TTL.
    clock.value = engine._start_ms + 3000
    snapshot = engine.snapshot()
    assert neighbor_id(snapshot, "s3-p1") == "s2-p2"
    assert port_state(snapshot, "s3-p1")["neighbor"]["remaining_ms"] == 1000
    # S2/P2 keeps refreshing from the still-transmitting S3/P1.
    assert port_state(snapshot, "s2-p2")["neighbor"]["last_rx_clock_ms"] == 3000

    # t=3999: 2999 ms since the last advertisement, still valid.
    clock.value = engine._start_ms + 3999
    assert neighbor_id(engine.snapshot(), "s3-p1") == "s2-p2"

    # t=4000: exactly 3 s without a new advertisement -> expired.
    clock.value = engine._start_ms + 4000
    snapshot = engine.snapshot()
    assert port_state(snapshot, "s3-p1")["neighbor"] is None
    # The paused transmitter still receives fresh advertisements.
    assert port_state(snapshot, "s2-p2")["neighbor"] is not None
    assert port_state(snapshot, "s2-p2")["neighbor"]["last_rx_clock_ms"] == 4000

    # Resume: the next whole second restores the neighbour on the peer.
    clock.advance(500)  # t=4500
    resumed = engine.set_port_tx("s2-p2", True)
    assert port_state(resumed, "s3-p1")["neighbor"] is None
    clock.advance(500)  # t=5000
    snapshot = engine.snapshot()
    assert neighbor_id(snapshot, "s3-p1") == "s2-p2"
    assert port_state(snapshot, "s3-p1")["neighbor"]["last_rx_clock_ms"] == 5000


def test_unplug_clears_both_ends_and_replug_waits_for_fresh_advertisement() -> None:
    engine, clock = make_engine()
    clock.advance(1000)
    engine.snapshot()
    assert neighbor_id(engine.snapshot(), "s1-p1") == "s2-p1"

    clock.advance(500)  # t=1500
    snapshot = engine.unplug("l12")
    assert neighbor_id(snapshot, "s1-p1") is None
    assert neighbor_id(snapshot, "s2-p1") is None
    assert port_state(snapshot, "s1-p1")["plugged"] is False

    clock.advance(100)  # t=1600
    snapshot = engine.plug("l12")
    assert port_state(snapshot, "s1-p1")["plugged"] is True
    assert neighbor_id(snapshot, "s1-p1") is None
    assert neighbor_id(snapshot, "s2-p1") is None
    # Unplugging wiped the old entry outright; nothing stale is resurrected.
    assert port_state(snapshot, "s1-p1")["neighbor"] is None

    clock.advance(400)  # t=2000, next whole second
    snapshot = engine.snapshot()
    assert neighbor_id(snapshot, "s1-p1") == "s2-p1"
    assert neighbor_id(snapshot, "s2-p1") == "s1-p1"
    assert port_state(snapshot, "s1-p1")["neighbor"]["last_rx_clock_ms"] == 2000


def test_pause_exactly_on_a_second_still_settles_that_second_first() -> None:
    engine, clock = make_engine()
    clock.advance(1000)
    engine.snapshot()
    # Jump to the next second without letting the engine settle it, then pause
    # the transmitter at exactly t=2000.
    clock.value = engine._start_ms + 2000
    snapshot = engine.set_port_tx("s2-p2", False)
    # The advertisement at exactly 2000 happened before the pause took effect.
    assert port_state(snapshot, "s3-p1")["neighbor"]["last_rx_clock_ms"] == 2000
    assert snapshot["lldp"]["last_settled_tick"] == 2

    # It therefore expires at 5000, not at 4000.
    clock.value = engine._start_ms + 4999
    assert neighbor_id(engine.snapshot(), "s3-p1") == "s2-p2"
    clock.value = engine._start_ms + 5000
    assert neighbor_id(engine.snapshot(), "s3-p1") is None


def test_plug_exactly_on_a_second_does_not_count_that_second() -> None:
    engine, clock = make_engine()
    clock.advance(1000)
    engine.snapshot()

    clock.value = engine._start_ms + 1500
    engine.unplug("l12")

    # Replug exactly at t=2000 with the background not yet having settled 2000.
    clock.value = engine._start_ms + 2000
    snapshot = engine.plug("l12")
    assert snapshot["lldp"]["last_settled_tick"] == 2
    # At 2000 the port was still unplugged, so no advertisement was produced.
    assert neighbor_id(snapshot, "s1-p1") is None
    assert neighbor_id(snapshot, "s2-p1") is None

    clock.value = engine._start_ms + 2000
    assert neighbor_id(engine.snapshot(), "s1-p1") is None
    clock.value = engine._start_ms + 3000
    snapshot = engine.snapshot()
    assert port_state(snapshot, "s1-p1")["neighbor"]["last_rx_clock_ms"] == 3000


def test_late_background_settles_each_missed_second_with_historical_wiring() -> None:
    engine, clock = make_engine()
    clock.advance(1000)  # tick 1: everything wired
    engine.snapshot()

    clock.advance(500)  # t=1500: unplug L12
    engine.unplug("l12")

    # The scheduler was late: jump straight to t=4500 and settle in one go.
    clock.value = engine._start_ms + 4500
    snapshot = engine.snapshot()
    assert snapshot["lldp"]["last_settled_tick"] == 4
    # No phantom advertisements from the unplugged L12 during 2 s and 3 s.
    assert neighbor_id(snapshot, "s1-p1") is None
    assert neighbor_id(snapshot, "s2-p1") is None
    # Other links were wired the whole time and refreshed every second.
    assert neighbor_id(snapshot, "s2-p2") == "s3-p1"
    assert port_state(snapshot, "s2-p2")["neighbor"]["last_rx_clock_ms"] == 4000
    assert neighbor_id(snapshot, "s4-p2") == "s1-p2"
    assert port_state(snapshot, "s4-p2")["neighbor"]["last_rx_clock_ms"] == 4000

    # Replug at 4500; the missed ticks are already settled historically.
    engine.plug("l12")
    clock.value = engine._start_ms + 5000
    snapshot = engine.snapshot()
    assert neighbor_id(snapshot, "s1-p1") == "s2-p1"
    assert port_state(snapshot, "s1-p1")["neighbor"]["last_rx_clock_ms"] == 5000


def test_fast_actions_during_late_background_are_ordered_per_second() -> None:
    engine, clock = make_engine()
    clock.advance(1000)
    engine.snapshot()

    # Background asleep until 3000 but the actions themselves happened at
    # 1500 (unplug) and 2500 (plug).  Settle only when the state is requested.
    clock.value = engine._start_ms + 1500
    engine.unplug("l12")
    clock.value = engine._start_ms + 2500
    engine.plug("l12")

    clock.value = engine._start_ms + 3000
    snapshot = engine.snapshot()
    # Tick 2000 saw the cable unplugged; tick 3000 saw it plugged again.
    assert port_state(snapshot, "s1-p1")["neighbor"]["last_rx_clock_ms"] == 3000
    assert port_state(snapshot, "s2-p1")["neighbor"]["last_rx_clock_ms"] == 3000


def test_very_late_background_skips_unreachable_ticks_but_keeps_current_state() -> None:
    engine, clock = make_engine()
    clock.advance(1000)
    engine.snapshot()

    # The scheduler slept for an hour.  It must not iterate 3600 ticks and
    # still must show the neighbours re-advertised at the latest second.
    clock.advance(3_600_000)
    snapshot = engine.snapshot()
    assert snapshot["lldp"]["last_settled_tick"] == 3601
    for port in snapshot["ports"]:
        assert port["neighbor"] is not None, port["id"]
        assert port["neighbor"]["last_rx_clock_ms"] == 3_601_000
        assert port["neighbor"]["remaining_ms"] == 3000

    # Unplugging near the end is still honoured by the most recent ticks.
    clock.advance(500)
    engine.unplug("l12")
    clock.advance(2000)
    snapshot = engine.snapshot()
    assert port_state(snapshot, "s1-p1")["neighbor"] is None
    assert port_state(snapshot, "s2-p1")["neighbor"] is None
    assert neighbor_id(snapshot, "s2-p2") == "s3-p1"


def test_reset_clears_neighbours_and_restores_transmission() -> None:
    engine, clock = make_engine()
    clock.advance(1000)
    engine.snapshot()
    engine.set_port_tx("s1-p1", False)
    engine.set_port_tx_all(False)
    engine.unplug("l12")

    clock.advance(2000)
    snapshot = engine.reset()
    assert snapshot["clock_ms"] == 0
    assert snapshot["lldp"]["last_settled_tick"] == 0
    for port in snapshot["ports"]:
        assert port["neighbor"] is None
        assert port["tx_enabled"] is True
        assert port["plugged"] is True
    assert all(link["plugged"] for link in snapshot["links"])

    clock.advance(1000)
    snapshot = engine.snapshot()
    assert all(port["neighbor"] is not None for port in snapshot["ports"])


def test_unknown_port_raises() -> None:
    engine, _ = make_engine()
    with pytest.raises(KeyError):
        engine.set_port_tx("nope-p1", False)
