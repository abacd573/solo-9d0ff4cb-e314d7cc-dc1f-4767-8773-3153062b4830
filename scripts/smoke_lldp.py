#!/usr/bin/env python3
"""Live HTTP smoke test for the per-port LLDP neighbour table.

Covers the two scenarios called out for delivery:

1. pausing one end of a cable: the peer's entry survives less than 3 s of
   silence, then expires while the paused port keeps receiving;
2. fast unplug/plug: both ends clear immediately and only reappear from the
   first whole second after the cable went back in.

The engine-level tests additionally starve the timer thread and verify that
every missed whole second is settled with the wiring state that existed at
that second (``tests/test_lldp.py``).

Run against a live server (``docker compose up -d`` or ``python wsgi.py``)::

    python scripts/smoke_lldp.py
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Callable

BASE_URL = os.environ.get("BASE_URL", "http://127.0.0.1:5000").rstrip("/")
FAILURES: list[str] = []


def request(method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        BASE_URL + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=5) as response:
        return json.loads(response.read().decode("utf-8"))


def wait_ready(timeout: float = 10.0) -> None:
    deadline = time.time() + timeout
    last_error: Exception | None = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(BASE_URL + "/healthz", timeout=2) as response:
                if response.status == 200:
                    return
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            time.sleep(0.15)
    raise RuntimeError(f"server did not become ready: {last_error!r}")


def drain(seconds: float) -> None:
    """Poll the state so the server settles everything up to now."""

    deadline = time.time() + seconds
    while time.time() < deadline:
        request("GET", "/api/state")
        time.sleep(0.1)


def port(data: dict[str, Any], port_id: str) -> dict[str, Any]:
    return next(item for item in data["ports"] if item["id"] == port_id)


def neighbor_port(data: dict[str, Any], port_id: str) -> str | None:
    neighbor = port(data, port_id)["neighbor"]
    return None if neighbor is None else neighbor["port_id"]


def check(condition: bool, label: str, detail: Any = None) -> None:
    if condition:
        print(f"  ok - {label}")
    else:
        FAILURES.append(label)
        print(f"  FAIL - {label}" + (f": {detail!r}" if detail is not None else ""))


def wait_until(predicate: Callable[[dict[str, Any]], bool], timeout: float) -> dict[str, Any]:
    deadline = time.time() + timeout
    last: dict[str, Any] = request("GET", "/api/state")
    while time.time() < deadline:
        last = request("GET", "/api/state")
        if predicate(last):
            return last
        time.sleep(0.05)
    return last


def main() -> int:
    wait_ready()
    request("POST", "/api/reset")

    print("1) 第 1 秒才出现通告，阻塞的 L41 两端也互相发现")
    first = wait_until(lambda d: all(p["neighbor"] for p in d["ports"]), timeout=5)
    check(all(p["neighbor"] for p in first["ports"]), "all 8 ports discovered a neighbour")
    check(first["lldp"]["last_settled_tick"] >= 1, "first tick settled at 1 s", first["lldp"])
    s1p2 = port(first, "s1-p2")["neighbor"]
    check(s1p2["switch_id"] == "s4" and s1p2["port_name"] == "P2", "blocked L41 shows S4/P2", s1p2)
    check(
        neighbor_port(first, "s4-p2") == "s1-p2",
        "blocked L41 shows S1/P2 from the far end",
    )

    print("2) 单端停发：对端在 3 秒内过期，停发端照常接收")
    request("POST", "/api/ports/s2-p2/tx", {"enabled": False})
    paused = request("GET", "/api/state")
    check(port(paused, "s2-p2")["tx_enabled"] is False, "s2-p2 transmit paused")
    check(port(paused, "s2-p2")["neighbor"] is not None, "paused s2-p2 still receives")

    last_rx = port(paused, "s3-p1")["neighbor"]["last_rx_clock_ms"]
    expired = wait_until(lambda d: port(d, "s3-p1")["neighbor"] is None, timeout=6)
    check(port(expired, "s3-p1")["neighbor"] is None, "s3-p1 neighbour expired")
    gap_ms = expired["clock_ms"] - last_rx
    check(2500 <= gap_ms <= 4500, f"s3-p1 expired ~3 s after the last advertisement ({gap_ms} ms)")
    check(port(expired, "s2-p2")["neighbor"] is not None, "paused s2-p2 kept a live neighbour")
    check(
        port(expired, "s2-p2")["neighbor"]["last_rx_clock_ms"] >= last_rx,
        "paused s2-p2 received fresh advertisements after pausing",
        port(expired, "s2-p2")["neighbor"],
    )
    for other in ("s1-p1", "s2-p1", "s3-p2", "s4-p1", "s4-p2", "s1-p2"):
        check(neighbor_port(expired, other) is not None, f"unrelated port {other} unaffected")

    print("3) 恢复发送：下一个整秒重新发现")
    request("POST", "/api/ports/s2-p2/tx", {"enabled": True})
    resumed = wait_until(lambda d: port(d, "s3-p1")["neighbor"] is not None, timeout=3)
    check(port(resumed, "s3-p1")["neighbor"] is not None, "s3-p1 rediscovered after resume")
    check(
        port(resumed, "s3-p1")["neighbor"]["last_rx_clock_ms"] % 1000 == 0,
        "advertisements land on whole seconds",
        port(resumed, "s3-p1")["neighbor"],
    )

    print("4) 拔线立即清空两端，插回后等新通告")
    request("POST", "/api/links/l12/unplug")
    unplugged = request("GET", "/api/state")
    check(neighbor_port(unplugged, "s1-p1") is None, "s1-p1 cleared instantly on unplug")
    check(neighbor_port(unplugged, "s2-p1") is None, "s2-p1 cleared instantly on unplug")
    request("POST", "/api/links/l12/plug")
    replugged = request("GET", "/api/state")
    check(neighbor_port(replugged, "s1-p1") is None, "s1-p1 waits for a fresh advertisement")
    replug_clock = replugged["clock_ms"]
    refound = wait_until(lambda d: port(d, "s1-p1")["neighbor"] is not None, timeout=3)
    found_clock = port(refound, "s1-p1")["neighbor"]["last_rx_clock_ms"]
    check(found_clock >= replug_clock, "neighbour only after the replug moment", (replug_clock, found_clock))

    print("5) 快速拔插：拔线立即清空，插回后只在下一个整秒重新出现")
    request("POST", "/api/reset")
    wait_until(lambda d: all(p["neighbor"] for p in d["ports"]), timeout=5)
    request("POST", "/api/links/l34/unplug")
    cleared = request("GET", "/api/state")
    check(neighbor_port(cleared, "s3-p2") is None, "unplug cleared s3-p2 immediately")
    check(neighbor_port(cleared, "s4-p1") is None, "unplug cleared s4-p1 immediately")
    request("POST", "/api/links/l34/plug")
    replug_clock = request("GET", "/api/state")["clock_ms"]
    late = wait_until(lambda d: neighbor_port(d, "s3-p2") is not None, timeout=3)
    check(neighbor_port(late, "s3-p2") == "s4-p1", "replugged s3-p2 rediscovered its peer")
    last_tick = port(late, "s3-p2")["neighbor"]["last_rx_clock_ms"]
    check(last_tick % 1000 == 0, "rediscovery lands on a whole second", last_tick)
    check(last_tick >= replug_clock, "rediscovery only after the replug moment", (replug_clock, last_tick))

    print("6) 重置：清空记录、全部恢复发送、演练时钟归零")
    request("POST", "/api/ports/tx", {"enabled": False})
    request("POST", "/api/links/l23/unplug")
    reset = request("POST", "/api/reset")
    check(reset["clock_ms"] == 0, "drill clock reset to 0", reset["clock_ms"])
    check(reset["lldp"]["last_settled_tick"] == 0, "LLDP tick counter reset")
    check(all(p["neighbor"] is None for p in reset["ports"]), "all neighbour entries cleared")
    check(all(p["tx_enabled"] for p in reset["ports"]), "all ports transmit again")
    check(all(link["plugged"] for link in reset["links"]), "all cables plugged again")
    rediscovered = wait_until(lambda d: all(p["neighbor"] for p in d["ports"]), timeout=5)
    check(all(p["neighbor"] for p in rediscovered["ports"]), "neighbours return from 1 s after reset")

    if FAILURES:
        print(f"\nLLDP LIVE SMOKE FAIL: {len(FAILURES)} check(s) failed: {FAILURES}", file=sys.stderr)
        return 1
    print("\nLLDP LIVE SMOKE PASS")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (urllib.error.URLError, TimeoutError) as exc:
        print(f"LLDP LIVE SMOKE FAIL: {exc}", file=sys.stderr)
        raise SystemExit(1)
