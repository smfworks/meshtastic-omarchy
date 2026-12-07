"""Host guards: no model calls when the GPU is hot or memory is short."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class HostState:
    gpu_temp_c: float | None
    mem_available_gb: float | None


def read_gpu_temp_c(root: Path = Path("/sys/class/hwmon")) -> float | None:
    """Hottest amdgpu hwmon sensor, or None when there is no AMD GPU."""
    hottest: float | None = None
    if not root.is_dir():
        return None
    for hw in root.iterdir():
        try:
            name = (hw / "name").read_text().strip()
        except OSError:
            continue
        if name != "amdgpu":
            continue
        for sensor in hw.glob("temp*_input"):
            try:
                value = int(sensor.read_text().strip()) / 1000.0
            except (OSError, ValueError):
                continue
            hottest = value if hottest is None else max(hottest, value)
    return hottest


def read_mem_available_gb(meminfo: Path = Path("/proc/meminfo")) -> float | None:
    try:
        for line in meminfo.read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / (1024 * 1024)
    except (OSError, ValueError, IndexError):
        return None
    return None


def host_state() -> HostState:
    return HostState(read_gpu_temp_c(), read_mem_available_gb())


def refusal(state: HostState, temp_limit_c: float, min_mem_gb: float) -> str | None:
    """Why a model call must not run now, or None when it may."""
    if state.gpu_temp_c is not None and state.gpu_temp_c >= temp_limit_c:
        return f"GPU at {state.gpu_temp_c:.0f}°C (limit {temp_limit_c:.0f}°C)"
    if state.mem_available_gb is not None and state.mem_available_gb < min_mem_gb:
        return f"only {state.mem_available_gb:.1f} GB memory available (floor {min_mem_gb:.1f} GB)"
    return None
