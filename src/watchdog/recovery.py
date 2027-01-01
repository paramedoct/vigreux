"""One intervention per service per boot, only during systemd's restart delay."""

from __future__ import annotations

import pwd
import re
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from watchdog.events import IDENTIFIER, SERVICE
from watchdog.loops import Loop

Status = dict[str, str]
REQUIRED = {
    "LoadState": "loaded",
    "UnitFileState": "enabled",
    "CanStart": "yes",
    "CanStop": "yes",
    "RefuseManualStart": "no",
    "RefuseManualStop": "no",
    "NeedDaemonReload": "no",
    "Transient": "no",
    "FailureAction": "none",
    "SuccessAction": "none",
    "StartLimitAction": "none",
    "Job": "",
    "OnFailure": "",
    "OnSuccess": "",
    "TriggeredBy": "",
    "RequiredBy": "",
    "BoundBy": "",
    "PartOf": "",
    "ConsistsOf": "",
    "PropagatesStopTo": "",
}
FIELDS = (
    *REQUIRED,
    "Id",
    "Type",
    "Restart",
    "User",
    "NRestarts",
    "InvocationID",
    "ActiveState",
    "SubState",
    "Result",
    "InactiveEnterTimestampMonotonic",
    "StateChangeTimestampMonotonic",
    "RestartUSec",
)
PROTECTED = {
    "vigreux",
    "ollama",
    "ssh",
    "sshd",
    "dbus",
    "polkit",
    "networkmanager",
    "cron",
    "crond",
    "rsyslog",
}


def inspect(unit: str) -> Status:
    if not SERVICE.fullmatch(unit):
        raise ValueError("Invalid service name")
    result = subprocess.check_output(
        [
            "/usr/bin/systemctl",
            "show",
            "--no-pager",
            "--property=" + ",".join(FIELDS),
            "--",
            unit,
        ],
        text=True,
        timeout=5,
    )
    return dict(line.split("=", 1) for line in result.splitlines() if "=" in line)


def eligible(unit: str, state: Status) -> bool:
    name = unit.removesuffix(".service").casefold()
    if (
        not SERVICE.fullmatch(unit)
        or state.get("Id") != unit
        or name in PROTECTED
        or name.startswith(("systemd-", "vigreux-", "dbus-"))
        or "@" in name
        or state.get("Type") not in {"simple", "exec", "notify"}
        or state.get("Restart") not in {"on-failure", "always"}
        or any(state.get(key) != value for key, value in REQUIRED.items())
    ):
        return False
    # Do not operate on privileged or unidentified services.
    try:
        return pwd.getpwnam(state["User"]).pw_uid != 0
    except KeyError:
        return False


def control(action: str, unit: str) -> None:
    if action not in {"start", "stop"} or not SERVICE.fullmatch(unit):
        raise ValueError("Invalid service operation")
    subprocess.run(
        [
            "/usr/bin/systemctl",
            "--no-ask-password",
            "--job-mode=fail",
            action,
            "--",
            unit,
        ],
        check=True,
        timeout=30,
    )


def safe_delay(state: Status) -> bool:
    # Leave time to cancel the pending job. Do not shorten a longer native delay.
    delay = re.fullmatch(r"([0-9]{1,2})s", state.get("RestartUSec", ""))
    changed = state.get("StateChangeTimestampMonotonic", "")
    if not delay or not changed.isdecimal():
        return False
    seconds = int(delay[1])
    elapsed = time.monotonic() - int(changed) / 1e6
    return 0 <= elapsed < seconds - 1 and seconds < 30


def waiting(loop: Loop, state: Status) -> bool:
    invocation = state.get("InvocationID", "")
    return (
        state.get("ActiveState") == "activating"
        and state.get("SubState") == "auto-restart"
        and state.get("Result")
        in {"exit-code", "signal", "core-dump", "timeout", "watchdog", "oom-kill"}
        and state.get("NRestarts") == str(loop.count)
        and IDENTIFIER.fullmatch(invocation) is not None
        and all(e.invocation != invocation for e in loop.failures)
    )


def recover(
    loop: Loop,
    directory: Path,
    show: Callable[[str], Status] = inspect,
    act: Callable[[str, str], None] = control,
    wait: Callable[[int], None] = time.sleep,
) -> str:
    unit = loop.unit
    state = show(unit)
    if not waiting(loop, state) or not eligible(unit, state) or not safe_delay(state):
        return "ineligible"
    # The per-boot directory is owned by the executor, independent of the dashboard.
    try:
        (directory / unit).touch(exist_ok=False)
    except FileExistsError:
        return "suppressed"

    act("stop", unit)
    stopped = show(unit)
    if not (
        stopped.get("ActiveState") == "inactive"
        and stopped.get("SubState") == "dead"
        and stopped.get("InactiveEnterTimestampMonotonic")
        and eligible(unit, stopped)
    ):
        return "changed"
    wait(30)
    if show(unit) != stopped:
        return "changed"
    act("start", unit)
    started = show(unit)
    wait(60)
    checked = show(unit)
    current = checked.get("InvocationID", "")
    if (
        checked.get("ActiveState") == "active"
        and checked.get("SubState") == "running"
        and checked.get("Result") == "success"
        and checked.get("NRestarts") == started.get("NRestarts")
        and checked.get("NRestarts") in {"0", str(loop.count)}
        and IDENTIFIER.fullmatch(current)
        and current == started.get("InvocationID")
        and current != state["InvocationID"]
    ):
        return "stable"
    return "unstable"
