import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from web.metrics import PmicEnergy, host_metrics, pmic_power


class HostMetricsTest(unittest.TestCase):
    def setUp(self) -> None:
        host_metrics.cache_clear()
        self.addCleanup(host_metrics.cache_clear)

    @patch("web.metrics.subprocess.check_output", return_value=b"temp=35.1'C\n")
    def test_pmic_temperature_is_sampled_once_per_interval(self, command: MagicMock) -> None:
        self.assertEqual(host_metrics(1)["pmic_temp_c"], 35.1)
        self.assertEqual(host_metrics(1)["pmic_temp_c"], 35.1)
        command.assert_called_once()
        self.assertEqual(command.call_args.args[0], ["/usr/bin/vcgencmd", "measure_temp", "pmic"])

    @patch("web.metrics.subprocess.check_output")
    def test_unavailable_pmic(self, command: MagicMock) -> None:
        command.return_value = b"bad argument\n"
        self.assertIsNone(host_metrics(1)["pmic_temp_c"])
        command.side_effect = PermissionError()
        self.assertIsNone(host_metrics(2)["pmic_temp_c"])
        command.side_effect = subprocess.TimeoutExpired("vcgencmd", 0.5)
        self.assertIsNone(host_metrics(3)["pmic_temp_c"])

    @patch("web.metrics.shutil.disk_usage")
    def test_sd_usage(self, disk_usage: MagicMock) -> None:
        disk_usage.return_value = SimpleNamespace(used=42, total=100)
        metrics = host_metrics(1)
        disk_usage.assert_called_once_with("/")
        self.assertEqual(metrics["sd_used_bytes"], 42)
        self.assertEqual(metrics["sd_total_bytes"], 100)
        disk_usage.side_effect = OSError()
        metrics = host_metrics(2)
        self.assertIsNone(metrics["sd_used_bytes"])
        self.assertIsNone(metrics["sd_total_bytes"])


class PmicEnergyTest(unittest.TestCase):
    @patch("web.metrics.subprocess.check_output")
    def test_power_pairs_each_rail_and_ignores_input_voltage(self, command: MagicMock) -> None:
        rails = (
            "3V7_WL_SW 3V3_SYS 1V8_SYS DDR_VDD2 DDR_VDDQ 1V1_SYS "
            "0V8_SW VDD_CORE 3V3_DAC 3V3_ADC 0V8_AON HDMI"
        ).split()
        lines = [f"  {name}_A current({i})={i}.0A" for i, name in enumerate(rails)]
        lines += [f"{name}_V volt({i+12})={i+1}.0V" for i, name in reversed(list(enumerate(rails)))]
        lines += ["EXT5V_V volt(24)=5.1V", "BATT_V volt(25)=0.0V"]
        command.return_value = "\n".join(lines).encode()
        self.assertEqual(pmic_power(), sum(i * (i + 1) for i in range(12)))
        command.return_value = "\n".join(lines[1:]).encode()
        self.assertIsNone(pmic_power())
        command.side_effect = subprocess.TimeoutExpired("vcgencmd", 0.5)
        self.assertIsNone(pmic_power())

    def test_elapsed_time_and_gaps_are_independent_of_dashboard_reads(self) -> None:
        meter = PmicEnergy()
        meter.record(0, 2)
        self.assertIsNone(meter.metrics["pmic_average_w"])
        meter.record(6, 4)
        self.assertEqual(meter.metrics["pmic_average_w"], 3)
        self.assertEqual(meter.metrics["pmic_energy_wh"], 18 / 3600)
        meter.record(11, None)
        self.assertIsNone(meter.metrics["pmic_power_w"])
        meter.record(16, 2)
        meter.record(21, 2)
        self.assertAlmostEqual(meter.metrics["pmic_energy_wh"], 28 / 3600)
        self.assertTrue(meter.metrics["pmic_energy_partial"])
        self.assertAlmostEqual(meter.metrics["pmic_average_w"], 28 / 11)
        meter.record(60, 8)
        self.assertAlmostEqual(meter.metrics["pmic_average_w"], 28 / 11)
        self.assertIsNone(PmicEnergy().metrics["pmic_energy_wh"])
