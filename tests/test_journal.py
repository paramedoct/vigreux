import json
import unittest
from unittest.mock import patch

from memory.journal import BATCH_SIZE, pending_count, read, read_batch


def journal_line(
    cursor: str, source: str = "kernel", priority: str = "5"
) -> bytes:
    return json.dumps(
        {
            "__CURSOR": cursor,
            "__REALTIME_TIMESTAMP": "123",
            "_BOOT_ID": "boot",
            "SYSLOG_IDENTIFIER": source,
            "PRIORITY": priority,
            "MESSAGE": "online",
        }
    ).encode()


class JournalTest(unittest.TestCase):
    def setUp(self) -> None:
        popen = patch("memory.journal.subprocess.Popen")
        self.popen = popen.start()
        self.process = self.popen.return_value.__enter__.return_value
        self.addCleanup(popen.stop)
        self.process.wait.return_value = 0

    def test_read_and_count_include_ollama_and_skip_the_starting_cursor(self) -> None:
        self.process.stdout = [
            journal_line("start", "ollama"),
            journal_line("next", "ollama"),
            journal_line("last"),
        ]
        with patch("builtins.print") as warning:
            self.assertEqual([item.cursor for item in read("start")], ["next", "last"])
            self.assertEqual(pending_count("start"), 2)
            warning.assert_not_called()
        self.process.kill.assert_not_called()

    def test_all_journal_queries_select_info_and_more_severe_levels(self) -> None:
        self.process.stdout = []
        read(None)
        pending_count("start")
        read_batch("start")
        self.assertEqual(self.popen.call_count, 3)
        for call in self.popen.call_args_list:
            self.assertIn("--priority=6", call.args[0])
            fields = next(a for a in call.args[0] if a.startswith("--output-fields="))
            self.assertIn("PRIORITY", fields.split("=")[1].split(","))

    def test_only_exact_source_names_exclude_info_from_reads_and_counts(self) -> None:
        self.process.stdout = [
            journal_line("start"),
            journal_line("a", "ollama", "6"),
            journal_line("b", "kernel", "6"),
            journal_line("c", "systemd", "6"),
            journal_line("d", "systemd-logind", "6"),
            journal_line("e", "systemd-journald", "6"),
            journal_line("f", "sshd", "6"),
            journal_line("g", "systemd", "5"),
            journal_line("h", "kernel", "3"),
            journal_line("i", "ollama", "5"),
            journal_line("j", "ollama", "6"),
            journal_line("k", "systemd", "6").replace(b"SYSLOG_IDENTIFIER", b"_COMM"),
        ]
        expected = list("defghi")
        self.assertEqual([item.cursor for item in read("start")], expected)
        self.assertEqual(pending_count("start"), len(expected))
        batch, pending = read_batch("start", 2)
        self.assertEqual([item.cursor for item in batch], expected[:2])
        self.assertEqual(pending, len(expected))

    def test_batch_and_backlog_use_one_journal_stream(self) -> None:
        self.process.stdout = [
            journal_line("start"),
            *(journal_line(str(i)) for i in range(BATCH_SIZE)),
            journal_line("model", "ollama"),
            journal_line("later"),
        ]
        entries, pending = read_batch("start")
        self.assertEqual(
            [item.cursor for item in entries], [str(i) for i in range(BATCH_SIZE)]
        )
        self.assertEqual(pending, BATCH_SIZE + 2)
        self.popen.assert_called_once()
        self.process.kill.assert_not_called()

    def test_missing_cursor_keeps_first_entry_and_warns_only_on_read(self) -> None:
        self.process.stdout = [journal_line("next"), journal_line("last")]
        with patch("builtins.print") as warning:
            self.assertEqual(pending_count("missing"), 2)
            warning.assert_not_called()
            self.assertEqual(
                [item.cursor for item in read("missing")], ["next", "last"]
            )
            warning.assert_called_once()

    def test_read_stops_process_at_limit_without_parsing_another_line(self) -> None:
        self.process.stdout = [journal_line("first"), b"invalid"]
        self.assertEqual([item.cursor for item in read(None, limit=1)], ["first"])
        self.process.kill.assert_called_once_with()

    def test_failed_journal_command_reports_the_operation(self) -> None:
        self.process.stdout = []
        self.process.wait.return_value = 1
        with self.assertRaisesRegex(OSError, "Unable to read"):
            read(None)
        with self.assertRaisesRegex(OSError, "Unable to count"):
            pending_count(None)

    def test_custom_limits_preserve_redaction_and_backlog_count(self) -> None:
        self.process.stdout = [
            journal_line("a").replace(b"online", b"ok password=hidden"),
            journal_line("b"),
            journal_line("c"),
        ]
        batch, pending = read_batch(None, 2, 5)
        self.assertEqual([item.message for item in batch], ["ok", "onlin"])
        self.assertEqual(pending, 3)
