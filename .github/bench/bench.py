#!/usr/bin/env python3
"""Headless A/B benchmark for Windows mpv builds (run on GitHub Actions).

Compares two extracted builds on the same runner, in one job.  Each workload is
run with vo=null / audio=no / untimed so the measurement covers demux + decode +
mpv filter chain (and libass for the subtitle workload), with no GPU involved.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import math
import os
import shutil
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# --load-scripts=no only disables auto-loading user scripts from the config
# scripts/ directory.  Built-in scripts (osc, ytdl_hook, stats, console,
# auto_profiles, select, positioning, commands) are controlled by their own
# options and are ON by default, so explicitly turn each one off for the
# classic "Lua scripts off" decode/playback tests.
LUA_BUILTIN_DISABLE = [
    "--osc=no",
    "--ytdl=no",
    "--load-stats-overlay=no",
    "--load-console=no",
    "--load-auto-profiles=no",
    "--load-select=no",
    "--load-positioning=no",
    "--load-commands=no",
    "--load-context-menu=no",
]

# Options shared by every workload.  Keep builds isolated from user config and
# make mpv decode as fast as it can, without sleeping for real playback timing.
MPV_COMMON = [
    "--no-config",
    "--load-scripts=no",
    *LUA_BUILTIN_DISABLE,
    "--vo=null",
    "--audio=no",
    "--hwdec=no",
    "--untimed",
    "--framedrop=no",
    "--msg-level=all=error",
]

WORKLOADS = [
    {
        "id": "h264_1080p",
        "desc": "H.264 1080p 软解",
        "asset": "h264_1080p.mp4",
        "frames": 600,
        "extra": [],
    },
    {
        "id": "hevc_1080p",
        "desc": "HEVC 1080p 软解",
        "asset": "hevc_1080p.mp4",
        "frames": 300,
        "extra": [],
    },
    {
        "id": "av1_1080p",
        "desc": "AV1 1080p 软解",
        "asset": "av1_1080p.mp4",
        "frames": 240,
        "extra": [],
    },
    {
        "id": "vp9_1080p",
        "desc": "VP9 1080p 软解",
        "asset": "vp9_1080p.webm",
        "frames": 300,
        "extra": [],
    },
    {
        "id": "scale_lanczos",
        "desc": "1080p H.264 + swscale lanczos 放大到 4K",
        "asset": "h264_1080p.mp4",
        "frames": 300,
        "extra": ["--vf=scale=3840:2160:flags=lanczos"],
    },
    {
        "id": "libass_stress",
        "desc": "1080p H.264 + libass 字幕渲染",
        "asset": "h264_1080p.mp4",
        "frames": 240,
        "extra": ["--vf=sub", "--sub-file={ASS}"],
    },
]

# Real-time playback workloads: same options as MPV_COMMON but *without*
# --untimed, so mpv paces playback at normal speed.  Used to measure average
# CPU load and peak memory during playback.
PLAYBACK_COMMON = [
    "--no-config",
    "--load-scripts=no",
    *LUA_BUILTIN_DISABLE,
    "--vo=null",
    "--audio=no",
    "--hwdec=no",
    "--framedrop=no",
    "--msg-level=all=error",
]

PLAYBACK_WORKLOADS = [
    {
        "id": "playback_h264_1080p",
        "desc": "H.264 1080p 实时软解播放",
        "asset": "h264_1080p.mp4",
        "frames": 600,
        "extra": [],
    },
    {
        "id": "playback_h264_4k",
        "desc": "H.264 4K 实时软解播放",
        "asset": "h264_4k.mp4",
        "frames": 300,
        "extra": [],
    },
    {
        "id": "playback_hevc_1080p",
        "desc": "HEVC 1080p 实时软解播放",
        "asset": "hevc_1080p.mp4",
        "frames": 300,
        "extra": [],
    },
    {
        "id": "playback_hevc_4k",
        "desc": "HEVC 4K 实时软解播放",
        "asset": "hevc_4k.mp4",
        "frames": 300,
        "extra": [],
    },
    {
        "id": "playback_libass",
        "desc": "H.264 1080p + libass 实时字幕播放",
        "asset": "h264_1080p.mp4",
        "frames": 600,
        "extra": ["--vf=sub", "--sub-file={ASS}"],
    },
]

# Dedicated Lua suite.  The reference condition keeps mpv's built-in Lua
# scripts enabled (default options) and adds a custom probe/timer script where
# needed; scripts_off disables every built-in script explicitly.
LUA_BASE_COMMON = [
    "--no-config",
    "--load-scripts=no",
    "--vo=null",
    "--audio=no",
    "--hwdec=no",
    "--framedrop=no",
    "--msg-level=all=error",
]

LUA_STARTUP_WORKLOAD = {
    "id": "lua_startup",
    "desc": "启动加载内置 Lua 脚本（解码 1 帧）",
    "asset": "h264_1080p.mp4",
    "frames": 1,
    "extra": [],
}

LUA_PROBE_SCENARIOS = [
    {
        "id": "lua_probe_scripts_off",
        "desc": "仅自定义探针（显式关闭内置 Lua 脚本）",
        "scripts_on": False,
    },
    {
        "id": "lua_probe_scripts_on",
        "desc": "默认内置 Lua 脚本开启 + 自定义探针",
        "scripts_on": True,
    },
]

# Built-in scripts ON during normal-speed playback.  The first three directly
# correspond to the classic decode playback rows (which now explicitly turn
# built-in scripts OFF), so on/off CPU and memory differences are comparable.
LUA_PLAYBACK_WORKLOADS = [
    {
        "id": "lua_builtin_h264_1080p",
        "desc": "内置 Lua 脚本开启：H.264 1080p 实时播放",
        "asset": "h264_1080p.mp4",
        "frames": 600,
        "extra": [],
        "probe": False,
    },
    {
        "id": "lua_builtin_hevc_4k",
        "desc": "内置 Lua 脚本开启：HEVC 4K 实时播放",
        "asset": "hevc_4k.mp4",
        "frames": 300,
        "extra": [],
        "probe": False,
    },
    {
        "id": "lua_builtin_libass",
        "desc": "内置 Lua 脚本开启：H.264 1080p + libass 实时播放",
        "asset": "h264_1080p.mp4",
        "frames": 600,
        "extra": ["--vf=sub", "--sub-file={ASS}"],
        "probe": False,
    },
    {
        "id": "lua_timer_h264_1080p",
        "desc": "内置脚本 + 自定义 5ms 定时器：H.264 1080p 实时播放",
        "asset": "h264_1080p.mp4",
        "frames": 600,
        "extra": [],
        "probe": True,
    },
    {
        "id": "lua_timer_hevc_4k",
        "desc": "内置脚本 + 自定义 5ms 定时器：HEVC 4K 实时播放",
        "asset": "hevc_4k.mp4",
        "frames": 300,
        "extra": [],
        "probe": True,
    },
]

# --------------------------------------------------------------------------
# Windows process CPU time (GetProcessTimes), optional but more stable than
# wall time when the runner is noisy.
# --------------------------------------------------------------------------

if os.name == "nt":
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _psapi = ctypes.WinDLL("psapi", use_last_error=True)
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _PROCESS_VM_READ = 0x0010

    class _FILETIME(ctypes.Structure):
        _fields_ = [
            ("dwLowDateTime", wintypes.DWORD),
            ("dwHighDateTime", wintypes.DWORD),
        ]

    class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
    ]
    _kernel32.GetProcessTimes.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _psapi.GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_PROCESS_MEMORY_COUNTERS),
        wintypes.DWORD,
    ]
    _psapi.GetProcessMemoryInfo.restype = wintypes.BOOL

    def _open_process(pid: int):
        access = _PROCESS_QUERY_LIMITED_INFORMATION | _PROCESS_VM_READ
        handle = _kernel32.OpenProcess(access, False, pid)
        if not handle:
            handle = _kernel32.OpenProcess(
                _PROCESS_QUERY_LIMITED_INFORMATION, False, pid
            )
        return handle or None

    def _filetime_seconds(ft: _FILETIME) -> float:
        return ((ft.dwHighDateTime << 32) | ft.dwLowDateTime) / 10_000_000

    def _read_cpu_seconds(handle) -> float | None:
        if not handle:
            return None
        creation = _FILETIME()
        exit_time = _FILETIME()
        kernel = _FILETIME()
        user = _FILETIME()
        ok = _kernel32.GetProcessTimes(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_time),
            ctypes.byref(kernel),
            ctypes.byref(user),
        )
        if not ok:
            return None
        return _filetime_seconds(kernel) + _filetime_seconds(user)

    def _read_memory(handle) -> dict | None:
        if not handle:
            return None
        pmc = _PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(pmc)
        ok = _psapi.GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb)
        if not ok:
            return None
        return {
            "working_set_bytes": int(pmc.WorkingSetSize),
            "peak_working_set_bytes": int(pmc.PeakWorkingSetSize),
            "pagefile_bytes": int(pmc.PagefileUsage),
            "peak_pagefile_bytes": int(pmc.PeakPagefileUsage),
        }

    def _close_process(handle) -> None:
        if handle:
            _kernel32.CloseHandle(handle)

else:  # pragma: no cover - allows a dry run on Linux

    def _open_process(pid: int):
        return None

    def _read_cpu_seconds(handle) -> float | None:
        return None

    def _read_memory(handle) -> dict | None:
        return None

    def _close_process(handle) -> None:
        return None


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def find_mpv(path: Path) -> Path:
    path = path.resolve()
    if path.is_file():
        return path
    hits = sorted(path.rglob("mpv.exe"), key=lambda p: (len(p.parts), str(p).lower()))
    if not hits:
        raise SystemExit(f"mpv.exe not found under: {path}")
    return hits[0]


def get_version(exe: Path) -> list[str]:
    try:
        proc = subprocess.run(
            [str(exe), "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=60,
        )
    except Exception as exc:  # noqa: BLE001
        return [f"<failed to get version: {exc}>"]
    raw = (proc.stdout or b"") + (proc.stderr or b"")
    lines = [line.strip() for line in raw.decode("utf-8", "replace").splitlines() if line.strip()]
    return lines[:4]


def make_stress_ass(path: Path) -> None:
    """Generate a deterministic ASS file that exercises shaping and transforms."""
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        "PlayResX: 1920",
        "PlayResY: 1080",
        "WrapStyle: 0",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        "Style: Default,Arial,56,&H00FFFFFF,&H000000FF,&H00000000,&H64000000,0,0,0,0,100,100,0,0,1,3,2,2,20,20,20,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    def stamp(seconds: float) -> str:
        hours = int(seconds // 3600)
        minutes = int((seconds % 3600) // 60)
        secs = seconds % 60
        return f"{hours}:{minutes:02d}:{secs:05.2f}"

    for i in range(60):
        start = i * 0.5
        end = start + 2.5
        x1 = 80 + (i * 173) % 1500
        y1 = 80 + (i * 97) % 760
        x2 = 1840 - x1
        y2 = 980 - y1
        text = (
            r"{\an7\move(%d,%d,%d,%d)\fad(150,150)"
            r"\t(0,2500,\fscx125\fscy125\frz8\1c&H00FFFF&)}"
            r"Stress %02d: AV1 mpv 1234567890 !@#%%^&*() "
            r"\N{\r}ffi fl ligature — Latin Ελληνικά Кириллица 日本語"
        ) % (x1, y1, x2, y2, i)
        lines.append(
            f"Dialogue: 0,{stamp(start)},{stamp(end)},Default,,0,0,0,,{text}"
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def run_once(
    exe: Path,
    args: list[str],
    cwd: Path,
    timeout_s: int = 180,
    monitor_memory: bool = False,
) -> dict:
    cmd = [str(exe), *args]
    started = time.perf_counter()
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    handle = _open_process(proc.pid)

    stop_event = threading.Event()
    memory_samples: list[int] = []
    monitor_thread = None

    def _sample_memory() -> None:
        while not stop_event.is_set():
            info = _read_memory(handle)
            if info:
                memory_samples.append(info["working_set_bytes"])
            stop_event.wait(0.05)

    if monitor_memory and handle:
        monitor_thread = threading.Thread(target=_sample_memory, daemon=True)
        monitor_thread.start()

    timed_out = False
    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.kill()
        stdout, stderr = proc.communicate()
    wall_s = time.perf_counter() - started
    stop_event.set()
    if monitor_thread is not None:
        monitor_thread.join(timeout=1.0)

    cpu_s = _read_cpu_seconds(handle)
    memory_final = _read_memory(handle) if monitor_memory else None
    _close_process(handle)

    if timed_out:
        raise RuntimeError(f"mpv timed out after {timeout_s}s: {' '.join(cmd)}")
    if proc.returncode != 0:
        output = ((stdout or b"") + (stderr or b""))[-3000:].decode("utf-8", "replace")
        raise RuntimeError(
            f"mpv exited with code {proc.returncode}: {' '.join(cmd)}\n{output}"
        )

    memory_peak = None
    if monitor_memory:
        candidates = []
        if memory_final:
            candidates.append(memory_final["peak_working_set_bytes"])
        if memory_samples:
            candidates.append(max(memory_samples))
        if candidates:
            memory_peak = max(candidates)

    return {
        "wall_s": wall_s,
        "cpu_s": cpu_s,
        "memory_peak_bytes": memory_peak,
    }


def median(values: list[float]) -> float:
    return float(statistics.median(values))


def fmt(value: float | None, digits: int = 2) -> str:
    return "-" if value is None else f"{value:.{digits}f}"


def md_cell(value: object) -> str:
    return str(value).replace("\n", " ").replace("|", "\\|")


def build_workload_args(
    workload: dict,
    assets_dir: Path,
    ass_path: Path,
    frames: int | None = None,
    common: list[str] | None = None,
) -> list[str]:
    asset = (assets_dir / workload["asset"]).resolve()
    if not asset.is_file():
        raise SystemExit(f"Missing benchmark asset: {asset}")
    args = [
        *(MPV_COMMON if common is None else common),
        f"--frames={workload['frames'] if frames is None else frames}",
    ]
    for extra in workload["extra"]:
        args.append(extra.replace("{ASS}", str(ass_path)))
    args.append(str(asset))
    return args


def read_kv_tsv(path: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    raw = path.read_text(encoding="utf-8", errors="replace")
    for line in raw.splitlines():
        if not line.strip():
            continue
        if "\t" in line:
            key, value = line.split("\t", 1)
        elif "=" in line:
            key, value = line.split("=", 1)
        else:
            continue
        data[key.strip()] = value.strip()
    return data


_LUA_STRING_KEYS = {
    "mode",
    "finish_reason",
    "lua_version",
    "jit_version",
    "jit_arch",
    "jit_status",
}


def parse_lua_metrics(path: Path) -> dict:
    if not path.is_file():
        raise RuntimeError(f"Lua probe did not write output: {path}")
    raw = read_kv_tsv(path)
    if not raw:
        raise RuntimeError(f"Lua probe output is empty: {path}")
    parsed: dict = {}
    for key, value in raw.items():
        if key in _LUA_STRING_KEYS:
            parsed[key] = value
            continue
        try:
            parsed[key] = float(value)
        except ValueError:
            parsed[key] = value
    return parsed


def lua_metric_median(runs: list[dict], key: str) -> float | None:
    values: list[float] = []
    for run in runs:
        if "error" in run:
            continue
        metrics = run.get("metrics") or {}
        value = metrics.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            values.append(float(value))
    return median(values) if values else None


def lua_metric_str(runs: list[dict], key: str) -> str:
    for run in runs:
        if "error" in run:
            continue
        metrics = run.get("metrics") or {}
        value = metrics.get(key)
        if value is not None:
            return str(value)
    return "-"


def build_lua_startup_args(asset_path: Path, scripts_on: bool) -> list[str]:
    args = [*LUA_BASE_COMMON, "--untimed", "--frames=1"]
    if not scripts_on:
        args.extend(LUA_BUILTIN_DISABLE)
    args.append(str(asset_path))
    return args


def build_lua_probe_args(
    asset_path: Path,
    probe_script: Path,
    out_path: Path,
    scripts_on: bool,
) -> list[str]:
    args = [*LUA_BASE_COMMON, "--untimed", "--frames=1"]
    if not scripts_on:
        args.extend(LUA_BUILTIN_DISABLE)
    script_opts = (
        f"lua_probe-out={out_path.as_posix()},"
        "lua_probe-mode=bench,lua_probe-interval=0.005"
    )
    args.extend(
        [
            f"--script={probe_script.as_posix()}",
            f"--script-opts={script_opts}",
            str(asset_path),
        ]
    )
    return args


def build_lua_playback_args(
    workload: dict,
    assets_dir: Path,
    ass_path: Path,
    probe_script: Path,
    out_path: Path | None,
) -> list[str]:
    asset = (assets_dir / workload["asset"]).resolve()
    if not asset.is_file():
        raise SystemExit(f"Missing benchmark asset: {asset}")
    args = [*LUA_BASE_COMMON, f"--frames={workload['frames']}"]
    if workload.get("probe"):
        if out_path is None:
            raise ValueError("probe playback requires an output path")
        script_opts = (
            f"lua_probe-out={out_path.as_posix()},"
            "lua_probe-mode=timer,lua_probe-interval=0.005"
        )
        args.extend(
            [
                f"--script={probe_script.as_posix()}",
                f"--script-opts={script_opts}",
            ]
        )
    for extra in workload["extra"]:
        args.append(extra.replace("{ASS}", str(ass_path)))
    args.append(str(asset))
    return args


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", required=True, help="基线构建目录或 mpv.exe")
    parser.add_argument("--candidate", required=True, help="候选构建目录或 mpv.exe")
    parser.add_argument("--baseline-label", default="baseline", help="基线展示名称")
    parser.add_argument("--candidate-label", default="candidate", help="候选展示名称")
    parser.add_argument("--baseline-source", default="", help="基线来源说明")
    parser.add_argument("--candidate-source", default="", help="候选来源说明")
    parser.add_argument("--assets", required=True, help="测试片目录")
    parser.add_argument("--rounds", type=int, default=7, help="配对轮数")
    parser.add_argument(
        "--playback-rounds", type=int, default=3, help="实时播放资源测试轮数"
    )
    parser.add_argument("--warmup", type=int, default=1, help="预热次数")
    parser.add_argument(
        "--lua-startup-rounds",
        type=int,
        default=15,
        help="Lua 内置脚本开关启动开销轮数",
    )
    parser.add_argument(
        "--lua-rounds",
        type=int,
        default=7,
        help="Lua 自定义探针微基准轮数",
    )
    parser.add_argument("--output", default="bench-results", help="结果输出目录")
    opts = parser.parse_args()
    if opts.rounds < 1:
        parser.error("--rounds must be >= 1")
    if opts.playback_rounds < 1:
        parser.error("--playback-rounds must be >= 1")
    if opts.lua_startup_rounds < 1:
        parser.error("--lua-startup-rounds must be >= 1")
    if opts.lua_rounds < 1:
        parser.error("--lua-rounds must be >= 1")
    if opts.warmup < 0:
        parser.error("--warmup must be >= 0")

    assets_dir = Path(opts.assets).resolve()
    output_dir = Path(opts.output).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    baseline_exe = find_mpv(Path(opts.baseline))
    candidate_exe = find_mpv(Path(opts.candidate))
    exes = {"baseline": baseline_exe, "candidate": candidate_exe}
    labels = {
        "baseline": opts.baseline_label.strip() or "baseline",
        "candidate": opts.candidate_label.strip() or "candidate",
    }
    sources = {
        "baseline": opts.baseline_source.strip(),
        "candidate": opts.candidate_source.strip(),
    }

    ass_path = output_dir / "sub_stress.ass"
    make_stress_ass(ass_path)

    probe_script = Path(__file__).resolve().with_name("lua_probe.lua")
    if not probe_script.is_file():
        raise SystemExit(f"Missing Lua probe script: {probe_script}")
    shutil.copy2(probe_script, output_dir / "lua_probe.lua")

    versions = {label: get_version(exe) for label, exe in exes.items()}
    sizes = {label: exe.stat().st_size for label, exe in exes.items()}

    workload_args = {
        w["id"]: build_workload_args(w, assets_dir, ass_path) for w in WORKLOADS
    }
    playback_args = {
        w["id"]: build_workload_args(
            w, assets_dir, ass_path, common=PLAYBACK_COMMON
        )
        for w in PLAYBACK_WORKLOADS
    }
    logical_cpus = os.cpu_count() or 1

    lua_startup_asset = (assets_dir / LUA_STARTUP_WORKLOAD["asset"]).resolve()
    if not lua_startup_asset.is_file():
        raise SystemExit(f"Missing benchmark asset: {lua_startup_asset}")
    lua_startup_args = {
        "scripts_off": build_lua_startup_args(lua_startup_asset, False),
        "scripts_on": build_lua_startup_args(lua_startup_asset, True),
    }
    lua_probe_args = {
        sc["id"]: {
            "baseline": build_lua_probe_args(
                lua_startup_asset,
                probe_script,
                output_dir / f"lua_probe_{sc['id']}_baseline.tsv",
                sc["scripts_on"],
            ),
            "candidate": build_lua_probe_args(
                lua_startup_asset,
                probe_script,
                output_dir / f"lua_probe_{sc['id']}_candidate.tsv",
                sc["scripts_on"],
            ),
        }
        for sc in LUA_PROBE_SCENARIOS
    }
    lua_probe_out = {
        sc["id"]: {
            "baseline": output_dir / f"lua_probe_{sc['id']}_baseline.tsv",
            "candidate": output_dir / f"lua_probe_{sc['id']}_candidate.tsv",
        }
        for sc in LUA_PROBE_SCENARIOS
    }
    lua_playback_out: dict[str, dict[str, Path | None]] = {}
    lua_playback_args: dict[str, dict[str, list[str]]] = {}
    for workload in LUA_PLAYBACK_WORKLOADS:
        wid = workload["id"]
        lua_playback_out[wid] = {}
        lua_playback_args[wid] = {}
        for side in ("baseline", "candidate"):
            out_path = (
                output_dir / f"lua_playback_{wid}_{side}.tsv"
                if workload.get("probe")
                else None
            )
            lua_playback_out[wid][side] = out_path
            lua_playback_args[wid][side] = build_lua_playback_args(
                workload, assets_dir, ass_path, probe_script, out_path
            )

    def brief_error(exc: Exception) -> str:
        lines = [line.strip() for line in str(exc).splitlines() if line.strip()]
        return lines[-1][:300] if lines else "unknown error"

    # Probe with a few frames first.  A workload that both builds cannot run
    # (for example AV1 when both FFmpeg builds lack dav1d/libaom) is skipped.
    # If only one build supports a workload (common when comparing different
    # compilation pipelines), record it as a single-build result outside the
    # paired speedup instead of aborting the comparison.
    active_workloads = []
    skipped: list[dict] = []
    single_support: list[dict] = []
    for workload in WORKLOADS:
        probe_args = build_workload_args(
            workload, assets_dir, ass_path, frames=min(5, workload["frames"])
        )
        failures = {}
        for label in ("baseline", "candidate"):
            try:
                run_once(exes[label], probe_args, exes[label].parent, timeout_s=60)
            except (RuntimeError, subprocess.TimeoutExpired) as exc:
                failures[label] = exc
        if len(failures) == 2:
            reason = brief_error(failures["baseline"])
            skipped.append(
                {"id": workload["id"], "desc": workload["desc"], "reason": reason}
            )
            print(f"[skip] {workload['id']}: both builds failed: {reason}", flush=True)
        elif failures:
            failed_label, exc = next(iter(failures.items()))
            supported_label = (
                "candidate" if failed_label == "baseline" else "baseline"
            )
            reason = brief_error(exc)
            single_support.append(
                {
                    "workload": workload,
                    "supported": supported_label,
                    "unsupported": failed_label,
                    "reason": reason,
                }
            )
            print(
                f"[single] {workload['id']}: only {labels[supported_label]} supports it; "
                f"{labels[failed_label]} failed: {reason}",
                flush=True,
            )
        else:
            active_workloads.append(workload)

    if not active_workloads and not single_support:
        raise SystemExit("No benchmark workload could run on either build")

    # Warm up page cache, CPU frequency and mpv startup.  Results are discarded.
    for _ in range(opts.warmup):
        for workload in active_workloads:
            for label in ("baseline", "candidate"):
                run_once(exes[label], workload_args[workload["id"]], exes[label].parent)
        for item in single_support:
            label = item["supported"]
            run_once(
                exes[label],
                workload_args[item["workload"]["id"]],
                exes[label].parent,
            )
        for workload in PLAYBACK_WORKLOADS:
            for label in ("baseline", "candidate"):
                run_once(
                    exes[label],
                    playback_args[workload["id"]],
                    exes[label].parent,
                )
        for cond in ("scripts_off", "scripts_on"):
            for side in ("baseline", "candidate"):
                try:
                    run_once(
                        exes[side],
                        lua_startup_args[cond],
                        exes[side].parent,
                        monitor_memory=True,
                    )
                except Exception:
                    pass
        for scenario in LUA_PROBE_SCENARIOS:
            for side in ("baseline", "candidate"):
                out_path = lua_probe_out[scenario["id"]][side]
                if out_path.exists():
                    out_path.unlink()
                try:
                    run_once(
                        exes[side],
                        lua_probe_args[scenario["id"]][side],
                        exes[side].parent,
                        monitor_memory=True,
                    )
                except Exception:
                    pass
        for workload in LUA_PLAYBACK_WORKLOADS:
            for side in ("baseline", "candidate"):
                out_path = lua_playback_out[workload["id"]][side]
                if out_path is not None and out_path.exists():
                    out_path.unlink()
                try:
                    run_once(
                        exes[side],
                        lua_playback_args[workload["id"]][side],
                        exes[side].parent,
                        monitor_memory=True,
                    )
                except Exception:
                    pass

    records = {
        w["id"]: {"baseline": [], "candidate": []} for w in active_workloads
    }
    single_records = {
        item["workload"]["id"]: [] for item in single_support
    }
    for round_idx in range(opts.rounds):
        order = list(active_workloads)
        if round_idx % 2 == 1:
            order.reverse()
        for workload in order:
            labels_order = ["baseline", "candidate"]
            if round_idx % 2 == 1:
                labels_order.reverse()  # ABBA ordering cancels linear drift
            for label in labels_order:
                result = run_once(
                    exes[label], workload_args[workload["id"]], exes[label].parent
                )
                records[workload["id"]][label].append(result)
                print(
                    f"[{round_idx + 1}/{opts.rounds}] {workload['id']} "
                    f"{labels[label]}: {result['wall_s']:.3f}s"
                    + (
                        f" (cpu {result['cpu_s']:.3f}s)"
                        if result["cpu_s"] is not None
                        else ""
                    ),
                    flush=True,
                )
        for item in single_support:
            workload = item["workload"]
            label = item["supported"]
            result = run_once(
                exes[label], workload_args[workload["id"]], exes[label].parent
            )
            single_records[workload["id"]].append(result)
            print(
                f"[{round_idx + 1}/{opts.rounds}] {workload['id']} "
                f"{labels[label]} (single): {result['wall_s']:.3f}s"
                + (
                    f" (cpu {result['cpu_s']:.3f}s)"
                    if result["cpu_s"] is not None
                    else ""
                ),
                flush=True,
            )

    playback_records = {
        w["id"]: {"baseline": [], "candidate": []} for w in PLAYBACK_WORKLOADS
    }
    for round_idx in range(opts.playback_rounds):
        order = list(PLAYBACK_WORKLOADS)
        if round_idx % 2 == 1:
            order.reverse()
        for workload in order:
            labels_order = ["baseline", "candidate"]
            if round_idx % 2 == 1:
                labels_order.reverse()
            for label in labels_order:
                result = run_once(
                    exes[label],
                    playback_args[workload["id"]],
                    exes[label].parent,
                    monitor_memory=True,
                )
                playback_records[workload["id"]][label].append(result)
                cpu_pct = (
                    result["cpu_s"] / result["wall_s"] / logical_cpus * 100.0
                    if result["cpu_s"] is not None and result["wall_s"] > 0
                    else None
                )
                mem_mib = (
                    result["memory_peak_bytes"] / 1024 / 1024
                    if result["memory_peak_bytes"] is not None
                    else None
                )
                print(
                    f"[playback {round_idx + 1}/{opts.playback_rounds}] "
                    f"{workload['id']} {labels[label]}: "
                    f"wall {result['wall_s']:.2f}s, "
                    f"cpu {fmt(cpu_pct, 1)}% total, "
                    f"mem {fmt(mem_mib, 1)} MiB",
                    flush=True,
                )

    lua_startup_records = {
        "scripts_off": {"baseline": [], "candidate": []},
        "scripts_on": {"baseline": [], "candidate": []},
    }
    for round_idx in range(opts.lua_startup_rounds):
        conds = ["scripts_off", "scripts_on"]
        if round_idx % 2 == 1:
            conds.reverse()
        for cond in conds:
            labels_order = ["baseline", "candidate"]
            if round_idx % 2 == 1:
                labels_order.reverse()
            for side in labels_order:
                try:
                    result = run_once(
                        exes[side],
                        lua_startup_args[cond],
                        exes[side].parent,
                        timeout_s=60,
                        monitor_memory=True,
                    )
                except Exception as exc:  # noqa: BLE001
                    result = {"error": brief_error(exc)}
                lua_startup_records[cond][side].append(result)
                if "error" in result:
                    print(
                        f"[lua-startup {round_idx + 1}/{opts.lua_startup_rounds}] "
                        f"{cond} {labels[side]}: ERROR {result['error']}",
                        flush=True,
                    )
                else:
                    mem_mib = (
                        result["memory_peak_bytes"] / 1024 / 1024
                        if result["memory_peak_bytes"] is not None
                        else None
                    )
                    print(
                        f"[lua-startup {round_idx + 1}/{opts.lua_startup_rounds}] "
                        f"{cond} {labels[side]}: wall {result['wall_s'] * 1000:.1f} ms, "
                        f"cpu {fmt(result['cpu_s'] and result['cpu_s'] * 1000, 1)} ms, "
                        f"mem {fmt(mem_mib, 1)} MiB",
                        flush=True,
                    )

    lua_probe_records = {
        sc["id"]: {"baseline": [], "candidate": []} for sc in LUA_PROBE_SCENARIOS
    }
    for round_idx in range(opts.lua_rounds):
        order = list(LUA_PROBE_SCENARIOS)
        if round_idx % 2 == 1:
            order.reverse()
        for scenario in order:
            sid = scenario["id"]
            labels_order = ["baseline", "candidate"]
            if round_idx % 2 == 1:
                labels_order.reverse()
            for side in labels_order:
                out_path = lua_probe_out[sid][side]
                if out_path.exists():
                    out_path.unlink()
                try:
                    result = run_once(
                        exes[side],
                        lua_probe_args[sid][side],
                        exes[side].parent,
                        timeout_s=120,
                        monitor_memory=True,
                    )
                    result["metrics"] = parse_lua_metrics(out_path)
                except Exception as exc:  # noqa: BLE001
                    result = {"error": brief_error(exc)}
                lua_probe_records[sid][side].append(result)
                if "error" in result:
                    print(
                        f"[lua-probe {round_idx + 1}/{opts.lua_rounds}] "
                        f"{sid} {labels[side]}: ERROR {result['error']}",
                        flush=True,
                    )
                else:
                    metrics = result["metrics"]
                    arith_ms = (
                        metrics.get("arith_clock_s", 0.0) * 1000.0
                        if isinstance(metrics.get("arith_clock_s"), (int, float))
                        else None
                    )
                    api_ms = (
                        metrics.get("api_num_clock_s", 0.0) * 1000.0
                        if isinstance(metrics.get("api_num_clock_s"), (int, float))
                        else None
                    )
                    print(
                        f"[lua-probe {round_idx + 1}/{opts.lua_rounds}] "
                        f"{sid} {labels[side]}: wall {result['wall_s'] * 1000:.1f} ms, "
                        f"cpu {fmt(result['cpu_s'] and result['cpu_s'] * 1000, 1)} ms, "
                        f"arith {fmt(arith_ms, 1)} ms, api {fmt(api_ms, 1)} ms, "
                        f"{metrics.get('jit_version', '?')}",
                        flush=True,
                    )

    lua_playback_records = {
        w["id"]: {"baseline": [], "candidate": []} for w in LUA_PLAYBACK_WORKLOADS
    }
    for round_idx in range(opts.playback_rounds):
        order = list(LUA_PLAYBACK_WORKLOADS)
        if round_idx % 2 == 1:
            order.reverse()
        for workload in order:
            wid = workload["id"]
            labels_order = ["baseline", "candidate"]
            if round_idx % 2 == 1:
                labels_order.reverse()
            for side in labels_order:
                out_path = lua_playback_out[wid][side]
                if out_path is not None and out_path.exists():
                    out_path.unlink()
                try:
                    result = run_once(
                        exes[side],
                        lua_playback_args[wid][side],
                        exes[side].parent,
                        timeout_s=180,
                        monitor_memory=True,
                    )
                    if workload.get("probe"):
                        result["metrics"] = parse_lua_metrics(out_path)
                except Exception as exc:  # noqa: BLE001
                    result = {"error": brief_error(exc)}
                lua_playback_records[wid][side].append(result)
                if "error" in result:
                    print(
                        f"[lua-playback {round_idx + 1}/{opts.playback_rounds}] "
                        f"{wid} {labels[side]}: ERROR {result['error']}",
                        flush=True,
                    )
                else:
                    cpu_pct = (
                        result["cpu_s"] / result["wall_s"] / logical_cpus * 100.0
                        if result["cpu_s"] is not None and result["wall_s"] > 0
                        else None
                    )
                    mem_mib = (
                        result["memory_peak_bytes"] / 1024 / 1024
                        if result["memory_peak_bytes"] is not None
                        else None
                    )
                    extra = ""
                    if workload.get("probe"):
                        m = result["metrics"]
                        extra = (
                            f", timer {fmt(m.get('timer_gap_mean_ms'), 2)} ms "
                            f"(p95 {fmt(m.get('timer_gap_p95_ms'), 2)}, "
                            f"max {fmt(m.get('timer_gap_max_ms'), 2)})"
                        )
                    print(
                        f"[lua-playback {round_idx + 1}/{opts.playback_rounds}] "
                        f"{wid} {labels[side]}: "
                        f"wall {result['wall_s']:.2f}s, "
                        f"cpu {fmt(cpu_pct, 1)}% total, "
                        f"mem {fmt(mem_mib, 1)} MiB{extra}",
                        flush=True,
                    )

    summaries = []
    for workload in active_workloads:
        wid = workload["id"]
        frames = workload["frames"]
        base_runs = records[wid]["baseline"]
        cand_runs = records[wid]["candidate"]
        base_walls = [r["wall_s"] for r in base_runs]
        cand_walls = [r["wall_s"] for r in cand_runs]
        base_wall = median(base_walls)
        cand_wall = median(cand_walls)

        paired = sorted(b / c for b, c in zip(base_walls, cand_walls))
        paired_median = median(paired)

        base_cpu_list = [r["cpu_s"] for r in base_runs if r["cpu_s"] is not None]
        cand_cpu_list = [r["cpu_s"] for r in cand_runs if r["cpu_s"] is not None]
        base_cpu_ms = (
            median(base_cpu_list) / frames * 1000.0 if base_cpu_list else None
        )
        cand_cpu_ms = (
            median(cand_cpu_list) / frames * 1000.0 if cand_cpu_list else None
        )

        summaries.append(
            {
                "id": wid,
                "desc": workload["desc"],
                "frames": frames,
                "baseline": {
                    "fps": frames / base_wall,
                    "wall_s": base_walls,
                    "cpu_s": [r["cpu_s"] for r in base_runs],
                    "cpu_ms_per_frame": base_cpu_ms,
                },
                "candidate": {
                    "fps": frames / cand_wall,
                    "wall_s": cand_walls,
                    "cpu_s": [r["cpu_s"] for r in cand_runs],
                    "cpu_ms_per_frame": cand_cpu_ms,
                },
                "paired_speedup": {
                    "values": paired,
                    "median": paired_median,
                    "min": paired[0],
                    "max": paired[-1],
                },
            }
        )

    single_results = []
    for item in single_support:
        workload = item["workload"]
        wid = workload["id"]
        frames = workload["frames"]
        supported = item["supported"]
        unsupported = item["unsupported"]
        runs = single_records[wid]
        walls = [r["wall_s"] for r in runs]
        wall = median(walls)
        cpu_list = [r["cpu_s"] for r in runs if r["cpu_s"] is not None]
        cpu_ms = median(cpu_list) / frames * 1000.0 if cpu_list else None
        single_results.append(
            {
                "id": wid,
                "desc": workload["desc"],
                "frames": frames,
                "supported": supported,
                "supported_label": labels[supported],
                "unsupported": unsupported,
                "unsupported_label": labels[unsupported],
                "unsupported_reason": item["reason"],
                "fps": frames / wall,
                "wall_s": walls,
                "cpu_s": [r["cpu_s"] for r in runs],
                "cpu_ms_per_frame": cpu_ms,
            }
        )

    def summarize_playback_side(runs: list[dict]) -> dict:
        walls = [r["wall_s"] for r in runs]
        cpu_cores_list = [
            r["cpu_s"] / r["wall_s"]
            for r in runs
            if r["cpu_s"] is not None and r["wall_s"] > 0
        ]
        mem_list = [
            r["memory_peak_bytes"]
            for r in runs
            if r["memory_peak_bytes"] is not None
        ]
        cpu_cores = median(cpu_cores_list) if cpu_cores_list else None
        mem_peak = median(mem_list) if mem_list else None
        return {
            "wall_s": walls,
            "wall_s_median": median(walls) if walls else None,
            "cpu_s": [r["cpu_s"] for r in runs],
            "cpu_cores": cpu_cores,
            "cpu_percent_total": (
                cpu_cores / logical_cpus * 100.0 if cpu_cores is not None else None
            ),
            "cpu_percent_single_core": (
                cpu_cores * 100.0 if cpu_cores is not None else None
            ),
            "memory_peak_bytes": mem_peak,
            "memory_peak_bytes_values": mem_list,
            "memory_peak_mib": (
                mem_peak / 1024.0 / 1024.0 if mem_peak is not None else None
            ),
        }

    playback_results = []
    for workload in PLAYBACK_WORKLOADS:
        wid = workload["id"]
        base_stats = summarize_playback_side(playback_records[wid]["baseline"])
        cand_stats = summarize_playback_side(playback_records[wid]["candidate"])
        cpu_ratio = (
            cand_stats["cpu_cores"] / base_stats["cpu_cores"]
            if cand_stats["cpu_cores"] is not None
            and base_stats["cpu_cores"] not in (None, 0)
            else None
        )
        memory_ratio = (
            cand_stats["memory_peak_bytes"] / base_stats["memory_peak_bytes"]
            if cand_stats["memory_peak_bytes"] is not None
            and base_stats["memory_peak_bytes"] not in (None, 0)
            else None
        )
        playback_results.append(
            {
                "id": wid,
                "desc": workload["desc"],
                "frames": workload["frames"],
                "baseline": base_stats,
                "candidate": cand_stats,
                "cpu_ratio": cpu_ratio,
                "memory_ratio": memory_ratio,
            }
        )

    def safe_ratio(num: float | None, den: float | None) -> float | None:
        if num is None or den in (None, 0):
            return None
        return num / den

    def summarize_external(runs: list[dict]) -> dict:
        valid = [r for r in runs if "error" not in r]
        walls = [r["wall_s"] for r in valid]
        cpus = [r["cpu_s"] for r in valid if r["cpu_s"] is not None]
        mems = [
            r["memory_peak_bytes"]
            for r in valid
            if r["memory_peak_bytes"] is not None
        ]
        return {
            "total_runs": len(runs),
            "valid_runs": len(valid),
            "errors": [r["error"] for r in runs if "error" in r],
            "wall_ms_median": median(walls) * 1000.0 if walls else None,
            "wall_ms_values": [w * 1000.0 for w in walls],
            "cpu_ms_median": median(cpus) * 1000.0 if cpus else None,
            "cpu_ms_values": [c * 1000.0 for c in cpus],
            "memory_peak_mib": median(mems) / 1024.0 / 1024.0 if mems else None,
            "memory_peak_mib_values": [m / 1024.0 / 1024.0 for m in mems],
        }

    lua_startup_stats = {
        cond: {
            side: summarize_external(lua_startup_records[cond][side])
            for side in ("baseline", "candidate")
        }
        for cond in ("scripts_off", "scripts_on")
    }
    lua_startup_overhead: dict[str, dict] = {}
    lua_startup_compare: dict[str, dict] = {}
    for side in ("baseline", "candidate"):
        off = lua_startup_stats["scripts_off"][side]
        on = lua_startup_stats["scripts_on"][side]
        wall_delta = (
            on["wall_ms_median"] - off["wall_ms_median"]
            if on["wall_ms_median"] is not None and off["wall_ms_median"] is not None
            else None
        )
        cpu_delta = (
            on["cpu_ms_median"] - off["cpu_ms_median"]
            if on["cpu_ms_median"] is not None and off["cpu_ms_median"] is not None
            else None
        )
        mem_delta = (
            on["memory_peak_mib"] - off["memory_peak_mib"]
            if on["memory_peak_mib"] is not None
            and off["memory_peak_mib"] is not None
            else None
        )
        lua_startup_overhead[side] = {
            "wall_delta_ms": wall_delta,
            "wall_ratio_on_off": safe_ratio(on["wall_ms_median"], off["wall_ms_median"]),
            "cpu_delta_ms": cpu_delta,
            "cpu_ratio_on_off": safe_ratio(on["cpu_ms_median"], off["cpu_ms_median"]),
            "memory_delta_mib": mem_delta,
        }
    for cond in ("scripts_off", "scripts_on"):
        base = lua_startup_stats[cond]["baseline"]
        cand = lua_startup_stats[cond]["candidate"]
        lua_startup_compare[cond] = {
            "wall_ratio_cand_vs_base": safe_ratio(
                cand["wall_ms_median"], base["wall_ms_median"]
            ),
            "cpu_ratio_cand_vs_base": safe_ratio(
                cand["cpu_ms_median"], base["cpu_ms_median"]
            ),
            "memory_ratio_cand_vs_base": safe_ratio(
                cand["memory_peak_mib"], base["memory_peak_mib"]
            ),
        }

    lua_probe_metric_keys = [
        "arith_first_clock_s",
        "arith_clock_s",
        "arith_wall_s",
        "table_clock_s",
        "table_wall_s",
        "string_clock_s",
        "string_wall_s",
        "api_num_clock_s",
        "api_num_wall_s",
        "api_str_clock_s",
        "api_str_wall_s",
    ]
    lua_probe_results = []
    for scenario in LUA_PROBE_SCENARIOS:
        sid = scenario["id"]
        sides: dict[str, dict] = {}
        for side in ("baseline", "candidate"):
            runs = lua_probe_records[sid][side]
            ext = summarize_external(runs)
            metrics = {
                key: lua_metric_median(runs, key) for key in lua_probe_metric_keys
            }
            ext.update(
                {
                    "metrics": metrics,
                    "lua_version": lua_metric_str(runs, "lua_version"),
                    "jit_version": lua_metric_str(runs, "jit_version"),
                    "jit_arch": lua_metric_str(runs, "jit_arch"),
                    "jit_status": lua_metric_str(runs, "jit_status"),
                }
            )
            sides[side] = ext
        ratios = {
            key: safe_ratio(
                sides["candidate"]["metrics"].get(key),
                sides["baseline"]["metrics"].get(key),
            )
            for key in lua_probe_metric_keys
        }
        ratios["wall_ms"] = safe_ratio(
            sides["candidate"]["wall_ms_median"],
            sides["baseline"]["wall_ms_median"],
        )
        ratios["cpu_ms"] = safe_ratio(
            sides["candidate"]["cpu_ms_median"],
            sides["baseline"]["cpu_ms_median"],
        )
        ratios["memory_mib"] = safe_ratio(
            sides["candidate"]["memory_peak_mib"],
            sides["baseline"]["memory_peak_mib"],
        )
        lua_probe_results.append(
            {
                "id": sid,
                "desc": scenario["desc"],
                "scripts_on": scenario["scripts_on"],
                "baseline": sides["baseline"],
                "candidate": sides["candidate"],
                "candidate_vs_baseline": ratios,
            }
        )

    lua_timer_metric_keys = [
        "timer_elapsed_s",
        "timer_count",
        "timer_expected_count",
        "timer_missed_ratio",
        "timer_gap_mean_ms",
        "timer_gap_p95_ms",
        "timer_gap_max_ms",
        "timer_callback_wall_mean_ms",
        "timer_callback_wall_max_ms",
        "timer_timepos_nil",
    ]
    lua_playback_results = []
    for workload in LUA_PLAYBACK_WORKLOADS:
        wid = workload["id"]
        side_stats: dict[str, dict] = {}
        for side in ("baseline", "candidate"):
            all_runs = lua_playback_records[wid][side]
            valid = [r for r in all_runs if "error" not in r]
            stats = summarize_playback_side(valid)
            stats["total_runs"] = len(all_runs)
            stats["valid_runs"] = len(valid)
            stats["errors"] = [r["error"] for r in all_runs if "error" in r]
            if workload.get("probe"):
                stats["timer"] = {
                    key: lua_metric_median(all_runs, key)
                    for key in lua_timer_metric_keys
                }
                stats["jit_version"] = lua_metric_str(all_runs, "jit_version")
            side_stats[side] = stats
        lua_playback_results.append(
            {
                "id": wid,
                "desc": workload["desc"],
                "frames": workload["frames"],
                "probe": bool(workload.get("probe")),
                "baseline": side_stats["baseline"],
                "candidate": side_stats["candidate"],
                "cpu_ratio": safe_ratio(
                    side_stats["candidate"]["cpu_cores"],
                    side_stats["baseline"]["cpu_cores"],
                ),
                "memory_ratio": safe_ratio(
                    side_stats["candidate"]["memory_peak_bytes"],
                    side_stats["baseline"]["memory_peak_bytes"],
                ),
            }
        )

    classic_playback_by_id = {s["id"]: s for s in playback_results}
    lua_playback_on_off = []
    for wid, classic_id in (
        ("lua_builtin_h264_1080p", "playback_h264_1080p"),
        ("lua_builtin_hevc_4k", "playback_hevc_4k"),
        ("lua_builtin_libass", "playback_libass"),
    ):
        lua_row = next((r for r in lua_playback_results if r["id"] == wid), None)
        classic_row = classic_playback_by_id.get(classic_id)
        if not lua_row or not classic_row:
            continue
        entry: dict = {"lua_id": wid, "classic_id": classic_id}
        for side in ("baseline", "candidate"):
            entry[side] = {
                "cpu_ratio_on_off": safe_ratio(
                    lua_row[side]["cpu_cores"], classic_row[side]["cpu_cores"]
                ),
                "memory_ratio_on_off": safe_ratio(
                    lua_row[side]["memory_peak_bytes"],
                    classic_row[side]["memory_peak_bytes"],
                ),
            }
        lua_playback_on_off.append(entry)

    geomean = (
        math.exp(
            sum(math.log(s["paired_speedup"]["median"]) for s in summaries)
            / len(summaries)
        )
        if summaries
        else None
    )

    result = {
        "baseline_exe": str(baseline_exe),
        "candidate_exe": str(candidate_exe),
        "baseline_label": labels["baseline"],
        "candidate_label": labels["candidate"],
        "baseline_source": sources["baseline"],
        "candidate_source": sources["candidate"],
        "baseline_size": sizes["baseline"],
        "candidate_size": sizes["candidate"],
        "versions": versions,
        "rounds": opts.rounds,
        "warmup": opts.warmup,
        "playback_rounds": opts.playback_rounds,
        "logical_cpus": logical_cpus,
        "workloads": summaries,
        "single_supported": single_results,
        "skipped": skipped,
        "playback": playback_results,
        "geomean_speedup": geomean,
        "lua_startup_rounds": opts.lua_startup_rounds,
        "lua_rounds": opts.lua_rounds,
        "lua": {
            "startup": {
                "conditions": lua_startup_stats,
                "overhead": lua_startup_overhead,
                "candidate_vs_baseline": lua_startup_compare,
            },
            "probe": lua_probe_results,
            "playback": lua_playback_results,
            "playback_on_off": lua_playback_on_off,
        },
    }
    (output_dir / "results.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    def fmt_playback_cpu(stats: dict) -> str:
        if stats["cpu_percent_total"] is None:
            return "-"
        return (
            f"{stats['cpu_percent_total']:.1f}% / "
            f"{stats['cpu_percent_single_core']:.1f}%"
        )

    def fmt_playback_mem(stats: dict) -> str:
        if stats["memory_peak_mib"] is None:
            return "-"
        return f"{stats['memory_peak_mib']:.1f} MiB"

    def fmt_ratio(ratio: float | None) -> str:
        if ratio is None:
            return "-"
        return f"{ratio:.3f}× ({(ratio - 1.0) * 100.0:+.1f}%)"

    md: list[str] = []
    md.append("## mpv A/B benchmark")
    md.append("")
    md.append(
        f"- 基线（{labels['baseline']}）: `{baseline_exe}` "
        f"({sizes['baseline']:,} bytes)"
    )
    if sources["baseline"]:
        md.append(f"  - 来源: `{sources['baseline']}`")
    md.append(
        f"- 候选（{labels['candidate']}）: `{candidate_exe}` "
        f"({sizes['candidate']:,} bytes)"
    )
    if sources["candidate"]:
        md.append(f"  - 来源: `{sources['candidate']}`")
    md.append(
        f"- {opts.rounds} paired rounds (+{opts.warmup} warmup), "
        "alternating A/B order; `vo=null --untimed --audio=no --hwdec=no`"
    )
    md.append("")
    md.append("```")
    md.append(f"{labels['baseline']}: " + " | ".join(versions["baseline"]))
    md.append(f"{labels['candidate']}: " + " | ".join(versions["candidate"]))
    md.append("```")
    md.append("")
    md.append("### Lua 脚本专项")
    md.append("")
    md.append(
        "说明：`--load-scripts=no` 只禁用配置目录自动加载用户脚本，"
        "不会关闭 mpv 内置 Lua 脚本；因此经典吞吐/播放段额外显式传 "
        "`--osc=no --ytdl=no --load-stats-overlay=no --load-console=no "
        "--load-auto-profiles=no --load-select=no --load-positioning=no "
        "--load-commands=no --load-context-menu=no` 才是真正关闭 Lua。"
        "Lua 专项默认保持全部内置脚本开启（Windows 下为 osc / ytdl_hook / "
        "stats / console / auto_profiles / select / positioning / commands 共 8 个），"
        "需要时再叠加自定义 `lua_probe.lua`。GitHub runner 没有硬件功率计，"
        "下面用进程 CPU 时间/占用和定时器响应作为功耗代理。"
    )
    md.append("")
    md.append(
        f"#### 1. 启动加载内置 Lua 脚本（{opts.lua_startup_rounds} 轮中位，"
        "解码 1 帧，`--untimed`）"
    )
    md.append("")
    md.append(
        "| 构建 | 内置脚本关闭（wall / CPU / 内存） | 内置脚本开启（wall / CPU / 内存） | "
        "开启−关闭 wall | 开启/关闭 wall | 开启/关闭 CPU |"
    )
    md.append("|---|---:|---:|---:|---:|---:|")

    def startup_triple(stats: dict) -> str:
        return (
            f"{fmt(stats['wall_ms_median'], 1)} ms / "
            f"{fmt(stats['cpu_ms_median'], 1)} ms / "
            f"{fmt(stats['memory_peak_mib'], 1)} MiB"
        )

    for side in ("baseline", "candidate"):
        off = lua_startup_stats["scripts_off"][side]
        on = lua_startup_stats["scripts_on"][side]
        oh = lua_startup_overhead[side]
        delta = oh["wall_delta_ms"]
        delta_str = "-" if delta is None else f"{delta:+.1f} ms"
        md.append(
            "| {label} | {off} | {on} | {delta} | {wallr} | {cpur} |".format(
                label=md_cell(labels[side]),
                off=startup_triple(off),
                on=startup_triple(on),
                delta=delta_str,
                wallr=fmt_ratio(oh["wall_ratio_on_off"]),
                cpur=fmt_ratio(oh["cpu_ratio_on_off"]),
            )
        )
    on_cmp = lua_startup_compare["scripts_on"]
    off_cmp = lua_startup_compare["scripts_off"]
    md.append("")
    md.append(
        "- 候选/基线（耗时，<1 表示候选更快）："
        f"内置关闭 wall {fmt_ratio(off_cmp['wall_ratio_cand_vs_base'])}，"
        f"CPU {fmt_ratio(off_cmp['cpu_ratio_cand_vs_base'])}；"
        f"内置开启 wall {fmt_ratio(on_cmp['wall_ratio_cand_vs_base'])}，"
        f"CPU {fmt_ratio(on_cmp['cpu_ratio_cand_vs_base'])}。"
    )
    md.append("")
    md.append(f"#### 2. LuaJIT / mpv Lua API 微基准（{opts.lua_rounds} 轮中位）")
    md.append("")
    md.append(
        "计时为脚本内 `os.clock()`（越小越好）；外部 wall/CPU 是整个 mpv 进程"
        "（含启动、脚本加载和 1 帧解码）。候选/基线 <1 表示候选更快或占用更低。"
    )
    probe_metric_rows = [
        ("算术循环 40M 次（首次，含 JIT 编译）", "arith_first_clock_s", 1000.0),
        ("算术循环 40M 次（热身后）", "arith_clock_s", 1000.0),
        ("table 读写循环 20M 次", "table_clock_s", 1000.0),
        ("string.format 100k 次", "string_clock_s", 1000.0),
        ("mp.get_property_number 20k 次", "api_num_clock_s", 1000.0),
        ("mp.get_property 5k 次", "api_str_clock_s", 1000.0),
    ]
    for row in lua_probe_results:
        b = row["baseline"]
        c = row["candidate"]
        md.append("")
        md.append(
            f"**{md_cell(row['desc'])}**（LuaJIT: "
            f"{md_cell(b['jit_version'])} / {md_cell(c['jit_version'])}）"
        )
        md.append("")
        if b["valid_runs"] == 0 and c["valid_runs"] == 0:
            errs = b["errors"] + c["errors"]
            md.append("运行失败：" + md_cell(errs[0] if errs else "unknown"))
            continue
        md.append(
            "| 指标 | {b} | {c} | 候选/基线 |".format(
                b=md_cell(labels["baseline"]), c=md_cell(labels["candidate"])
            )
        )
        md.append("|---|---:|---:|---:|")
        for label, key, scale in probe_metric_rows:
            bv = b["metrics"].get(key)
            cv = c["metrics"].get(key)
            bs = "-" if bv is None else f"{bv * scale:.2f} ms"
            cs = "-" if cv is None else f"{cv * scale:.2f} ms"
            ratio = row["candidate_vs_baseline"].get(key)
            md.append(f"| {label} | {bs} | {cs} | {fmt_ratio(ratio)} |")
        md.append(
            "| 外部进程 wall（含启动/加载/退出） | {b} ms | {c} ms | {r} |".format(
                b=fmt(b["wall_ms_median"], 1),
                c=fmt(c["wall_ms_median"], 1),
                r=fmt_ratio(row["candidate_vs_baseline"].get("wall_ms")),
            )
        )
        md.append(
            "| 外部进程 CPU（GetProcessTimes） | {b} ms | {c} ms | {r} |".format(
                b=fmt(b["cpu_ms_median"], 1),
                c=fmt(c["cpu_ms_median"], 1),
                r=fmt_ratio(row["candidate_vs_baseline"].get("cpu_ms")),
            )
        )
        md.append(
            "| 峰值 Working Set | {b} MiB | {c} MiB | {r} |".format(
                b=fmt(b["memory_peak_mib"], 1),
                c=fmt(c["memory_peak_mib"], 1),
                r=fmt_ratio(row["candidate_vs_baseline"].get("memory_mib")),
            )
        )
    md.append("")
    md.append("#### 3. 内置 Lua 脚本开启后的实时播放：CPU / 内存")
    md.append("")
    md.append(
        "正常速度播放（不加 `--untimed`），`vo=null --audio=no --hwdec=no --framedrop=no`；"
        "默认内置 Lua 脚本开启。`lua_timer_*` 额外加载自定义 5ms 周期定时器，"
        "每次回调查询 `time-pos`。CPU 对比/内存对比 = 候选/基线，<1 表示候选占用更低。"
    )
    md.append("")
    md.append(
        "| 场景 | 帧数 | {b} CPU（整机/单核） | {c} CPU（整机/单核） | CPU 对比 | "
        "{b} 内存峰值 | {c} 内存峰值 | 内存对比 |".format(
            b=md_cell(labels["baseline"]), c=md_cell(labels["candidate"])
        )
    )
    md.append("|---|---:|---:|---:|---:|---:|---:|---:|")
    for s in lua_playback_results:
        md.append(
            "| {desc} | {frames} | {bcpu} | {ccpu} | {cpu_ratio} | "
            "{bmem} | {cmem} | {mem_ratio} |".format(
                desc=md_cell(s["desc"]),
                frames=s["frames"],
                bcpu=fmt_playback_cpu(s["baseline"]),
                ccpu=fmt_playback_cpu(s["candidate"]),
                cpu_ratio=fmt_ratio(s["cpu_ratio"]),
                bmem=fmt_playback_mem(s["baseline"]),
                cmem=fmt_playback_mem(s["candidate"]),
                mem_ratio=fmt_ratio(s["memory_ratio"]),
            )
        )
    lua_errors = []
    for s in lua_playback_results:
        for side in ("baseline", "candidate"):
            for err in s[side]["errors"]:
                lua_errors.append(f"{s['id']} / {labels[side]}: {err}")
    if lua_errors:
        md.append("")
        md.append("Lua 播放失败记录：")
        for err in lua_errors[:10]:
            md.append(f"- {md_cell(err)}")
    timer_rows = [s for s in lua_playback_results if s["probe"]]
    if timer_rows:
        md.append("")
        md.append(
            "**Lua 定时器响应（5ms 周期，每次回调查询 `time-pos`；轮次中位）**"
        )
        md.append("")
        md.append(
            "| 场景 | 构建 | 回调次数 / 期望 | 平均间隔 | p95 间隔 | 最大间隔 | "
            "丢点率 | 回调内属性查询平均 / 最大 |"
        )
        md.append("|---|---|---:|---:|---:|---:|---:|---:|")
        for s in timer_rows:
            for side in ("baseline", "candidate"):
                t = s[side].get("timer") or {}
                count = t.get("timer_count")
                expected = t.get("timer_expected_count")
                if count is None and expected is None:
                    md.append(
                        f"| {md_cell(s['desc'])} | {md_cell(labels[side])} | - | - | - | - | - | - |"
                    )
                    continue
                missed = t.get("timer_missed_ratio")
                missed_str = "-" if missed is None else f"{missed * 100.0:.2f}%"
                md.append(
                    "| {desc} | {label} | {cnt} / {exp} | {mean} ms | {p95} ms | "
                    "{maxg} ms | {miss} | {cbmean} / {cbmax} ms |".format(
                        desc=md_cell(s["desc"]),
                        label=md_cell(labels[side]),
                        cnt=fmt(count, 0),
                        exp=fmt(expected, 0),
                        mean=fmt(t.get("timer_gap_mean_ms"), 2),
                        p95=fmt(t.get("timer_gap_p95_ms"), 2),
                        maxg=fmt(t.get("timer_gap_max_ms"), 2),
                        miss=missed_str,
                        cbmean=fmt(t.get("timer_callback_wall_mean_ms"), 3),
                        cbmax=fmt(t.get("timer_callback_wall_max_ms"), 3),
                    )
                )
    if lua_playback_on_off:
        md.append("")
        md.append(
            "**内置 Lua 脚本开启 vs 关闭的播放开销**"
            "（经典播放段为显式关闭；比值为同一构建自身 开启/关闭，"
            ">1 表示内置 Lua 增加占用）"
        )
        md.append("")
        md.append(
            "| 场景（开 vs 关） | {b} CPU 开/关 | {b} 内存 开/关 | "
            "{c} CPU 开/关 | {c} 内存 开/关 |".format(
                b=md_cell(labels["baseline"]), c=md_cell(labels["candidate"])
            )
        )
        md.append("|---|---:|---:|---:|---:|")
        lua_by_id = {s["id"]: s for s in lua_playback_results}
        classic_by_id = {s["id"]: s for s in playback_results}
        for entry in lua_playback_on_off:
            lr = lua_by_id.get(entry["lua_id"])
            cr = classic_by_id.get(entry["classic_id"])
            if not lr or not cr:
                continue
            md.append(
                "| {desc} | {bcpu} | {bmem} | {ccpu} | {cmem} |".format(
                    desc=md_cell(
                        f"{lr['desc']}（对照：{cr['desc']}）"
                    ),
                    bcpu=fmt_ratio(entry["baseline"]["cpu_ratio_on_off"]),
                    bmem=fmt_ratio(entry["baseline"]["memory_ratio_on_off"]),
                    ccpu=fmt_ratio(entry["candidate"]["cpu_ratio_on_off"]),
                    cmem=fmt_ratio(entry["candidate"]["memory_ratio_on_off"]),
                )
            )
    md.append("")
    md.append("#### 4. 原有吞吐与实时播放对比（显式关闭内置 Lua 脚本）")
    md.append("")
    if summaries:
        md.append(
            "加速比 = 基线耗时 / 候选耗时，> 1 表示候选更快；"
            "“配对区间”是逐轮配对加速比的最小–最大。"
        )
        md.append("")
        md.append(
            "| 场景 | 帧数 | {b} fps | {c} fps | {c}/{b}（配对中位） | 配对区间 | "
            "{b} CPU ms/帧 | {c} CPU ms/帧 |".format(
                b=md_cell(labels["baseline"]),
                c=md_cell(labels["candidate"]),
            )
        )
        md.append("|---|---:|---:|---:|---:|---:|---:|---:|")
        for s in summaries:
            pct = (s["paired_speedup"]["median"] - 1.0) * 100.0
            md.append(
                "| {desc} | {frames} | {bfps:.1f} | {cfps:.1f} | {speed:.3f}× ({pct:+.1f}%) | "
                "{lo:.3f}–{hi:.3f} | {bcpu} | {ccpu} |".format(
                    desc=md_cell(s["desc"]),
                    frames=s["frames"],
                    bfps=s["baseline"]["fps"],
                    cfps=s["candidate"]["fps"],
                    speed=s["paired_speedup"]["median"],
                    pct=pct,
                    lo=s["paired_speedup"]["min"],
                    hi=s["paired_speedup"]["max"],
                    bcpu=fmt(s["baseline"]["cpu_ms_per_frame"]),
                    ccpu=fmt(s["candidate"]["cpu_ms_per_frame"]),
                )
            )
        md.append("")
        md.append(
            f"**几何平均加速比：{geomean:.3f}× ({(geomean - 1.0) * 100.0:+.1f}%)**"
        )
    else:
        md.append("没有双方都能运行的场景，因此没有配对加速比。")
    md.append("")
    md.append(
        f"### 实时软解播放：CPU 占用与内存占用（{opts.playback_rounds} 轮中位，"
        f"+{opts.warmup} warmup）"
    )
    md.append("")
    md.append(
        "正常速度播放（不加 `--untimed`），"
        "`vo=null --audio=no --hwdec=no --framedrop=no`；"
        "CPU 占用 = mpv 进程 CPU 时间 / 墙钟时间，整机百分比按 "
        f"{logical_cpus} 个逻辑 CPU 计算，斜杠后为单核百分比；"
        "内存为进程峰值 Working Set。CPU/内存对比 = 候选 / 基线，<1 表示候选占用更低。"
    )
    md.append("")
    md.append(
        "| 场景 | 帧数 | {b} CPU（整机/单核） | {c} CPU（整机/单核） | CPU 对比 | "
        "{b} 内存峰值 | {c} 内存峰值 | 内存对比 |".format(
            b=md_cell(labels["baseline"]),
            c=md_cell(labels["candidate"]),
        )
    )
    md.append("|---|---:|---:|---:|---:|---:|---:|---:|")
    for s in playback_results:
        md.append(
            "| {desc} | {frames} | {bcpu} | {ccpu} | {cpu_ratio} | "
            "{bmem} | {cmem} | {mem_ratio} |".format(
                desc=md_cell(s["desc"]),
                frames=s["frames"],
                bcpu=fmt_playback_cpu(s["baseline"]),
                ccpu=fmt_playback_cpu(s["candidate"]),
                cpu_ratio=fmt_ratio(s["cpu_ratio"]),
                bmem=fmt_playback_mem(s["baseline"]),
                cmem=fmt_playback_mem(s["candidate"]),
                mem_ratio=fmt_ratio(s["memory_ratio"]),
            )
        )
    md.append("")
    if single_results:
        md.append("仅一个构建支持的场景（不参与加速比）：")
        md.append("")
        md.append("| 场景 | 支持构建 | fps | CPU ms/帧 | 不支持的构建 | 失败原因 |")
        md.append("|---|---|---:|---:|---|---|")
        for s in single_results:
            md.append(
                "| {desc} | {ok} | {fps:.1f} | {cpu} | {bad} | {reason} |".format(
                    desc=md_cell(s["desc"]),
                    ok=md_cell(s["supported_label"]),
                    fps=s["fps"],
                    cpu=fmt(s["cpu_ms_per_frame"]),
                    bad=md_cell(s["unsupported_label"]),
                    reason=md_cell(s["unsupported_reason"]),
                )
            )
        md.append("")
    if skipped:
        md.append("跳过的场景（两个构建都无法运行）：")
        md.append("")
        for item in skipped:
            md.append(f"- {md_cell(item['desc'])}: {md_cell(item['reason'])}")
        md.append("")

    summary_text = "\n".join(md)
    (output_dir / "summary.md").write_text(summary_text, encoding="utf-8")

    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        with open(step_summary, "a", encoding="utf-8") as fh:
            fh.write(summary_text)

    print()
    print(summary_text)
    return 0


if __name__ == "__main__":
    sys.exit(main())