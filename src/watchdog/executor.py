"""One socket-activated, independent check before controlling a service."""

from __future__ import annotations

import socket
import struct
import subprocess
from pathlib import Path
from time import monotonic

from watchdog.events import Event, read_events
from watchdog.loops import Loop, candidates
from watchdog.recovery import inspect, recover, waiting

SOCKET = "/run/vigreux-control/recovery.sock"
DIRECTORY = Path("/run/vigreux-recovery")


def submit(loop: Loop, path: str = SOCKET) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(2)
        client.connect(path)
        client.sendall(f"{loop.unit} {loop.failures[-1].invocation}".encode("ascii"))


def authorize(
    connection: socket.socket, supervisor: int, events: list[Event], now: float
) -> Loop | None:
    pid, _, _ = struct.unpack(
        "3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    )
    if pid != supervisor or supervisor <= 1:
        return None
    connection.settimeout(2)
    with connection.makefile("rb") as stream:
        request = stream.read(300)
    # Derive the target from the local manager's journal, never from user text.
    for loop, pending in candidates(events, now):
        if pending is None or pending.boot != loop.failures[-1].boot:
            continue
        if request != f"{loop.unit} {loop.failures[-1].invocation}".encode("ascii"):
            continue
        state = inspect(loop.unit)
        if pending.invocation == state.get("InvocationID") and waiting(loop, state):
            return loop
    return None


def main() -> int:
    supervisor = int(
        subprocess.check_output(
            [
                "/usr/bin/systemctl",
                "show",
                "--property=MainPID",
                "--value",
                "vigreux.service",
            ],
            timeout=5,
        )
    )
    with socket.socket(fileno=0) as connection:
        loop = authorize(connection, supervisor, read_events(), monotonic())
    if loop is None:
        print("Recovery request rejected or expired", flush=True)
        return 1
    print(f"Checking recovery for {loop.unit}", flush=True)
    outcome = recover(loop, DIRECTORY)
    print(f"Recovery for {loop.unit}: {outcome}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
