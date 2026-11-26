"""Loop-safe state machine for the four-switch ring drill.

The module is intentionally independent of Flask so the timing and failover
logic can be tested with a fake clock.
"""

from __future__ import annotations

import itertools
import threading
import time
from collections import defaultdict, deque
from typing import Any, Callable, Optional


def wall_clock_ms() -> int:
    """Monotonic clock used by the running web application."""

    return int(time.monotonic() * 1000)


class NetworkEngine:
    """In-memory simulation engine.

    Link state is one of:

    * ``forwarding`` - physically inserted and currently forwarding broadcasts;
    * ``blocked``    - inserted, but held discarding to prevent a ring loop;
    * ``down``       - unplugged, so forwarding stops immediately.

    Scheduled commands are never rewritten or cancelled when the operator makes
    another plug/unplug action.  They receive an execution attempt at their
    original deadline.  Before an ``open`` command is allowed to make a link
    forward, the engine checks that adding it cannot create a cycle.  This is
    the final loop-prevention guard for stale commands.
    """

    SWITCHES: list[dict[str, str]] = [
        {"id": "s1", "name": "交换机 1", "short": "SW1"},
        {"id": "s2", "name": "交换机 2", "short": "SW2"},
        {"id": "s3", "name": "交换机 3", "short": "SW3"},
        {"id": "s4", "name": "交换机 4", "short": "SW4"},
    ]

    DEFAULT_LINKS: list[tuple[str, str, str]] = [
        ("l12", "s1", "s2"),
        ("l23", "s2", "s3"),
        ("l34", "s3", "s4"),
        ("l41", "s4", "s1"),
    ]

    # Each physical cable ends in one port on each switch.  Ports are numbered
    # independently per switch, so every switch exposes P1 and P2.
    # (port_id, switch_id, port_no, link_id, peer_port_id)
    DEFAULT_PORTS: list[tuple[str, str, int, str, str]] = [
        ("s1-p1", "s1", 1, "l12", "s2-p1"),
        ("s2-p1", "s2", 1, "l12", "s1-p1"),
        ("s2-p2", "s2", 2, "l23", "s3-p1"),
        ("s3-p1", "s3", 1, "l23", "s2-p2"),
        ("s3-p2", "s3", 2, "l34", "s4-p1"),
        ("s4-p1", "s4", 1, "l34", "s3-p2"),
        ("s4-p2", "s4", 2, "l41", "s1-p2"),
        ("s1-p2", "s1", 2, "l41", "s4-p2"),
    ]

    LLDP_INTERVAL_MS = 1000
    LLDP_TTL_MS = 3000

    def __init__(self, now_func: Callable[[], int] = wall_clock_ms) -> None:
        self._lock = threading.RLock()
        self._now_func = now_func
        self._start_ms = now_func()
        self._id_counter = itertools.count(1)
        self._scheduler_stop = threading.Event()
        self._scheduler_thread: Optional[threading.Thread] = None
        self.reset()

    # ------------------------------------------------------------------ setup

    def reset(self) -> dict[str, Any]:
        """Restore the healthy ring with L41 as the blocked backup link."""

        with self._lock:
            self._start_ms = self._now_func()
            self._id_counter = itertools.count(1)
            self.links: list[dict[str, Any]] = []
            for index, (link_id, source, target) in enumerate(self.DEFAULT_LINKS):
                self.links.append(
                    {
                        "id": link_id,
                        "name": link_id.upper(),
                        "source": source,
                        "target": target,
                        "designated_backup": link_id == "l41",
                        "plugged": True,
                        "state": "blocked" if link_id == "l41" else "forwarding",
                        "open_delay_ms": 1500,
                        "block_delay_ms": 1000,
                        "last_changed_clock_ms": 0,
                    }
                )
            self.ports: list[dict[str, Any]] = []
            for port_id, switch_id, port_no, link_id, peer_port_id in self.DEFAULT_PORTS:
                self.ports.append(
                    {
                        "id": port_id,
                        "switch_id": switch_id,
                        "switch_name": self._switch_name_locked(switch_id),
                        "port_no": port_no,
                        "name": f"P{port_no}",
                        "link_id": link_id,
                        "peer_port_id": peer_port_id,
                        "plugged": True,
                        "tx_enabled": True,
                        "neighbor": None,
                        "last_rx_clock_ms": None,
                    }
                )
            self._port_history: dict[str, list[dict[str, Any]]] = {}
            for port in self.ports:
                self._port_history[port["id"]] = [
                    {"clock_ms": 0, "plugged": True, "tx_enabled": True}
                ]
            # Number of whole-second LLDP ticks already settled.  Tick ``n``
            # happens at drill time ``n * 1000`` ms; the first is 1 s.
            self._lldp_last_tick = 0
            self.commands: list[dict[str, Any]] = []
            self.events: list[dict[str, Any]] = []
            self.last_probe: Optional[dict[str, Any]] = None
            self._log_locked("reset", "演练已重置：三条常用链路转发，L41 作为备用链路保持阻塞。")
            return self.snapshot_locked()

    def start_scheduler(self) -> None:
        """Start the daemon thread which executes due commands in real time."""

        if self._scheduler_thread and self._scheduler_thread.is_alive():
            return
        self._scheduler_stop = threading.Event()

        def run() -> None:
            while not self._scheduler_stop.wait(0.05):
                try:
                    self.process_due_commands()
                except Exception as exc:  # pragma: no cover - defensive runtime log
                    # The scheduler must never die because of one bad command.
                    with self._lock:
                        self._log_locked("scheduler-error", f"调度器处理异常：{exc!r}")

        thread = threading.Thread(target=run, name="ring-engine-scheduler", daemon=True)
        self._scheduler_thread = thread
        thread.start()

    def stop_scheduler(self) -> None:
        self._scheduler_stop.set()
        thread = self._scheduler_thread
        if thread and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        self._scheduler_thread = None

    # ------------------------------------------------------------- utilities

    def _clock_ms_locked(self) -> int:
        return max(0, int(self._now_func()) - int(self._start_ms))

    def _new_id_locked(self, prefix: str) -> str:
        return f"{prefix}{next(self._id_counter)}"

    def _link_locked(self, link_id: str) -> dict[str, Any]:
        for link in self.links:
            if link["id"] == link_id:
                return link
        raise KeyError(f"未知链路：{link_id}")

    def _port_locked(self, port_id: str) -> dict[str, Any]:
        for port in self.ports:
            if port["id"] == port_id:
                return port
        raise KeyError(f"未知端口：{port_id}")

    def _ports_of_link_locked(self, link_id: str) -> list[dict[str, Any]]:
        return [port for port in self.ports if port["link_id"] == link_id]

    def _record_port_state_locked(self, port: dict[str, Any], clock_ms: int) -> None:
        """Append a state transition for late LLDP tick reconstruction.

        Ticks use the wiring and transmit state *at the whole second itself*.
        Keeping that timeline means a scheduler which wakes up late can still
        settle every missed second with the state that existed back then.
        """

        history = self._port_history.setdefault(port["id"], [])
        entry = {
            "clock_ms": int(clock_ms),
            "plugged": bool(port["plugged"]),
            "tx_enabled": bool(port["tx_enabled"]),
        }
        if history:
            last = history[-1]
            if (
                last["clock_ms"] == entry["clock_ms"]
                and last["plugged"] == entry["plugged"]
                and last["tx_enabled"] == entry["tx_enabled"]
            ):
                return
        history.append(entry)

    def _port_state_at_locked(self, port: dict[str, Any], tick_ms: int) -> tuple[bool, bool]:
        """Return ``(plugged, tx_enabled)`` strictly before ``tick_ms``.

        Actions recorded at exactly the tick instant are settled after that
        second's advertisements, so their effect starts with the next tick.
        """

        history = self._port_history.get(port["id"], [])
        plugged, tx_enabled = True, True
        for entry in history:
            if entry["clock_ms"] >= tick_ms:
                break
            plugged = entry["plugged"]
            tx_enabled = entry["tx_enabled"]
        return plugged, tx_enabled

    # ------------------------------------------------------------------ LLDP

    def _settle_lldp_locked(self) -> None:
        """Settle every whole-second LLDP tick that is now due."""

        now_clock = self._clock_ms_locked()
        interval = self.LLDP_INTERVAL_MS
        target_tick = now_clock // interval
        if target_tick <= self._lldp_last_tick:
            return

        # If the scheduler slept through more than a full TTL, every neighbour
        # recorded before the visible window has already expired.  Skip those
        # unreachable ticks instead of looping over them one by one.
        ttl_ticks = self.LLDP_TTL_MS // interval
        if target_tick - self._lldp_last_tick > ttl_ticks + 1:
            for port in self.ports:
                port["neighbor"] = None
                port["last_rx_clock_ms"] = None
            self._lldp_last_tick = target_tick - (ttl_ticks + 1)

        while self._lldp_last_tick < target_tick:
            tick_ms = (self._lldp_last_tick + 1) * interval
            self._lldp_tick_locked(tick_ms)
            self._lldp_last_tick += 1
        self._prune_port_history_locked()

    def _prune_port_history_locked(self) -> None:
        """Drop transitions that no future tick can need any more."""

        horizon = self._lldp_last_tick * self.LLDP_INTERVAL_MS
        for port_id, history in self._port_history.items():
            if len(history) <= 1:
                continue
            keep_from = 0
            for index, entry in enumerate(history):
                if entry["clock_ms"] < horizon:
                    keep_from = index
                else:
                    break
            if keep_from > 0:
                self._port_history[port_id] = history[keep_from:]

    def _lldp_tick_locked(self, tick_ms: int) -> None:
        """One LLDP advertisement round at drill time ``tick_ms``.

        Every wired port transmits to its direct peer when its own transmit
        switch is enabled at that instant.  Link forwarding state is
        irrelevant: blocked ports still advertise and receive.  Advertisements
        are settled before this instant's wiring/transmit changes take effect,
        which is what makes a plug or a TX toggle exactly on the second keep
        that second's advertisement.
        """

        for port in self.ports:
            plugged, tx_enabled = self._port_state_at_locked(port, tick_ms)
            if not plugged or not tx_enabled:
                continue
            try:
                peer = self._port_locked(port["peer_port_id"])
            except KeyError:  # pragma: no cover - topology is static
                continue
            peer_plugged, _peer_tx = self._port_state_at_locked(peer, tick_ms)
            if not peer_plugged:
                continue
            peer["neighbor"] = {
                "switch_id": port["switch_id"],
                "switch_name": port["switch_name"],
                "port_id": port["id"],
                "port_no": port["port_no"],
                "port_name": port["name"],
                "link_id": port["link_id"],
            }
            peer["last_rx_clock_ms"] = tick_ms

        # Advertisement delivery above renewed the TTL first; anything whose
        # newest advertisement is a full TTL old expires at this tick.
        for port in self.ports:
            last_rx = port.get("last_rx_clock_ms")
            if port.get("neighbor") and last_rx is not None and int(last_rx) + self.LLDP_TTL_MS <= tick_ms:
                port["neighbor"] = None
                port["last_rx_clock_ms"] = None

    def port_neighbor_locked(self, port: dict[str, Any], now_clock: int) -> Optional[dict[str, Any]]:
        neighbor = port.get("neighbor")
        if not neighbor:
            return None
        last_rx = port.get("last_rx_clock_ms")
        if last_rx is None:  # pragma: no cover - defensive
            return None
        expires_at = int(last_rx) + self.LLDP_TTL_MS
        remaining = max(0, expires_at - now_clock)
        return {
            **neighbor,
            "last_rx_clock_ms": int(last_rx),
            "expires_at_clock_ms": expires_at,
            "remaining_ms": remaining,
            # Between two ticks the TTL can reach zero before the next whole
            # second physically clears the entry; the page renders it as
            # expired meanwhile.
            "expired": remaining <= 0,
        }

    def set_port_tx(self, port_id: str, enabled: bool) -> dict[str, Any]:
        """Pause or resume LLDP transmission on one single port."""

        with self._lock:
            self.process_due_commands()
            port = self._port_locked(port_id)
            now_clock = self._clock_ms_locked()
            if bool(port["tx_enabled"]) == bool(enabled):
                self._log_locked(
                    "lldp-tx",
                    f"{port['switch_name']} {port['name']} 的 LLDP 发送本来"
                    f"{'已开启' if enabled else '已暂停'}。",
                )
            else:
                port["tx_enabled"] = bool(enabled)
                self._record_port_state_locked(port, now_clock)
                self._log_locked(
                    "lldp-tx",
                    f"{port['switch_name']} {port['name']} 的 LLDP 发送已"
                    f"{'恢复' if enabled else '暂停'}；接收不受影响。",
                )
            return self.snapshot_locked()

    def set_port_tx_all(self, enabled: bool) -> dict[str, Any]:
        with self._lock:
            self.process_due_commands()
            now_clock = self._clock_ms_locked()
            for port in self.ports:
                port["tx_enabled"] = bool(enabled)
                self._record_port_state_locked(port, now_clock)
            self._log_locked(
                "lldp-tx", f"全部端口的 LLDP 发送已{'恢复' if enabled else '暂停'}。"
            )
            return self.snapshot_locked()

    def _switch_name_locked(self, switch_id: str) -> str:
        for switch in self.SWITCHES:
            if switch["id"] == switch_id:
                return switch["name"]
        return switch_id

    def _link_name_locked(self, link_id: str) -> str:
        try:
            return self._link_locked(link_id)["name"]
        except KeyError:
            return link_id.upper()

    def _log_locked(self, kind: str, message: str) -> None:
        event = {
            "id": self._new_id_locked("e"),
            "at_clock_ms": self._clock_ms_locked(),
            "kind": kind,
            "message": message,
        }
        self.events.append(event)
        # Keep the in-memory page responsive for a long drill.
        if len(self.events) > 300:
            self.events = self.events[-300:]

    @staticmethod
    def _union_find(nodes: list[str]) -> tuple[dict[str, str], Callable[[str], str], Callable[[str, str], bool]]:
        parent = {node: node for node in nodes}

        def find(node: str) -> str:
            root = node
            while parent[root] != root:
                root = parent[root]
            while parent[node] != node:
                nxt = parent[node]
                parent[node] = root
                node = nxt
            return root

        def union(a: str, b: str) -> bool:
            """Union; return False when a and b were already connected."""

            ra, rb = find(a), find(b)
            if ra == rb:
                return False
            parent[rb] = ra
            return True

        return parent, find, union

    def _cycle_checker_locked(self) -> tuple[Callable[[str], str], Callable[[str, str], bool]]:
        _, find, union = self._union_find([s["id"] for s in self.SWITCHES])
        for link in self.links:
            if link["state"] == "forwarding":
                union(link["source"], link["target"])
        return find, union

    def creates_cycle(self, candidate_link_id: str) -> bool:
        """Public loop check used by tests and API diagnostics."""

        with self._lock:
            link = self._link_locked(candidate_link_id)
            find, _ = self._cycle_checker_locked()
            return find(link["source"]) == find(link["target"])

    def topology_locked(self) -> dict[str, Any]:
        find, _ = self._cycle_checker_locked()
        groups: dict[str, list[str]] = defaultdict(list)
        for switch in self.SWITCHES:
            groups[find(switch["id"])].append(switch["id"])
        forwarding = [link["id"] for link in self.links if link["state"] == "forwarding"]
        return {
            "forwarding_link_ids": forwarding,
            "loop_free": not self._current_forwarding_graph_has_cycle_locked(),
            "components": list(groups.values()),
        }

    def _current_forwarding_graph_has_cycle_locked(self) -> bool:
        _, _, union = self._union_find([s["id"] for s in self.SWITCHES])
        for link in self.links:
            if link["state"] != "forwarding":
                continue
            if not union(link["source"], link["target"]):
                return True
        return False

    def _pending_command_for_link_locked(self, link_id: str) -> Optional[dict[str, Any]]:
        for command in self.commands:
            if command["status"] == "pending" and command["link_id"] == link_id:
                return command
        return None

    def _open_conflicts_with_pending_commands_locked(self, candidate_id: str) -> bool:
        """Check whether candidate plus pending opens would close a ring.

        This conservative planner avoids issuing a second open that is expected
        to lose the race with an already-scheduled failover command.  The
        execution-time cycle check remains authoritative.
        """

        _, _, union = self._union_find([s["id"] for s in self.SWITCHES])

        for link in self.links:
            if link["state"] == "forwarding":
                union(link["source"], link["target"])

        for command in self.commands:
            if command["status"] != "pending" or command["action"] != "open":
                continue
            link = self._link_locked(command["link_id"])
            if not link["plugged"]:
                continue
            if not union(link["source"], link["target"]):
                return True

        candidate = self._link_locked(candidate_id)
        return not union(candidate["source"], candidate["target"])

    # ------------------------------------------------------------- commands

    def _issue_command_locked(
        self,
        link_id: str,
        action: str,
        delay_ms: int,
        reason: str = "",
    ) -> dict[str, Any]:
        now_clock = self._clock_ms_locked()
        command = {
            "id": self._new_id_locked("c"),
            "link_id": link_id,
            "action": action,
            "status": "pending",
            "issued_at_clock_ms": now_clock,
            "execute_at_clock_ms": now_clock + max(0, int(delay_ms)),
            "delay_ms": max(0, int(delay_ms)),
            "result": None,
            "reason": reason,
            "executed_at_clock_ms": None,
        }
        self.commands.append(command)
        if len(self.commands) > 500:
            self.commands = self.commands[-500:]
        action_text = "开通转发" if action == "open" else "阻塞"
        execute_at = command["execute_at_clock_ms"]
        self._log_locked(
            "command-issued",
            f"{self._link_name_locked(link_id)} 已下发{action_text}命令，"
            f"将在演练时刻 {execute_at} ms 按原定时限生效。{reason}",
        )
        return command

    def process_due_commands(self) -> list[dict[str, Any]]:
        """Execute all commands whose original deadline has arrived."""

        executed: list[dict[str, Any]] = []
        with self._lock:
            self._settle_lldp_locked()
            while True:
                now_clock = self._clock_ms_locked()
                due = [
                    command
                    for command in self.commands
                    if command["status"] == "pending"
                    and command["execute_at_clock_ms"] <= now_clock
                ]
                if not due:
                    break
                due.sort(key=lambda item: (item["execute_at_clock_ms"], item["id"]))
                for command in due:
                    if command["status"] != "pending":
                        continue
                    self._execute_command_locked(command)
                    executed.append(command)
                self._reconcile_locked()
        return executed

    def _execute_command_locked(self, command: dict[str, Any]) -> None:
        now_clock = self._clock_ms_locked()
        command["status"] = "executed"
        command["executed_at_clock_ms"] = now_clock
        link = self._link_locked(command["link_id"])
        link_name = link["name"]

        if command["action"] == "block":
            if not link["plugged"]:
                link["state"] = "down"
                command["result"] = "down"
                message = f"{link_name} 的原定阻塞命令已到期；链路已拔出，实际保持 Down。"
            elif link["state"] == "forwarding":
                link["state"] = "blocked"
                link["last_changed_clock_ms"] = now_clock
                command["result"] = "blocked"
                message = f"{link_name} 的阻塞命令按原定时刻生效，现已阻塞，不再转发广播。"
            else:
                command["result"] = "already_blocked"
                message = f"{link_name} 的原定阻塞命令已到期；链路此前已处于阻塞状态。"
            self._log_locked("command-executed", message)
            return

        # action == open
        if not link["plugged"]:
            link["state"] = "down"
            command["result"] = "down"
            message = f"{link_name} 的原定开通命令已到期；但链路仍拔出，实际不能转发。"
        elif self.creates_cycle(link["id"]):
            # Highest-priority invariant: a stale command must never create a
            # Layer-2 forwarding loop.
            link["state"] = "blocked"
            link["last_changed_clock_ms"] = now_clock
            command["result"] = "safety_blocked"
            message = (
                f"{link_name} 的原定开通命令已按时到期，但开通会形成转发环路；"
                "环路保护立即将其保持在阻塞状态，并等待安全倒换。"
            )
        else:
            link["state"] = "forwarding"
            link["last_changed_clock_ms"] = now_clock
            command["result"] = "forwarding"
            message = f"{link_name} 的开通命令按原定时刻生效，现已实际转发。"
        self._log_locked("command-executed", message)

    # -------------------------------------------------------- reconciliation

    def _target_states_locked(self) -> dict[str, str]:
        """Return final desired states for the current physical topology.

        A four-link ring has one cycle.  When every cable is present, the
        designated backup must be the blocked edge.  If at least one cable is
        absent, the cycle is already broken, so every present link may forward.
        """

        all_plugged = all(link["plugged"] for link in self.links)
        target: dict[str, str] = {}
        for link in self.links:
            if not link["plugged"]:
                target[link["id"]] = "down"
            elif all_plugged:
                target[link["id"]] = "blocked" if link["designated_backup"] else "forwarding"
            else:
                target[link["id"]] = "forwarding"
        return target

    def _reconcile_locked(self) -> None:
        target = self._target_states_locked()

        # Block first.  This is the break-before-make part of switchback and
        # prevents a temporary ring loop.
        for link in self.links:
            if not link["plugged"]:
                continue
            if target[link["id"]] != "blocked" or link["state"] != "forwarding":
                continue
            if self._pending_command_for_link_locked(link["id"]) is not None:
                continue
            self._issue_command_locked(
                link["id"],
                "block",
                link["block_delay_ms"],
                "先阻塞备用/旧路径，再安全开通原线路。",
            )

        # Open only when the edge is safe in the current forwarding graph and
        # is not expected to conflict with an already-issued open command.
        for link in self.links:
            if not link["plugged"]:
                continue
            if target[link["id"]] != "forwarding" or link["state"] != "blocked":
                continue
            if self._pending_command_for_link_locked(link["id"]) is not None:
                continue
            if self.creates_cycle(link["id"]):
                continue
            if self._open_conflicts_with_pending_commands_locked(link["id"]):
                continue
            reason = "常用链路失联，启用可用备用链路。" if link["designated_backup"] else "安全条件已满足，恢复常用链路转发。"
            self._issue_command_locked(link["id"], "open", link["open_delay_ms"], reason)

    # -------------------------------------------------------------- actions

    def set_plugged(self, link_id: str, plugged: bool) -> dict[str, Any]:
        with self._lock:
            self.process_due_commands()
            link = self._link_locked(link_id)
            now_clock = self._clock_ms_locked()
            link_ports = self._ports_of_link_locked(link_id)

            if plugged and link["plugged"]:
                self._log_locked("noop", f"{link['name']} 本来就已插好。")
            elif not plugged and not link["plugged"]:
                self._log_locked("noop", f"{link['name']} 本来就已拔出。")
            elif not plugged:
                link["plugged"] = False
                link["state"] = "down"
                link["last_changed_clock_ms"] = now_clock
                for port in link_ports:
                    port["plugged"] = False
                    # Unplugging wipes both ends of the neighbour table at once;
                    # nothing is shown again until a fresh advertisement arrives.
                    port["neighbor"] = None
                    port["last_rx_clock_ms"] = None
                    self._record_port_state_locked(port, now_clock)
                pending = [
                    c for c in self.commands if c["status"] == "pending" and c["link_id"] == link_id
                ]
                note = f" 该链路上 {len(pending)} 条已下发命令不会取消，仍按原定时限尝试。" if pending else ""
                self._log_locked(
                    "unplug",
                    f"{link['name']} 拔线：立即停止转发，两端端口的 LLDP 邻居立即清空。{note}",
                )
            else:
                link["plugged"] = True
                link["state"] = "blocked"
                link["last_changed_clock_ms"] = now_clock
                for port in link_ports:
                    port["plugged"] = True
                    # Nothing is shown again until a fresh advertisement.
                    port["neighbor"] = None
                    port["last_rx_clock_ms"] = None
                    self._record_port_state_locked(port, now_clock)
                pending = [
                    c for c in self.commands if c["status"] == "pending" and c["link_id"] == link_id
                ]
                note = f" 已有 {len(pending)} 条命令保持原定时限，不重新计时。" if pending else ""
                self._log_locked(
                    "plug",
                    f"{link['name']} 插回：物理已连接，但先保持阻塞；"
                    f"两端端口等下一个整秒的新 LLDP 通告再显示邻居。{note}",
                )

            self._reconcile_locked()
            self._process_due_without_lock_needed()
            self._settle_lldp_locked()
            return self.snapshot_locked()

    def _process_due_without_lock_needed(self) -> None:
        # The public method acquires RLock, which the current thread may re-enter.
        self.process_due_commands()

    def unplug(self, link_id: str) -> dict[str, Any]:
        return self.set_plugged(link_id, False)

    def plug(self, link_id: str) -> dict[str, Any]:
        return self.set_plugged(link_id, True)

    def set_delays(
        self,
        link_id: str,
        open_delay_ms: Optional[int | float] = None,
        block_delay_ms: Optional[int | float] = None,
    ) -> dict[str, Any]:
        with self._lock:
            self.process_due_commands()
            link = self._link_locked(link_id)

            def validate(value: int | float, field: str) -> int:
                try:
                    number = float(value)
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"{field} 必须是数字") from exc
                if number < 0 or number > 600000:
                    raise ValueError(f"{field} 必须在 0 到 600000 毫秒之间")
                return int(round(number))

            changes: list[str] = []
            if open_delay_ms is not None:
                value = validate(open_delay_ms, "开通延时")
                link["open_delay_ms"] = value
                changes.append(f"开通延时={value}ms")
            if block_delay_ms is not None:
                value = validate(block_delay_ms, "阻塞延时")
                link["block_delay_ms"] = value
                changes.append(f"阻塞延时={value}ms")
            if changes:
                self._log_locked(
                    "delay-config",
                    f"{link['name']} 已设置 {('，'.join(changes))}；已下发命令的原定时刻不变。",
                )
            # Configuration can reveal missing work, but does not rewrite jobs.
            self._reconcile_locked()
            self.process_due_commands()
            return self.snapshot_locked()

    def set_backup(self, link_id: str) -> dict[str, Any]:
        with self._lock:
            self.process_due_commands()
            new_backup = self._link_locked(link_id)
            old = next((link for link in self.links if link["designated_backup"]), None)
            if old and old["id"] == link_id:
                self._log_locked("backup-config", f"{new_backup['name']} 已经是指定备用链路。")
                return self.snapshot_locked()

            for link in self.links:
                link["designated_backup"] = link["id"] == link_id
            old_name = old["name"] if old else "无"
            self._log_locked(
                "backup-config",
                f"备用链路已由 {old_name} 改为 {new_backup['name']}；为避免环路，将先阻塞新备用，再开通旧备用。",
            )
            self._reconcile_locked()
            self.process_due_commands()
            return self.snapshot_locked()

    def send_broadcast(self, source_id: str) -> dict[str, Any]:
        with self._lock:
            self.process_due_commands()
            if not any(switch["id"] == source_id for switch in self.SWITCHES):
                raise KeyError(f"未知交换机：{source_id}")

            adjacency: dict[str, list[tuple[str, str]]] = defaultdict(list)
            for link in self.links:
                if link["state"] == "forwarding":
                    adjacency[link["source"]].append((link["target"], link["id"]))
                    adjacency[link["target"]].append((link["source"], link["id"]))

            visited = {source_id}
            queue = deque([source_id])
            parent: dict[str, tuple[Optional[str], Optional[str]]] = {source_id: (None, None)}
            order = [source_id]

            while queue:
                current = queue.popleft()
                for neighbor, link_id in adjacency[current]:
                    # Visited set is also a defensive guard if a cycle were
                    # ever introduced by a future code change.
                    if neighbor in visited:
                        continue
                    visited.add(neighbor)
                    parent[neighbor] = (current, link_id)
                    order.append(neighbor)
                    queue.append(neighbor)

            deliveries: list[dict[str, Any]] = []
            for switch_id in order:
                path_nodes = [switch_id]
                path_links: list[str] = []
                cursor = switch_id
                while parent[cursor][0] is not None:
                    previous, link_id = parent[cursor]
                    assert previous is not None and link_id is not None
                    path_links.append(link_id)
                    path_nodes.append(previous)
                    cursor = previous
                path_nodes.reverse()
                path_links.reverse()
                deliveries.append(
                    {
                        "switch_id": switch_id,
                        "switch_name": self._switch_name_locked(switch_id),
                        "hop": len(path_links),
                        "path_switch_ids": path_nodes,
                        "path_link_ids": path_links,
                    }
                )

            reached = order
            unreached = [switch["id"] for switch in self.SWITCHES if switch["id"] not in visited]
            probe = {
                "id": self._new_id_locked("p"),
                "at_clock_ms": self._clock_ms_locked(),
                "source": source_id,
                "source_name": self._switch_name_locked(source_id),
                "reached": reached,
                "reached_names": [self._switch_name_locked(sid) for sid in reached],
                "unreached": unreached,
                "unreached_names": [self._switch_name_locked(sid) for sid in unreached],
                "deliveries": deliveries,
                "forwarding_link_ids": self.topology_locked()["forwarding_link_ids"],
                "loop_free": not self._current_forwarding_graph_has_cycle_locked(),
            }
            self.last_probe = probe
            if unreached:
                message = (
                    f"从{probe['source_name']}发送广播：抵达 {len(reached)} 台，"
                    f"未抵达 {('、'.join(probe['unreached_names']))}。"
                )
            else:
                message = f"从{probe['source_name']}发送广播：经当前实际转发链路抵达全部 4 台交换机。"
            probe["message"] = message
            self._log_locked("broadcast", message)
            return probe

    # ------------------------------------------------------------- snapshot

    def snapshot_locked(self) -> dict[str, Any]:
        now_clock = self._clock_ms_locked()
        topology = self.topology_locked()
        pending_count = sum(1 for command in self.commands if command["status"] == "pending")
        ports: list[dict[str, Any]] = []
        for port in self.ports:
            ports.append(
                {
                    "id": port["id"],
                    "switch_id": port["switch_id"],
                    "switch_name": port["switch_name"],
                    "port_no": port["port_no"],
                    "name": port["name"],
                    "link_id": port["link_id"],
                    "peer_port_id": port["peer_port_id"],
                    "plugged": port["plugged"],
                    "tx_enabled": port["tx_enabled"],
                    "neighbor": self.port_neighbor_locked(port, now_clock),
                }
            )
        return {
            "clock_ms": now_clock,
            "switches": [dict(switch) for switch in self.SWITCHES],
            "links": [dict(link) for link in self.links],
            "ports": ports,
            "lldp": {
                "interval_ms": self.LLDP_INTERVAL_MS,
                "ttl_ms": self.LLDP_TTL_MS,
                "last_settled_tick": self._lldp_last_tick,
                "next_tick_clock_ms": (self._lldp_last_tick + 1) * self.LLDP_INTERVAL_MS,
            },
            "commands": [dict(command) for command in self.commands],
            "events": [dict(event) for event in self.events],
            "last_probe": dict(self.last_probe) if self.last_probe else None,
            "topology": topology,
            "pending_command_count": pending_count,
        }

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            self.process_due_commands()
            self._settle_lldp_locked()
            return self.snapshot_locked()
