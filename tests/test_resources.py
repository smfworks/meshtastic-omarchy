from pathlib import Path

from mtx.ai.resources import HostState, read_gpu_temp_c, read_mem_available_gb, refusal


def test_reads_hottest_amdgpu_sensor(tmp_path: Path) -> None:
    for name, temps in (("amdgpu", [61000, 84500]), ("k10temp", [99000])):
        hw = tmp_path / name
        hw.mkdir()
        (hw / "name").write_text(name + "\n")
        for i, t in enumerate(temps, 1):
            (hw / f"temp{i}_input").write_text(f"{t}\n")
    assert read_gpu_temp_c(tmp_path) == 84.5


def test_meminfo(tmp_path: Path) -> None:
    f = tmp_path / "meminfo"
    f.write_text("MemTotal: 131072000 kB\nMemAvailable: 13631488 kB\n")
    assert round(read_mem_available_gb(f) or 0, 1) == 13.0


def test_refusals() -> None:
    assert refusal(HostState(84.9, 20.0), 85, 12.4) is None
    assert "GPU" in (refusal(HostState(85.0, 20.0), 85, 12.4) or "")
    assert "memory" in (refusal(HostState(50.0, 12.0), 85, 12.4) or "")
    assert refusal(HostState(None, None), 85, 12.4) is None
