"use strict";

function renderCapacity(id, used, total) {
  const row = byId(id);
  if (!Number.isFinite(used) || !Number.isFinite(total) || total <= 0) {
    row.textContent = "-";
    return;
  }
  const gib = bytes => (bytes / 2 ** 30).toFixed(1);
  row.textContent = `${gib(used)} / ${gib(total)} GiB`;
}

function formatUptime(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return "–";
  const days = Math.floor(seconds / 86400);
  const time = [Math.floor(seconds / 3600) % 24, Math.floor(seconds / 60) % 60, seconds % 60]
    .map(value => String(value).padStart(2, "0")).join(":");
  return days ? `${days}일 ${time}` : time;
}

function renderHostMetrics(metrics) {
  const temperature = value => Number.isFinite(value) ? `${value.toFixed(1)} °C` : "-";
  renderCapacity("host-ram", metrics?.ram_used_bytes, metrics?.ram_total_bytes);
  renderCapacity("host-sd", metrics?.sd_used_bytes, metrics?.sd_total_bytes);
  byId("host-temp").textContent = temperature(metrics?.cpu_temp_c);
  byId("host-pmic").textContent = temperature(metrics?.pmic_temp_c);
  const power = watts => Number.isFinite(watts) ? `${watts.toFixed(2)} W` : "–";
  const wh = metrics?.pmic_energy_wh;
  byId("pmic-power").textContent = power(metrics?.pmic_power_w);
  byId("pmic-average").textContent = power(metrics?.pmic_average_w);
  byId("service-uptime").textContent = formatUptime(metrics?.service_uptime_seconds);
  let energy = "–";
  if (Number.isFinite(wh)) {
    energy = wh >= 1000 ? `${(wh / 1000).toFixed(3)} kWh` : `${wh.toFixed(3)} Wh`;
    if (metrics.pmic_energy_partial) energy += " (일부 누락)";
  }
  byId("pmic-energy").textContent = energy;
}

function displayModelName(name) {
  if (!name) return "-";
  if (/^lfm3:1\.7b$/i.test(name)) return "LFM3:1.7B";
  if (!/^hf\.co\//i.test(name)) return name;
  return name.split("/").at(-1)
    .replace(/[:-](?:I?Q\d[\w-]*|BF16|F16|F32)$/i, "")
    .replace(/[-.]GGUF$/i, "")
    .replace(/-(\d+(?:\.\d+)?[BM])$/i, ":$1")
    .replace(/([a-z])-(\d+(?:\.\d+)*)(?=:|$)/i, "$1$2");
}
