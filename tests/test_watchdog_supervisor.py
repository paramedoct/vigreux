import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class SupervisorTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name)

    def launch(self, program: str) -> subprocess.Popen[str]:
        (self.path / "web.py").write_text(program)
        (self.path / "isolated.py").write_text(
            "from unittest.mock import patch\n"
            "from watchdog.__main__ import main\n"
            "with patch('watchdog.monitor.read_events',return_value=[]):\n"
            "    raise SystemExit(main())\n"
        )
        process = subprocess.Popen(
            [sys.executable, "-B", "isolated.py"],
            cwd=self.path,
            env={**os.environ, "PYTHONPATH": str(Path("src").resolve())},
            stdout=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(process.wait, 5)
        self.addCleanup(process.kill)
        return process

    def test_dashboard_failure_propagates_to_service_manager(self) -> None:
        process = self.launch("raise SystemExit(23)")
        process.communicate(timeout=5)
        self.assertEqual(process.returncode, 23)

    def test_termination_reaps_the_dashboard(self) -> None:
        process = self.launch(
            "import os, signal\nprint(os.getpid(),flush=True)\nsignal.pause()"
        )
        assert process.stdout
        with process.stdout:
            pid = int(process.stdout.readline())
        process.send_signal(signal.SIGTERM)
        self.assertEqual(process.wait(timeout=5), 0)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
