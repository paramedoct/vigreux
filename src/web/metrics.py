from __future__ import annotations

import re
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path
from threading import Event
from time import monotonic


def _pmic_temperature() -> float | None:
    try:
        output = subprocess.check_output(
            ["/usr/bin/vcgencmd", "measure_temp", "pmic"],
            stderr=subprocess.DEVNULL,
            timeout=0.5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.fullmatch(rb"temp=(-?[0-9]+(?:\.[0-9]+)?)'C", output.strip())
    return float(match[1]) if match else None


@lru_cache(maxsize=1)
def host_metrics(_sample_interval: int) -> dict[str, int | float | None]:
    metrics: dict[str, int | float | None] = {
        "ram_used_bytes": None,
        "ram_total_bytes": None,
        "sd_used_bytes": None,
        "sd_total_bytes": None,
        "cpu_temp_c": None,
        "pmic_temp_c": _pmic_temperature(),
    }
    try:
        values = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, _, value = line.partition(":")
            if key in ("MemTotal", "MemAvailable"):
                values[key] = int(value.split()[0]) * 1024
        total, available = values["MemTotal"], values["MemAvailable"]
        metrics["ram_total_bytes"] = total
        metrics["ram_used_bytes"] = max(0, total - available)
    except (OSError, ValueError, KeyError, IndexError):
        pass
    try:
        storage = shutil.disk_usage("/")
        metrics["sd_used_bytes"] = storage.used
        metrics["sd_total_bytes"] = storage.total
    except OSError:
        pass
    for zone in Path("/sys/class/thermal").glob("thermal_zone*"):
        try:
            if (zone / "type").read_text().strip() == "cpu-thermal":
                metrics["cpu_temp_c"] = int((zone / "temp").read_text()) / 1000
                break
        except (OSError, ValueError):
            continue
    return metrics


# The Pi 5 reports 12 paired output rails plus voltage-only EXT5V and BATT.
_RAILS = (
    b"3V7_WL_SW 3V3_SYS 1V8_SYS DDR_VDD2 DDR_VDDQ 1V1_SYS "
    b"0V8_SW VDD_CORE 3V3_DAC 3V3_ADC 0V8_AON HDMI"
).split()
_POWER_INTERVAL = 5.0


def pmic_power() -> float | None:
    try:
        output = subprocess.check_output(
            ["/usr/bin/vcgencmd", "pmic_read_adc"],
            stderr=subprocess.DEVNULL,
            timeout=0.5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    values = {
        (rail, unit): float(value)
        for rail, unit, value in re.findall(
            rb"^\s*(\w+)_([AV])\s+(?:current|volt)\(\d+\)=(\d+(?:\.\d+)?)\2\s*$",
            output,
            re.MULTILINE,
        )
    }
    try:
        return sum(values[rail, b"A"] * values[rail, b"V"] for rail in _RAILS)
    except KeyError:
        return None


class PmicEnergy:
    """Integrate PMIC output power for the lifetime of the service."""

    def __init__(self) -> None:
        self._previous: tuple[float, float] | None = None
        self._joules = 0.0
        self._measured_seconds = 0.0
        self._partial = False
        self.metrics: dict[str, float | bool | None] = {
            "pmic_power_w": None,
            "pmic_average_w": None,
            "pmic_energy_wh": None,
            "pmic_energy_partial": False,
        }

    def record(self, now: float, watts: float | None) -> None:
        energy = self.metrics["pmic_energy_wh"]
        if watts is None:
            self._partial = True
            self._previous = None
        else:
            if self._previous is not None:
                then, previous = self._previous
                elapsed = now - then
                if 0 < elapsed <= 2 * _POWER_INTERVAL:
                    self._measured_seconds += elapsed
                    self._joules += (previous + watts) * elapsed / 2
                else:
                    self._partial = True
            self._previous = now, watts
            energy = self._joules / 3600
        # Publish all fields together for concurrent dashboard readers.
        self.metrics = {
            "pmic_power_w": watts,
            "pmic_average_w": (
                self._joules / self._measured_seconds if self._measured_seconds else None
            ),
            "pmic_energy_wh": energy,
            "pmic_energy_partial": self._partial,
        }

    def run(self, stop: Event) -> None:
        while not stop.is_set():
            watts = pmic_power()
            self.record(monotonic(), watts)
            stop.wait(_POWER_INTERVAL)
