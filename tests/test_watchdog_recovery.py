import tempfile
import time
import unittest
from pathlib import Path

from tests.test_watchdog_loops import cycles
from watchdog.loops import detect
from watchdog.recovery import eligible, recover

UNIT = "worker.service"


def status(**changes: str) -> dict[str, str]:
    return {
        "Id": UNIT,
        "LoadState": "loaded",
        "ActiveState": "activating",
        "SubState": "auto-restart",
        "UnitFileState": "enabled",
        "Result": "exit-code",
        "Type": "simple",
        "Restart": "on-failure",
        "NRestarts": "3",
        "User": "nobody",
        "InvocationID": "4" * 32,
        "CanStart": "yes",
        "CanStop": "yes",
        "RefuseManualStart": "no",
        "RefuseManualStop": "no",
        "NeedDaemonReload": "no",
        "Job": "",
        "OnFailure": "",
        "OnSuccess": "",
        "TriggeredBy": "",
        "RequiredBy": "",
        "BoundBy": "",
        "ConsistsOf": "",
        "PropagatesStopTo": "",
        "FailureAction": "none",
        "SuccessAction": "none",
        "StartLimitAction": "none",
        "PartOf": "",
        "Transient": "no",
        "InactiveEnterTimestampMonotonic": "42000",
        "StateChangeTimestampMonotonic": str(int(time.monotonic() * 1e6)),
        "RestartUSec": "10s",
        **changes,
    }


class RecoveryTest(unittest.TestCase):
    def setUp(self) -> None:
        (self.loop,) = detect(cycles(), now=100)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.waiting = status()
        self.stopped = status(
            ActiveState="inactive", SubState="dead", NRestarts="0", InvocationID=""
        )
        self.running = status(
            ActiveState="active",
            SubState="running",
            Result="success",
            NRestarts="0",
            InvocationID="5" * 32,
        )
        self.actions: list[str | int] = []

    def attempt(self, *snapshots: dict[str, str]) -> str:
        queue = iter(snapshots)

        def control(action: str, unit: str) -> None:
            self.assertEqual(unit, UNIT)
            self.actions.append(action)

        return recover(
            self.loop, self.path, lambda unit: next(queue), control, self.actions.append
        )

    def test_one_cooldown_then_check_for_recurrence(self) -> None:
        result = self.attempt(
            self.waiting, self.stopped, self.stopped, self.running, self.running
        )
        self.assertEqual(self.actions, ["stop", 30, "start", 60])
        self.assertEqual(result, "stable")
        self.assertEqual(self.attempt(self.waiting), "suppressed")

    def test_no_stop_if_running_or_stale_or_not_permitted(self) -> None:
        for changed in [
            self.running,
            status(NRestarts="4"),
            status(Result="success"),
            status(InvocationID=self.loop.failures[-1].invocation),
            status(Job="432"),
            status(RestartUSec="1min"),
            status(StateChangeTimestampMonotonic="0"),
            status(User="root"),
            status(TriggeredBy="worker.timer"),
            status(RequiredBy="other.service"),
            status(Id="other.service"),
            status(NeedDaemonReload="yes"),
            status(RefuseManualStop="yes"),
            {},
        ]:
            self.assertEqual(self.attempt(changed), "ineligible")
        self.assertEqual(self.actions, [])
        for unit in [
            "ssh.service",
            "systemd-networkd.service",
            "vigreux.service",
            "ollama.service",
            "--help.service",
        ]:
            self.assertFalse(eligible(unit, status(Id=unit)))

    def test_another_actor_during_cooldown_cancels_start(self) -> None:
        self.assertEqual(
            self.attempt(self.waiting, self.stopped, self.running), "changed"
        )
        self.assertEqual(self.actions, ["stop", 30])

    def test_failure_after_start_is_not_retried(self) -> None:
        self.assertEqual(
            self.attempt(
                self.waiting, self.stopped, self.stopped, self.running, self.waiting
            ),
            "unstable",
        )
        self.assertEqual(self.attempt(self.waiting), "suppressed")
        self.assertEqual(self.actions.count("start"), 1)

    def test_stable_when_systemd_keeps_the_previous_counter(self) -> None:
        active = {**self.running, "NRestarts": "3"}
        self.assertEqual(
            self.attempt(self.waiting, self.stopped, self.stopped, active, active),
            "stable",
        )

    def test_do_not_race_a_restart_about_to_run(self) -> None:
        self.assertEqual(self.attempt(status(RestartUSec="100ms")), "ineligible")
        self.assertEqual(self.actions, [])
