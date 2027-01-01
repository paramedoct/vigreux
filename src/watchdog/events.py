"""Read a bounded snapshot of system manager events independently of the collector."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass

# sd-messages.h: UNIT_FAILURE_RESULT, UNIT_RESTART_SCHEDULED, UNIT_SUCCESS, UNIT_STOPPING
KINDS = {
    "d9b373ed55a64feb8242e02dbe79a49c": "failure",
    "5eb03494b6584870a536b337290809b3": "restart",
    "7ad2d189f7e94e70a38c781354912448": "success",
    "de5b426a63be47a7b6ac3eaac82e2f6f": "stop",
}
SERVICE = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.@:-]{0,246}\.service")
IDENTIFIER = re.compile(r"[0-9a-f]{32}")


@dataclass(frozen=True)
class Event:
    boot: str
    unit: str
    invocation: str
    cursor: str
    at: float
    kind: str
    count: int = 0


def parse(line: bytes) -> Event | None:
    try:
        row = json.loads(line)
        if not isinstance(row, dict) or row.get("_PID") != "1":
            return None
        kind = KINDS[row["MESSAGE_ID"]]
        boot, unit, invocation = row["_BOOT_ID"], row["UNIT"], row["INVOCATION_ID"]
        cursor, timestamp = row["__CURSOR"], row["__MONOTONIC_TIMESTAMP"]
        count = row["N_RESTARTS"] if kind == "restart" else "0"
        if not (
            SERVICE.fullmatch(unit)
            and IDENTIFIER.fullmatch(boot)
            and IDENTIFIER.fullmatch(invocation)
            and isinstance(cursor, str)
            and cursor
            and re.fullmatch(r"[0-9]{1,20}", timestamp)
            and re.fullmatch(r"[0-9]{1,10}", count)
            and (kind != "restart" or int(count) > 0)
        ):
            return None
        return Event(
            boot, unit, invocation, cursor, int(timestamp) / 1e6, kind, int(count)
        )
    except (KeyError, TypeError, ValueError):
        return None


def read_events() -> list[Event]:
    output = subprocess.check_output(
        [
            "/usr/bin/journalctl",
            "--system",
            "--boot=0",
            "--no-pager",
            "--output=json",
            "--output-fields=_PID,UNIT,INVOCATION_ID,MESSAGE_ID,N_RESTARTS",
            "--lines=512",
            "_PID=1",
            *(f"MESSAGE_ID={key}" for key in KINDS),
        ],
        timeout=10,
    )
    return [event for line in output.splitlines() if (event := parse(line))]
